"""belt_enforcement_langgraph — the student_email belt as a checked invariant.
===============================================================================

Hard rule (CLAUDE.md): every node inside a ``student_<email>`` graph carries
``student_email`` (belt) in addition to living in the per-student graph
(suspenders) — every concept writer and Coach query filters on it.

Reality: the stamp was CONVENTION. Three recurrences to date, each found by
accident months of grounding-blindness later: (1) Populi ingest wrote
Course/Resource/Chunk unstamped (0/1406 chunks reachable by the Coach),
(2) week-ingest embed chunks repeated it (727 backfilled), (3) — found live
by THIS graph's first census — 13 PaperDraft nodes unstamped. Each time the
symptom is identical: content invisible to retrieval, no error anywhere.

This graph makes the invariant CHECKED, HEALED and TRENDED:

  census      per-label counts of unstamped nodes across the WHOLE graph —
              every label, not the three a past incident taught us to watch.
  heal        stamp them with the graph's own email (safe by construction:
              the graph is physically single-student; this is the same heal
              the narrow ``_heal_belt`` precedent established, generalized).
  provenance  when violations were found, append a Mongo ``belt_violations``
              doc {email, at, labels:{label: n}} — the trend log that turns
              "we keep silently healing PaperDraft" into a queryable fact
              pointing at the writer that needs fixing. Healing without
              provenance is how this stayed invisible for three rounds.
  audit       fail-closed: zero unstamped nodes must remain.

``census(email)`` alone is side-effect-free — usable as the CI red-team
check ("no writer may land nodes without the belt").
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, StateGraph

from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


async def census(student_email: str) -> dict[str, int]:
    """Per-label unstamped-node counts. Side-effect-free (CI check)."""
    rows = get_student_graph(student_email).query(
        "MATCH (n) WHERE n.student_email IS NULL "
        "RETURN labels(n)[0] AS label, count(n)").result_set
    return {(lbl or "_unlabeled"): int(c) for lbl, c in rows}


class BeltState(TypedDict):
    student_email: str
    before: dict
    healed: int
    audit: dict
    error: Optional[str]


async def _census(state: BeltState) -> dict:
    before = await census(state["student_email"])
    if before:
        logger.warning("[belt] %s: unstamped nodes by label: %s",
                       state["student_email"], before)
    return {"before": before}


async def _heal(state: BeltState) -> dict:
    if not state["before"]:
        return {"healed": 0}
    res = get_student_graph(state["student_email"]).query(
        "MATCH (n) WHERE n.student_email IS NULL "
        "SET n.student_email = $email RETURN count(n)",
        {"email": state["student_email"]}).result_set
    return {"healed": int(res[0][0]) if res else 0}


async def _provenance(state: BeltState) -> dict:
    """Trend log — only when something was actually wrong."""
    if not state["before"]:
        return {}
    try:
        from app.mongo_driver import get_db
        from app.schema.tenant_keys import tenant_stamp
        await get_db()["belt_violations"].insert_one({
            "email": state["student_email"],
            **(await tenant_stamp(state["student_email"])),
            "at": datetime.now(timezone.utc).isoformat(),
            "labels": state["before"],
            "healed": state["healed"],
        })
    except Exception as e:
        logger.warning("[belt] provenance write failed: %s", e)
    return {}


async def _audit(state: BeltState) -> dict:
    remaining = await census(state["student_email"])
    audit = {"status": "violation" if remaining else "ok",
             "remaining": remaining,
             "healed": state.get("healed", 0),
             "labels_healed": state.get("before", {})}
    if remaining:
        logger.warning("[belt] AUDIT: unstamped remain after heal: %s", remaining)
    return {"audit": audit}


def build_graph():
    g = StateGraph(BeltState)
    g.add_node("census_step", _census)
    g.add_node("heal", _heal)
    g.add_node("provenance", _provenance)
    g.add_node("audit_step", _audit)
    g.set_entry_point("census_step")
    g.add_edge("census_step", "heal")
    g.add_edge("heal", "provenance")
    g.add_edge("provenance", "audit_step")
    g.add_edge("audit_step", END)
    return g.compile()


async def enforce_belt(student_email: str) -> dict:
    final = await build_graph().ainvoke({
        "student_email": student_email, "before": {}, "healed": 0,
        "audit": {}, "error": None})
    return {"status": final.get("audit", {}).get("status", "unknown"),
            "healed": final.get("healed", 0),
            "labels": final.get("before", {}),
            "audit": final.get("audit", {})}


async def enforce_belt_all() -> list[dict]:
    """Run over every registered student with a graph. Sequential, cheap."""
    from app.mongo_driver import get_students_collection
    out = []
    async for doc in get_students_collection().find({}, {"email": 1}):
        email = doc.get("email")
        if not email:
            continue
        try:
            res = await enforce_belt(email)
            out.append({"email": email, **res})
        except Exception as e:
            out.append({"email": email, "status": "error", "error": str(e)[:200]})
    return out
