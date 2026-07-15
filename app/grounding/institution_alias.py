"""institution_alias_langgraph — one school, one tenant.
=========================================================

Bug: seeding keyed institutions by domain string, so a school with both a
Populi portal host (``x.populiweb.com``) and a college domain (``x.edu``)
got TWO institution ``_id``s → two physically separate corpus graphs and two
entitlement spaces. Classmates would split by which email domain they signed
up with, and the same school's lens config could diverge.

Fix: a **canonical-tenant pointer**. The portal host is canonical (it is the
stable Populi tenant key — a college can rebrand its .edu; its Populi
instance persists). Alias docs get ``canonical_id``;
``resolve_institution_id`` follows the pointer (bounded, cycle-guarded,
fail-closed — see ``canonicalize_institution_id``).

Graph:  discover ─▶ point ─▶ merge_corpora ─▶ audit ─▶ END

  discover       group institution docs by ``crm_id`` (alias docs were seeded
                 from the same CRM prospect); canonical = the group member
                 whose _id is ``domain:<populi_subdomain>.populiweb.com``.
                 FAIL-CLOSED flags, never guesses: a group with no clear
                 canonical, or whose members carry DIFFERENT confessions
                 (pointing would silently change a school's doctrinal lens),
                 is reported and left untouched.
  point          set ``canonical_id`` + ``aliased_at`` on alias docs.
                 Idempotent; the canonical doc itself is never modified.
  merge_corpora  if an alias's corpus graph already holds :Material content,
                 MERGE it into the canonical corpus by content_hash (reuses
                 ``corpus_dedup.publish_material``; embeddings copied, zero
                 GPU). The alias graph is NEVER deleted — after the pointer,
                 nothing resolves to it, so it is inert.
  audit          post-conditions: every alias pointer lands on an existing,
                 pointer-free canonical doc (chain length exactly 1); a
                 probe email at each alias domain resolves to the canonical;
                 violations surface, never swallowed.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, StateGraph

from app.grounding.institution import (
    _institutions_coll,
    canonicalize_institution_id,
    resolve_institution_id,
)
from app.grounding.corpus_dedup import publish_material
from app.neo4j_driver import get_corpus_graph

logger = logging.getLogger(__name__)


class AliasState(TypedDict):
    groups: list            # [{crm_id, canonical, aliases[], confession_ok}]
    flagged: list           # groups left untouched, with reason
    pointed: int
    already_pointed: int
    migrated_materials: int
    audit: dict
    error: Optional[str]


async def _discover(state: AliasState) -> dict:
    coll = _institutions_coll()
    cursor = coll.aggregate([
        {"$match": {"crm_id": {"$ne": None}}},
        {"$group": {"_id": "$crm_id", "n": {"$sum": 1},
                    "docs": {"$push": {"id": "$_id",
                                       "sub": "$populi_subdomain",
                                       "confessions": "$confessions",
                                       "canonical_id": "$canonical_id"}}}},
        {"$match": {"n": {"$gt": 1}}},
    ])
    groups, flagged = [], []
    async for g in cursor:
        docs = g["docs"]
        subs = {d.get("sub") for d in docs if d.get("sub")}
        canonical = None
        if len(subs) == 1:
            want = f"domain:{next(iter(subs))}.populiweb.com"
            canonical = next((d for d in docs if d["id"] == want), None)
        if canonical is None:
            flagged.append({"crm_id": g["_id"], "reason": "no_clear_canonical",
                            "ids": [d["id"] for d in docs]})
            continue
        # Pointing must never change a school's lens: confessions must agree.
        conf_sets = {tuple(sorted(d.get("confessions") or [])) for d in docs}
        if len(conf_sets) > 1:
            flagged.append({"crm_id": g["_id"], "reason": "confession_mismatch",
                            "ids": [d["id"] for d in docs]})
            continue
        aliases = [d for d in docs if d["id"] != canonical["id"]]
        groups.append({"crm_id": g["_id"], "canonical": canonical["id"],
                       "aliases": [{"id": a["id"],
                                    "pointed": a.get("canonical_id") == canonical["id"]}
                                   for a in aliases]})
    logger.info("[inst-alias] %d groups, %d flagged", len(groups), len(flagged))
    return {"groups": groups, "flagged": flagged}


async def _point(state: AliasState) -> dict:
    coll = _institutions_coll()
    now = datetime.now(timezone.utc).isoformat()
    pointed = already = 0
    for g in state["groups"]:
        for a in g["aliases"]:
            if a["pointed"]:
                already += 1
                continue
            await coll.update_one(
                {"_id": a["id"]},
                {"$set": {"canonical_id": g["canonical"], "aliased_at": now}})
            pointed += 1
    return {"pointed": pointed, "already_pointed": already}


async def _merge_corpora(state: AliasState) -> dict:
    """Migrate any Material content out of alias corpus graphs into the
    canonical corpus. In practice alias graphs are empty pre-provisioned
    shells; this node exists so an alias that DID accumulate content is
    reconciled, not stranded. Alias graphs are never deleted."""
    migrated = 0
    for g in state["groups"]:
        for a in g["aliases"]:
            try:
                ag = get_corpus_graph(a["id"])
                mats = ag.query(
                    "MATCH (m:Material) RETURN m.content_hash, m.title, "
                    "m.kind, m.embed_dim, m.embed_model").result_set
            except Exception:
                continue                     # graph absent → nothing to do
            for h, title, kind, dim, model in mats:
                rows = ag.query(
                    "MATCH (m:Material {content_hash:$h})-[:HAS_CHUNK]->(c:Chunk) "
                    "RETURN c.ordinal, c.text, c.embedding ORDER BY c.ordinal",
                    {"h": h}).result_set
                chunks = [{"idx": int(i), "text": t or "", "vec": list(v)}
                          for i, t, v in rows if v is not None]
                if not chunks:
                    continue
                if publish_material(g["canonical"], h, title=title or "",
                                    kind=kind or "file", chunks=chunks,
                                    dim=int(dim or 4096), model=model or ""):
                    migrated += 1
    return {"migrated_materials": migrated}


async def _audit(state: AliasState) -> dict:
    coll = _institutions_coll()
    violations = []
    for g in state["groups"]:
        cdoc = await coll.find_one({"_id": g["canonical"]},
                                   {"canonical_id": 1})
        if cdoc is None:
            violations.append({"check": "canonical_exists", "id": g["canonical"]})
            continue
        if cdoc.get("canonical_id"):
            violations.append({"check": "canonical_is_pointer_free",
                               "id": g["canonical"]})
        for a in g["aliases"]:
            resolved = await canonicalize_institution_id(a["id"])
            if resolved != g["canonical"]:
                violations.append({"check": "alias_resolves", "id": a["id"],
                                   "got": resolved})
            # A probe email at the alias domain must land on the canonical.
            dom = a["id"].split("domain:", 1)[-1]
            via_email = await resolve_institution_id(f"__probe__@{dom}")
            if via_email != g["canonical"]:
                violations.append({"check": "email_resolves", "domain": dom,
                                   "got": via_email})
    audit = {"status": "violation" if violations else "ok",
             "violations": violations[:20],
             "groups": len(state["groups"]),
             "flagged": len(state["flagged"])}
    if violations:
        logger.warning("[inst-alias] AUDIT VIOLATIONS: %s", violations[:5])
    return {"audit": audit}


def build_graph():
    g = StateGraph(AliasState)
    g.add_node("discover", _discover)
    g.add_node("point", _point)
    g.add_node("merge_corpora", _merge_corpora)
    g.add_node("audit_step", _audit)
    g.set_entry_point("discover")
    g.add_edge("discover", "point")
    g.add_edge("point", "merge_corpora")
    g.add_edge("merge_corpora", "audit_step")
    g.add_edge("audit_step", END)
    return g.compile()


async def reconcile_institution_aliases() -> dict:
    """Run the alias reconciliation. Idempotent; fail-closed on ambiguity."""
    final = await build_graph().ainvoke({
        "groups": [], "flagged": [], "pointed": 0, "already_pointed": 0,
        "migrated_materials": 0, "audit": {}, "error": None})
    return {
        "status": final.get("audit", {}).get("status", "unknown"),
        "groups": len(final.get("groups") or []),
        "flagged": final.get("flagged") or [],
        "pointed": final.get("pointed", 0),
        "already_pointed": final.get("already_pointed", 0),
        "migrated_materials": final.get("migrated_materials", 0),
        "audit": final.get("audit", {}),
    }
