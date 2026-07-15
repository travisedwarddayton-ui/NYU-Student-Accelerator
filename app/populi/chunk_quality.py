"""chunk_quality_langgraph — poisoned chunks become visible, then excluded.
============================================================================

Bug: OCR soup (rotated scans) and interleaved-spacing extractions
("Fotrh Lei offe Wtohrel d") sit in the graph as ordinary chunks. The reader
already hides them behind the ``_looks_readable`` gate, but RETRIEVAL does
not — doc-chat, Coach grounding and paper grounding happily cite letter-soup
as evidence. Nothing in the model marks a chunk's quality, and no inventory
of affected resources exists.

Fix, two halves:
  1. this sweep stamps ``quality='unreadable'`` (+ ``quality_checked_at`` on
     every chunk) using the SAME ``_looks_readable`` heuristic the reader
     trusts, and rolls up per-resource (``unreadable_chunks``,
     ``quality='degraded'`` when ≥30% of a resource's chunks are soup);
  2. the four retrieval paths that feed generation add
     ``coalesce(quality,'') <> 'unreadable'`` filters (doc-chat tiers, Coach
     coursework grounding, paper grounding, corpus choke point). An all-soup
     document then yields NO grounding → the callers' existing fail-closed
     honest-empty paths engage, which is correct: refuse rather than ground
     in garbage.

Graph:  sweep ─▶ rollup ─▶ sweep_corpus ─▶ inventory ─▶ audit ─▶ END

Additive and idempotent: chunks already checked are skipped (``retry=True``
re-checks everything, e.g. after a heuristic change); nothing is deleted.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, StateGraph

from app.neo4j_driver import get_corpus_graph, get_student_graph
from app.populi.materials import _looks_readable

logger = logging.getLogger(__name__)

_PAGE = 2000
_DEGRADED_PCT = 0.30


class QualityState(TypedDict):
    student_email: str
    retry: bool
    checked: int
    flagged: int
    corpus_checked: int
    corpus_flagged: int
    degraded: list
    audit: dict
    error: Optional[str]


async def _sweep(state: QualityState) -> dict:
    g = get_student_graph(state["student_email"])
    email = state["student_email"]
    now = datetime.now(timezone.utc).isoformat()
    if state.get("retry"):
        # re-check everything (e.g. heuristic changed): clear the stamps once,
        # then the unchecked-filter loop below re-covers the whole set.
        g.query(
            "MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)"
            "-[:HAS_RESOURCE]->(:LMSResource)-[:HAS_CHUNK]->(k:LMSChunk) "
            "SET k.quality_checked_at = null, k.quality = null",
            {"email": email})
    checked = flagged = 0
    while True:
        rows = g.query(
            """
            MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)
                  -[:HAS_RESOURCE]->(:LMSResource)-[:HAS_CHUNK]->(k:LMSChunk)
            WHERE k.quality_checked_at IS NULL
            RETURN k.lms_id, k.text LIMIT $n
            """, {"email": email, "n": _PAGE}).result_set
        if not rows:
            break
        bad = [cid for cid, text in rows if not _looks_readable(text or "")]
        ids = [cid for cid, _ in rows]
        g.query(
            "UNWIND $ids AS cid MATCH (k:LMSChunk {lms_id: cid, student_email:$email}) "
            "SET k.quality_checked_at = $now",
            {"ids": ids, "email": email, "now": now})
        if bad:
            g.query(
                "UNWIND $ids AS cid MATCH (k:LMSChunk {lms_id: cid, student_email:$email}) "
                "SET k.quality = 'unreadable'",
                {"ids": bad, "email": email})
        checked += len(rows)
        flagged += len(bad)
    logger.info("[chunk-quality] %s: %d checked, %d flagged", email, checked, flagged)
    return {"checked": checked, "flagged": flagged}


async def _rollup(state: QualityState) -> dict:
    g = get_student_graph(state["student_email"])
    g.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)
              -[:HAS_RESOURCE]->(r:LMSResource)-[:HAS_CHUNK]->(k:LMSChunk)
        WITH r, count(k) AS total,
             sum(CASE WHEN k.quality = 'unreadable' THEN 1 ELSE 0 END) AS bad
        SET r.unreadable_chunks = bad,
            r.quality = CASE WHEN total > 0 AND toFloat(bad)/toFloat(total) >= $pct
                             THEN 'degraded' ELSE null END
        """, {"email": state["student_email"], "pct": _DEGRADED_PCT})
    return {}


