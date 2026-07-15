"""father_dedup_langgraph — entity resolution for :Father nodes.
=================================================================

Bug: the 2026-07-10 mass ingest created duplicate Father nodes per naming
variant — "Augustine", "Saint Augustine", "St. Augustine" are three nodes —
so author-scoped retrieval and per-Father aggregation fragment across dupes.

Parameterised by graph name (``patristic_data`` is offloaded from RAM; this
runs against any same-shape corpus, and is validated on a synthetic graph so
it is ready the moment the corpus is restored).

Merge policy — deterministic, fail-closed:
  * AUTO-MERGE only on EXACT normalized-name equality (honorifics "St."/
    "Saint"/"Blessed" stripped, diacritics folded, case/punct collapsed).
    "St. Augustine" ≡ "Augustine". Nothing fuzzier merges by itself.
  * A node group whose members disagree on ``tradition`` NEVER auto-merges
    (mis-merging traditions would corrupt the confessional lens) →
    :ReviewItem, untouched.
  * SUBSET near-misses ("Chrysostom" vs "John Chrysostom") are flagged as
    :ReviewItem for a human — never merged. Distinct qualified names
    ("Cyril of Alexandria" vs "Cyril of Jerusalem") are different people and
    are neither merged nor flagged.
  * Non-destructive: the duplicate node is kept, stripped of its WROTE
    edges and stamped ``alias_of=<canonical slug>, merged_at`` — inert to
    every retrieval path (they all traverse Father-[:WROTE]->Work), still
    auditable. Works and chunks are re-pointed/re-slugged to the canonical.

Graph:  inventory ─▶ plan ─▶ merge ─▶ audit ─▶ END
"""
from __future__ import annotations

import logging
import re
import unicodedata
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, StateGraph

from app.neo4j_driver import falkor_client

logger = logging.getLogger(__name__)

_HONORIFICS = {"st", "saint", "blessed", "the"}
_STOP = {"of", "the"}


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c))


def norm_key(name: str) -> str:
    """'St. Augustine of Hippo' → 'augustine of hippo' (honorific stripped)."""
    s = re.sub(r"[^a-z0-9 ]+", " ", _fold(name).lower())
    toks = s.split()
    while toks and toks[0] in _HONORIFICS:
        toks = toks[1:]
    return " ".join(toks)


def _sig_tokens(key: str) -> frozenset:
    return frozenset(t for t in key.split() if t not in _STOP)


class DedupState(TypedDict):
    graph_name: str
    fathers: list
    groups: list            # exact-key merge groups
    review: list            # near-miss / conflict pairs (flag only)
    merged: int
    works_repointed: int
    chunks_reslugged: int
    audit: dict
    error: Optional[str]


def _g(state: DedupState):
    return falkor_client.select_graph(state["graph_name"])


async def _inventory(state: DedupState) -> dict:
    rows = _g(state).query(
        """
        MATCH (f:Father) WHERE f.alias_of IS NULL
        OPTIONAL MATCH (f)-[:WROTE]->(w:Work)
        RETURN f.slug, f.name, f.tradition, count(w)
        """).result_set
    fathers = [{"slug": s, "name": n or "", "tradition": t or "",
                "works": int(c), "key": norm_key(n or "")}
               for s, n, t, c in rows]
    return {"fathers": fathers}


async def _plan(state: DedupState) -> dict:
    by_key: dict[str, list[dict]] = {}
    for f in state["fathers"]:
        if f["key"]:
            by_key.setdefault(f["key"], []).append(f)

    groups, review = [], []
    for key, members in by_key.items():
        if len(members) < 2:
            continue
        traditions = {m["tradition"] for m in members if m["tradition"]}
        if len(traditions) > 1:
            review.append({"kind": "tradition_conflict", "key": key,
                           "slugs": [m["slug"] for m in members],
                           "traditions": sorted(traditions)})
            continue
        # canonical = most works, tie-break shortest slug (the plain name)
        canon = sorted(members, key=lambda m: (-m["works"], len(m["slug"])))[0]
        groups.append({"key": key, "canonical": canon["slug"],
                       "canonical_name": canon["name"],
                       "dupes": [m["slug"] for m in members
                                 if m["slug"] != canon["slug"]]})

    # subset near-misses across DIFFERENT keys — flag, never merge
    keys = list(by_key.keys())
    sigs = {k: _sig_tokens(k) for k in keys}
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            sa, sb = sigs[a], sigs[b]
            if not sa or not sb or sa == sb:
                continue
            if sa < sb or sb < sa:            # proper subset — "Chrysostom" ⊂ "John Chrysostom"
                review.append({"kind": "subset_near_miss", "keys": [a, b],
                               "slugs": [m["slug"] for k in (a, b)
                                         for m in by_key[k]]})
    logger.info("[father-dedup] %s: %d merge groups, %d review items",
                state["graph_name"], len(groups), len(review))
    return {"groups": groups, "review": review}


