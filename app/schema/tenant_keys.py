"""Tenant composite key — (institution_id, student_email) on ALL student state.
================================================================================

MANDATORY STANDARD (Travis, 2026-07-13): every Mongo document that carries
per-student state — paper state, quiz statistics, grades, caches, and future
engagement data — carries BOTH ``institution_id`` and ``student_email``, with
a compound index. Mongo's keys then mirror the graph's tenancy
(student graphs / corpus_<institution>) instead of describing a different
world, and "everything for college X" / tenant export / tenant delete are
one index scan.

Three pieces, same shape as the belt invariant (checked, healed, trended —
never convention):

  tenant_stamp(email)          → the dict writers merge into every new doc.
  ensure_tenant_indexes()      → compound index per registered collection
                                 (idempotent; call at boot).
  tenant_key_enforcement_langgraph (census → heal → provenance → audit)
                                 → finds docs missing either key field,
                                 resolves the institution (canonicalized,
                                 fail-closed to the email itself), heals,
                                 and logs per-collection counts to
                                 ``tenant_key_violations`` so a writer that
                                 keeps landing unkeyed docs is a visible
                                 trend, not a silent backfill.

REGISTRY is data, not branches: new state collections (e.g. engagement
events) are one line here. ``email_field`` names the legacy field a
collection already uses; heal copies it into the uniform ``student_email``
so the composite key is identical everywhere.

Deliberately NOT registered: ``corpus_concept_cache`` (institution-level by
design — no student), ``doc_translations`` / ``coach_diagrams`` (shared
content-hash caches, student-free by design), ``institutions``, GridFS
buckets, LangGraph checkpoints (thread-scoped internals).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, StateGraph

logger = logging.getLogger(__name__)

# collection → the field its writers historically used for the student email.
REGISTRY: dict[str, str] = {
    "students": "email",
    "coach_qa_cache": "email",
    "coach_feedback": "email",
    "belt_violations": "email",
    "quizlet_attempts": "student_email",
    "papers": "student_email",
    "paper_versions": "student_email",
    "resource_concept_runs": "student_email",
    "initiative_opener_cache": "student_email",
    "today_brief_cache": "student_email",
    "today_plan_cache": "student_email",
    "week_plan_cache": "student_email",
}


def _db():
    from app.mongo_driver import get_db
    return get_db()


async def tenant_stamp(student_email: str) -> dict:
    """The composite-key fields every new student-state doc must carry.
    Writers: ``doc.update(await tenant_stamp(email))`` before insert."""
    from app.grounding.institution import resolve_institution_id
    return {"student_email": student_email,
            "institution_id": await resolve_institution_id(student_email)}


async def stamp_student_tenant(student_email: str,
                               university_domain: str) -> str:
    """Persist tenancy on the registry doc AT LOGIN. The institution comes
    from WHERE the student logged in (the portal/university domain the login
    graph actually authenticated against) — never from parsing the student
    identifier, which for portal logins is a synthesized username@domain and
    for OAuth may be a personal mailbox. Returns the canonical id."""
    from app.grounding.institution import canonicalize_institution_id
    inst = student_email                      # fail-closed: private tenant
    dom = (university_domain or "").lower().strip()
    if dom:
        try:
            if await _db()["institutions"].find_one({"_id": f"domain:{dom}"},
                                                    {"_id": 1}):
                inst = await canonicalize_institution_id(f"domain:{dom}")
        except Exception as e:
            logger.warning("[tenant-key] institution lookup failed (%s): %s",
                           dom, e)
    from app.mongo_driver import get_students_collection
    await get_students_collection().update_one(
        {"email": student_email},
        {"$set": {"email": student_email, "student_email": student_email,
                  "domain": dom, "institution_id": inst}},
        upsert=True)
    return inst


async def ensure_tenant_indexes() -> int:
    """Idempotent compound-index ensure over the registry. Call at boot."""
    made = 0
    for coll in REGISTRY:
        try:
            await _db()[coll].create_index(
                [("institution_id", 1), ("student_email", 1)],
                name="tenant_key")
            made += 1
        except Exception as e:
            logger.warning("[tenant-key] index ensure failed on %s: %s", coll, e)
    return made


class TenantKeyState(TypedDict):
    before: dict            # collection → missing-count
    healed: dict            # collection → healed-count
    unresolved: dict        # collection → docs with no email at all (flagged)
    audit: dict
    error: Optional[str]


async def _census(state: TenantKeyState) -> dict:
    before = {}
    for coll in REGISTRY:
        n = await _db()[coll].count_documents({
            "$or": [{"institution_id": {"$exists": False}},
                    {"student_email": {"$exists": False}}]})
        if n:
            before[coll] = n
    if before:
        logger.warning("[tenant-key] docs missing composite key: %s", before)
    return {"before": before}


async def _heal(state: TenantKeyState) -> dict:
    """Backfill both key fields. Institution resolution is canonicalized and
    fail-closed (unknown → the email itself = private tenant, same rule as
    everywhere else). Docs with no email at ALL are counted and left — we
    never guess an owner."""
    from app.grounding.institution import resolve_institution_id
    healed: dict[str, int] = {}
    unresolved: dict[str, int] = {}
    inst_cache: dict[str, str] = {}
    for coll, email_field in REGISTRY.items():
        if coll not in state["before"]:
            continue
        cur = _db()[coll].find(
            {"$or": [{"institution_id": {"$exists": False}},
                     {"student_email": {"$exists": False}}]},
            {email_field: 1, "student_email": 1})
        n_healed = n_unresolved = 0
        async for doc in cur:
            email = doc.get("student_email") or doc.get(email_field)
            if not email:
                n_unresolved += 1
                continue
            if email not in inst_cache:
                inst_cache[email] = await resolve_institution_id(email)
            await _db()[coll].update_one(
                {"_id": doc["_id"]},
                {"$set": {"student_email": email,
                          "institution_id": inst_cache[email]}})
            n_healed += 1
        if n_healed:
            healed[coll] = n_healed
        if n_unresolved:
            unresolved[coll] = n_unresolved
    return {"healed": healed, "unresolved": unresolved}


async def _provenance(state: TenantKeyState) -> dict:
    if not state["before"]:
        return {}
    try:
        await _db()["tenant_key_violations"].insert_one({
            "at": datetime.now(timezone.utc).isoformat(),
            "missing": state["before"],
            "healed": state["healed"],
            "unresolved": state["unresolved"],
        })
    except Exception as e:
        logger.warning("[tenant-key] provenance write failed: %s", e)
    return {}


async def _audit(state: TenantKeyState) -> dict:
    await ensure_tenant_indexes()
    remaining = {}
    for coll, email_field in REGISTRY.items():
        # docs that HAVE an owner but still lack the composite key = violation;
        # ownerless docs are the acknowledged 'unresolved' finding.
        n = await _db()[coll].count_documents({
            email_field: {"$exists": True, "$ne": None},
            "$or": [{"institution_id": {"$exists": False}},
                    {"student_email": {"$exists": False}}]})
        if n:
            remaining[coll] = n
    audit = {"status": "violation" if remaining else "ok",
             "remaining": remaining,
             "healed": state.get("healed", {}),
             "unresolved": state.get("unresolved", {})}
    if remaining:
        logger.warning("[tenant-key] AUDIT: still missing after heal: %s",
                       remaining)
    return {"audit": audit}


def build_graph():
    g = StateGraph(TenantKeyState)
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


async def enforce_tenant_keys() -> dict:
    final = await build_graph().ainvoke({
        "before": {}, "healed": {}, "unresolved": {}, "audit": {},
        "error": None})
    return {"status": final.get("audit", {}).get("status", "unknown"),
            "missing_before": final.get("before", {}),
            "healed": final.get("healed", {}),
            "unresolved": final.get("unresolved", {}),
            "audit": final.get("audit", {})}