async def _sweep_corpus(state: QualityState) -> dict:
    """Same stamp over the institution's shared corpus chunks (they were
    copied from student chunks and can carry the same poison)."""
    from app.grounding.institution import resolve_institution_id
    inst = await resolve_institution_id(state["student_email"])
    cg = get_corpus_graph(inst)
    now = datetime.now(timezone.utc).isoformat()
    checked = flagged = 0
    try:
        if state.get("retry"):
            cg.query("MATCH (:Material)-[:HAS_CHUNK]->(c:Chunk) "
                     "SET c.quality_checked_at = null, c.quality = null")
        while True:
            rows = cg.query(
                "MATCH (m:Material)-[:HAS_CHUNK]->(c:Chunk) "
                "WHERE c.quality_checked_at IS NULL "
                "RETURN m.content_hash, c.ordinal, c.text LIMIT $n",
                {"n": _PAGE}).result_set
            if not rows:
                break
            items = [{"h": h, "o": int(o), "bad": not _looks_readable(t or "")}
                     for h, o, t in rows]
            cg.query(
                "UNWIND $items AS it "
                "MATCH (:Material {content_hash: it.h})-[:HAS_CHUNK]->"
                "(c:Chunk {content_hash: it.h, ordinal: it.o}) "
                "SET c.quality_checked_at = $now, "
                "    c.quality = CASE WHEN it.bad THEN 'unreadable' ELSE c.quality END",
                {"items": items, "now": now})
            checked += len(items)
            flagged += sum(1 for i in items if i["bad"])
    except Exception as e:
        logger.warning("[chunk-quality] corpus sweep unavailable (%s): %s", inst, e)
    return {"corpus_checked": checked, "corpus_flagged": flagged}


async def _inventory(state: QualityState) -> dict:
    g = get_student_graph(state["student_email"])
    rows = g.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse)
              -[:HAS_RESOURCE]->(r:LMSResource)
        WHERE r.quality = 'degraded'
        RETURN r.lms_id, r.name, c.code, r.unreadable_chunks, r.chunk_count
        """, {"email": state["student_email"]}).result_set
    degraded = [{"lms_id": str(i), "name": n, "course": c,
                 "unreadable": int(u or 0), "chunks": int(t or 0)}
                for i, n, c, u, t in rows]
    if degraded:
        logger.warning("[chunk-quality] degraded resources: %s",
                       [d["name"] for d in degraded])
    return {"degraded": degraded}


async def _audit(state: QualityState) -> dict:
    g = get_student_graph(state["student_email"])
    violations = []
    unchecked = g.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)
              -[:HAS_RESOURCE]->(:LMSResource)-[:HAS_CHUNK]->(k:LMSChunk)
        WHERE k.quality_checked_at IS NULL RETURN count(k)
        """, {"email": state["student_email"]}).result_set
    if unchecked and int(unchecked[0][0]) > 0:
        violations.append({"check": "all_chunks_checked",
                           "unchecked": int(unchecked[0][0])})
    # a degraded resource must actually have flagged chunks behind it
    bogus = g.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)
              -[:HAS_RESOURCE]->(r:LMSResource {quality:'degraded'})
        WHERE coalesce(r.unreadable_chunks, 0) = 0 RETURN count(r)
        """, {"email": state["student_email"]}).result_set
    if bogus and int(bogus[0][0]) > 0:
        violations.append({"check": "rollup_consistent",
                           "bogus": int(bogus[0][0])})
    audit = {"status": "violation" if violations else "ok",
             "violations": violations}
    if violations:
        logger.warning("[chunk-quality] AUDIT: %s", violations)
    return {"audit": audit}


def build_graph():
    g = StateGraph(QualityState)
    g.add_node("sweep", _sweep)
    g.add_node("rollup", _rollup)
    g.add_node("sweep_corpus", _sweep_corpus)
    g.add_node("inventory", _inventory)
    g.add_node("audit_step", _audit)
    g.set_entry_point("sweep")
    g.add_edge("sweep", "rollup")
    g.add_edge("rollup", "sweep_corpus")
    g.add_edge("sweep_corpus", "inventory")
    g.add_edge("inventory", "audit_step")
    g.add_edge("audit_step", END)
    return g.compile()


async def sweep_chunk_quality(student_email: str, retry: bool = False) -> dict:
    final = await build_graph().ainvoke({
        "student_email": student_email, "retry": retry, "checked": 0,
        "flagged": 0, "corpus_checked": 0, "corpus_flagged": 0,
        "degraded": [], "audit": {}, "error": None})
    return {
        "status": final.get("audit", {}).get("status", "unknown"),
        "checked": final.get("checked", 0),
        "flagged": final.get("flagged", 0),
        "corpus_checked": final.get("corpus_checked", 0),
        "corpus_flagged": final.get("corpus_flagged", 0),
        "degraded": final.get("degraded", []),
        "audit": final.get("audit", {}),
    }