async def _merge(state: DedupState) -> dict:
    g = _g(state)
    now = datetime.now(timezone.utc).isoformat()
    merged = works = chunks = 0
    for grp in state["groups"]:
        for dupe in grp["dupes"]:
            res = g.query(
                """
                MATCH (d:Father {slug:$dupe})-[r:WROTE]->(w:Work)
                MATCH (c:Father {slug:$canon})
                MERGE (c)-[:WROTE]->(w)
                SET w.father_slug = $canon
                DELETE r
                RETURN count(w)
                """, {"dupe": dupe, "canon": grp["canonical"]}).result_set
            works += int(res[0][0]) if res else 0
            res = g.query(
                "MATCH (k:PatristicChunk {father_slug:$dupe}) "
                "SET k.father_slug = $canon RETURN count(k)",
                {"dupe": dupe, "canon": grp["canonical"]}).result_set
            chunks += int(res[0][0]) if res else 0
            # enrich canonical with any props the dupe had and it lacks,
            # then stamp the dupe as an inert alias (non-destructive)
            g.query(
                """
                MATCH (d:Father {slug:$dupe}), (c:Father {slug:$canon})
                SET c.tradition = coalesce(c.tradition, d.tradition),
                    c.era       = coalesce(c.era, d.era),
                    c.region    = coalesce(c.region, d.region),
                    c.category  = coalesce(c.category, d.category),
                    d.alias_of  = $canon, d.merged_at = $now
                """, {"dupe": dupe, "canon": grp["canonical"], "now": now})
            merged += 1
    for item in state["review"]:
        g.query(
            """
            MERGE (r:ReviewItem {kind: $kind, ref: $ref})
            ON CREATE SET r.created_at = $now
            SET r.detail = $detail, r.stage = 'father_dedup'
            """, {"kind": item["kind"], "ref": ",".join(sorted(item["slugs"])),
                  "now": now, "detail": str(item)[:400]})
    return {"merged": merged, "works_repointed": works,
            "chunks_reslugged": chunks}


async def _audit(state: DedupState) -> dict:
    g = _g(state)
    violations = []
    rows = g.query(
        "MATCH (f:Father) WHERE f.alias_of IS NULL "
        "RETURN f.slug, f.name, f.tradition"
    ).result_set
    seen: dict[str, tuple[str, str]] = {}
    acknowledged = []
    for slug, name, trad in rows:
        k = norm_key(name or "")
        if k and k in seen:
            prev_slug, prev_trad = seen[k]
            if (prev_trad or "") != (trad or ""):
                # fail-closed refusal (tradition conflict) — an acknowledged
                # finding carried by its ReviewItem, not an audit failure
                acknowledged.append({"key": k, "slugs": [prev_slug, slug]})
            else:
                violations.append({"check": "no_active_dupes", "key": k,
                                   "slugs": [prev_slug, slug]})
        seen[k] = (slug, trad or "")
    stranded = g.query(
        "MATCH (f:Father) WHERE f.alias_of IS NOT NULL "
        "AND (f)-[:WROTE]->() RETURN count(f)").result_set
    if stranded and int(stranded[0][0]) > 0:
        violations.append({"check": "aliases_inert",
                           "with_edges": int(stranded[0][0])})
    orphan = g.query(
        "MATCH (w:Work) WHERE NOT (:Father)-[:WROTE]->(w) RETURN count(w)"
    ).result_set
    if orphan and int(orphan[0][0]) > 0:
        violations.append({"check": "no_orphan_works",
                           "orphans": int(orphan[0][0])})
    audit = {"status": "violation" if violations else "ok",
             "violations": violations,
             "acknowledged_conflicts": acknowledged,
             "active_fathers": len(rows)}
    if violations:
        logger.warning("[father-dedup] AUDIT: %s", violations)
    return {"audit": audit}


def build_graph():
    g = StateGraph(DedupState)
    g.add_node("inventory", _inventory)
    g.add_node("plan", _plan)
    g.add_node("merge_step", _merge)
    g.add_node("audit_step", _audit)
    g.set_entry_point("inventory")
    g.add_edge("inventory", "plan")
    g.add_edge("plan", "merge_step")
    g.add_edge("merge_step", "audit_step")
    g.add_edge("audit_step", END)
    return g.compile()


async def dedup_fathers(graph_name: str) -> dict:
    """Run entity resolution on one corpus graph. Idempotent; fail-closed."""
    final = await build_graph().ainvoke({
        "graph_name": graph_name, "fathers": [], "groups": [], "review": [],
        "merged": 0, "works_repointed": 0, "chunks_reslugged": 0,
        "audit": {}, "error": None})
    return {
        "status": final.get("audit", {}).get("status", "unknown"),
        "graph": graph_name,
        "merge_groups": len(final.get("groups") or []),
        "merged": final.get("merged", 0),
        "works_repointed": final.get("works_repointed", 0),
        "chunks_reslugged": final.get("chunks_reslugged", 0),
        "review_items": len(final.get("review") or []),
        "review": final.get("review") or [],
        "audit": final.get("audit", {}),
    }
