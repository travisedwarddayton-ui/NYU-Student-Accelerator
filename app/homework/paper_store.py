"""Per-assignment paper draft — MongoDB append-only version store.

The paper is DOCUMENT STATE, not knowledge: nothing here is embedded or
retrieved by similarity, so it lives in the Mongo registry, not FalkorDB
(migrated 2026-07-14; see app/homework/paper_migration_graph.py). Assignment
ownership is still proven against the student's graph before a paper is
created — the LMS nodes stay in FalkorDB.

Two collections:

  papers          one doc per (student_email, assignment_lms_id) — the paper's
                  identity key, present in every filter — holding the latest
                  materialized state + ``version``.
  paper_versions  append-only, immutable. One doc per committed write:
                  {student_email, assignment_lms_id, version, op, ts,
                  snapshot}. Never updated, never deleted.

Both collections carry the MANDATORY tenant composite key pair
(institution_id, student_email) — registered in app/schema/tenant_keys.py
REGISTRY, stamped on every insert, censused/healed at boot like every other
student-state collection.

Concurrency (hundreds of students, no Mongo transactions on a standalone
server): the unique index on (email, aid, version) is the arbiter. A writer
reads head.version=N, applies its mutation, and INSERTS version N+1 — when two
writers race, exactly one insert lands; the loser reloads the winner's state
and retries on top of it. No lost updates, and papers of different students
never contend at all. A writer that dies between version-insert and
head-update leaves the head one version behind its own history; the next
writer detects that and rolls the head forward first.

Revert is non-destructive: restoring version K appends a NEW version whose
snapshot copies K. History is never rewritten.

Shape of a segment (unchanged from the FalkorDB era, parallel to outline):
  {title, status, blocks, citations, grounding, word_count, brief?}
  status ∈ pending | draft | approved
"""
from __future__ import annotations

import asyncio
import copy
import logging
import re
from datetime import datetime, timezone

from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError

from app.config import settings
from app.mongo_driver import get_db

logger = logging.getLogger(__name__)

_ALLOWED_INLINE = re.compile(r"<[^>]*>")
_BARE_OK = re.compile(r"</?(?:b|strong|i|em|u|br)\s*/?>", re.I)

HEADS = "papers"
VERSIONS = "paper_versions"

# The canonical mutable state of a paper — exactly what a version snapshots.
STATE_FIELDS = ("title", "course_lms_id", "scope", "criteria",
                "criteria_src_hash", "parked", "outline", "segments")

_MAX_COMMIT_RETRIES = 8


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _key(email: str, assignment_lms_id: str) -> dict:
    """The mandatory composite key pair. Every read and write filters on BOTH —
    a missing half is a bug upstream, and we fail closed on it."""
    if not email or not assignment_lms_id:
        raise ValueError("student_email and assignment_lms_id are both required")
    return {"student_email": email, "assignment_lms_id": str(assignment_lms_id)}


def _heads():
    return get_db()[HEADS]


def _versions():
    return get_db()[VERSIONS]


async def ensure_paper_indexes() -> None:
    """Idempotent; called from the app lifespan next to the registry indexes."""
    await _heads().create_index(
        [("student_email", ASCENDING), ("assignment_lms_id", ASCENDING)],
        unique=True)
    await _versions().create_index(
        [("student_email", ASCENDING), ("assignment_lms_id", ASCENDING),
         ("version", ASCENDING)],
        unique=True)
    logger.info("paper store indexes ensured (papers + paper_versions)")


def _state_of(doc: dict) -> dict:
    return {f: copy.deepcopy(doc.get(f)) for f in STATE_FIELDS}


def _public(head: dict) -> dict:
    """The dict shape the API has always returned, plus ``version``."""
    return {"assignment_lms_id": head["assignment_lms_id"],
            "title": head.get("title") or "",
            "criteria": head.get("criteria") or [],
            "parked": head.get("parked") or [],
            "criteria_src_hash": head.get("criteria_src_hash"),
            "course_lms_id": head.get("course_lms_id"),
            "outline": head.get("outline") or [],
            "segments": head.get("segments") or [],
            "scope": head.get("scope") or "all",
            "updated_at": head.get("updated_at"),
            "version": head.get("version")}


async def load_paper(email: str, assignment_lms_id: str) -> dict | None:
    head = await _heads().find_one(_key(email, assignment_lms_id))
    return _public(head) if head else None


def _assignment_owned(email: str, assignment_lms_id: str) -> bool:
    """Prove the assignment belongs to this student (belt) — the LMS graph
    stays in FalkorDB; only the paper itself lives in Mongo."""
    from app.neo4j_driver import get_student_graph
    res = get_student_graph(email).query(
        "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse)"
        "-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id:$aid}) RETURN a.lms_id",
        {"e": email, "aid": assignment_lms_id})
    return bool(res.result_set)


async def get_or_create_paper(email: str, assignment_lms_id: str,
                              course_lms_id: str | None, title: str) -> dict:
    existing = await load_paper(email, assignment_lms_id)
    if existing:
        return existing
    if not _assignment_owned(email, assignment_lms_id):
        raise ValueError("assignment not found for this student")
    from app.schema.tenant_keys import tenant_stamp
    stamp = await tenant_stamp(email)
    now = _now()
    state = {"title": title, "course_lms_id": course_lms_id, "scope": "all",
             "criteria": [], "criteria_src_hash": None, "parked": [],
             "outline": [], "segments": []}
    head = {**_key(email, assignment_lms_id), **stamp,
            "paper_id": f"paper-{assignment_lms_id}", **state,
            "version": 1, "created_at": now, "updated_at": now}
    try:
        await _heads().insert_one(head)
    except DuplicateKeyError:          # racing create — the other one won
        return await load_paper(email, assignment_lms_id)
    # A crash right here leaves v1 absent from history; harmless — the head
    # carries the state and the next commit appends v2.
    await _versions().insert_one({**_key(email, assignment_lms_id), **stamp,
                                  "version": 1, "op": "create", "ts": now,
                                  "snapshot": state})
    return _public(head)


async def _roll_forward(email: str, assignment_lms_id: str, head: dict) -> None:
    """Crash repair: history is ahead of the head (a writer died between
    version-insert and head-update). Materialize the latest snapshot."""
    latest = await _versions().find_one(_key(email, assignment_lms_id),
                                        sort=[("version", -1)])
    if latest and latest["version"] > head.get("version", 0):
        await _heads().update_one(
            {**_key(email, assignment_lms_id), "version": head["version"]},
            {"$set": {**latest["snapshot"], "version": latest["version"],
                      "updated_at": _now()}})


async def _commit(email: str, assignment_lms_id: str, op: str, mutate) -> dict:
    """Optimistic-concurrency write: mutate(state) -> new state, committed as
    an appended version. Retries on contention; skips the write entirely when
    the mutation is a no-op (autosave flushing unchanged text)."""
    key = _key(email, assignment_lms_id)
    for _ in range(_MAX_COMMIT_RETRIES):
        head = await _heads().find_one(key)
        if not head:
            raise ValueError("no paper for this assignment")
        state = _state_of(head)
        new_state = mutate(state)
        if new_state == _state_of(head):
            return _public(head)
        inst = head.get("institution_id")
        if not inst:                   # pre-stamp head — heal it on this write
            from app.schema.tenant_keys import tenant_stamp
            inst = (await tenant_stamp(email))["institution_id"]
        next_version = head["version"] + 1
        now = _now()
        try:
            await _versions().insert_one({**key, "institution_id": inst,
                                          "version": next_version,
                                          "op": op, "ts": now,
                                          "snapshot": new_state})
        except DuplicateKeyError:      # lost the race (or crashed predecessor)
            await _roll_forward(email, assignment_lms_id, head)
            await asyncio.sleep(0)
            continue
        # Winning the version insert guarantees no one else advanced the head
        # past head["version"], so this matches unless we crash first (repaired
        # by the next writer's _roll_forward).
        await _heads().update_one({**key, "version": head["version"]},
                                  {"$set": {**new_state, "version": next_version,
                                            "institution_id": inst,
                                            "updated_at": now}})
        return _public({**head, **new_state, "version": next_version,
                        "updated_at": now})
    raise RuntimeError("paper write contention not resolved — try again")


# ── the domain operations (same semantics as the FalkorDB-era store) ─────────

async def clear_parked(email: str, assignment_lms_id: str) -> dict:
    def mutate(state):
        state["parked"] = []
        return state
    return await _commit(email, assignment_lms_id, "clear_parked", mutate)


async def save_criteria(email: str, assignment_lms_id: str, criteria: list,
                        src_hash: str | None = None) -> dict:
    """Persist the derived requirements criteria plus the hash of the
    assignment description they were derived FROM — so a changed/cleaned
    prompt makes the cached criteria detectably stale."""
    def mutate(state):
        state["criteria"] = criteria
        state["criteria_src_hash"] = src_hash or ""
        return state
    return await _commit(email, assignment_lms_id, "criteria", mutate)


async def save_outline(email: str, assignment_lms_id: str, outline: list,
                       scope: str = "all") -> dict:
    """Store the outline and (re)initialise the parallel segment slots, keeping
    any already-approved segment whose title still matches. Writing rescued
    from dropped sections is PARKED, never destroyed."""
    def mutate(state):
        prev_segments = list(state.get("segments") or [])
        prev_by_title = {s.get("title"): s for s in prev_segments}
        matched_titles = set()
        segments = []
        for sec in outline:
            t = sec.get("title") or "Section"
            keep = prev_by_title.get(t)
            # NEVER lose the student's words: carry over any section that
            # matches by title and has either approval or written blocks.
            if keep and (keep.get("status") == "approved" or keep.get("blocks")):
                matched_titles.add(t)
                segments.append(keep)
            else:
                segments.append({"title": t, "status": "pending", "blocks": [],
                                 "citations": [], "grounding": "", "word_count": 0})
        parked = list(state.get("parked") or [])
        for seg in prev_segments:
            if seg.get("title") in matched_titles or not seg.get("blocks"):
                continue
            text = "\n\n".join(b.get("text", "") for b in seg["blocks"] if b.get("text"))
            if text.strip():
                parked.append({"title": seg.get("title") or "Section", "text": text})
        state["outline"] = outline
        state["parked"] = parked[-12:]
        state["segments"] = segments
        state["scope"] = scope
        return state
    return await _commit(email, assignment_lms_id, "outline", mutate)


def _segment_at(state: dict, idx: int) -> dict:
    segments = state.get("segments") or []
    if idx < 0 or idx >= len(segments):
        raise ValueError("bad segment index")
    return segments[idx]


async def save_segment_brief(email: str, assignment_lms_id: str, idx: int,
                             brief: dict, status: str | None = None) -> dict:
    """Persist a Socratic section brief (purpose, questions, readings) without
    touching the student's own blocks. Optionally advance pending → status."""
    def mutate(state):
        seg = _segment_at(state, idx)
        seg["brief"] = brief
        if status and seg.get("status") != "approved":
            seg["status"] = status
        return state
    return await _commit(email, assignment_lms_id, "brief", mutate)


def _sanitize_blocks(blocks: list) -> list:
    clean = []
    for b in blocks or []:
        txt = str(b.get("text") or "").strip()
        if not txt:
            continue
        # rich canvas: keep the student's inline formatting, sanitized to a
        # tiny allowlist (b/strong/i/em/u/br, bare tags only) — anything else,
        # attributes included, is stripped so innerHTML round-trips safely
        html = str(b.get("html") or "")
        html = _ALLOWED_INLINE.sub(lambda m: m.group(0)
                                   if _BARE_OK.fullmatch(m.group(0)) else "", html).strip()
        row = {"type": "heading", "level": int(b.get("level", 2) or 2), "text": txt} \
            if b.get("type") == "heading" else {"type": "paragraph", "text": txt}
        if html and html != txt:
            row["html"] = html
        clean.append(row)
    return clean


async def save_segment_blocks(email: str, assignment_lms_id: str, idx: int,
                              blocks: list) -> dict:
    """Persist student-edited blocks for a section (autosave + right-click
    edits). Keeps the section's status/citations/grounding; only the prose
    changes. Identical resaves are no-ops — they append no version."""
    clean = _sanitize_blocks(blocks)

    def mutate(state):
        seg = _segment_at(state, idx)
        seg["blocks"] = clean
        seg["word_count"] = sum(len(b["text"].split())
                                for b in clean if b["type"] == "paragraph")
        return state
    return await _commit(email, assignment_lms_id, "blocks", mutate)


async def set_segment_status(email: str, assignment_lms_id: str, idx: int,
                             status: str) -> dict:
    def mutate(state):
        _segment_at(state, idx)["status"] = status
        return state
    return await _commit(email, assignment_lms_id, "status", mutate)


# ── append-only history ──────────────────────────────────────────────────────

async def list_versions(email: str, assignment_lms_id: str,
                        limit: int = 100) -> list[dict]:
    """Newest first. Light metadata only — fetch a snapshot via get_version."""
    out = []
    cursor = _versions().find(_key(email, assignment_lms_id),
                              {"version": 1, "op": 1, "ts": 1,
                               "snapshot.segments": 1}
                              ).sort("version", -1).limit(limit)
    async for v in cursor:
        segs = (v.get("snapshot") or {}).get("segments") or []
        out.append({"version": v["version"], "op": v["op"], "ts": v["ts"],
                    "words": sum(int(s.get("word_count") or 0) for s in segs),
                    "approved": sum(1 for s in segs if s.get("status") == "approved"),
                    "sections": len(segs)})
    return out


async def get_version(email: str, assignment_lms_id: str, version: int) -> dict | None:
    doc = await _versions().find_one({**_key(email, assignment_lms_id),
                                      "version": int(version)})
    if not doc:
        return None
    return {"version": doc["version"], "op": doc["op"], "ts": doc["ts"],
            **doc["snapshot"]}


async def revert_to_version(email: str, assignment_lms_id: str, version: int) -> dict:
    """Non-destructive revert: appends a NEW version whose snapshot copies the
    old one. History is never rewritten."""
    old = await _versions().find_one({**_key(email, assignment_lms_id),
                                      "version": int(version)})
    if not old:
        raise ValueError("no such version")

    def mutate(state):
        return copy.deepcopy(old["snapshot"])
    return await _commit(email, assignment_lms_id, f"revert:{int(version)}", mutate)


# ── progress read-models (mastery map + week pages) ──────────────────────────

def _progress_from_segments(segments: list) -> dict:
    done = sum(1 for x in segments if x.get("status") == "approved")
    started = any(x.get("blocks") or x.get("status") != "pending" for x in segments)
    return {"total": len(segments), "approved": done, "started": bool(started)}


async def papers_progress(email: str) -> dict[str, dict]:
    """{assignment_lms_id: {total, approved, started}} for every paper the
    student has — the mastery map's read-model."""
    if not email:
        raise ValueError("student_email required")
    out: dict[str, dict] = {}
    async for doc in _heads().find({"student_email": email},
                                   {"assignment_lms_id": 1, "segments": 1}):
        out[str(doc["assignment_lms_id"])] = _progress_from_segments(
            doc.get("segments") or [])
    return out


_sync_client = None


def _sync_db():
    """Sync client for the few callers living in synchronous read paths
    (week-page composition). Lazy singleton; localhost Mongo, sub-ms reads."""
    global _sync_client
    if _sync_client is None:
        from pymongo import MongoClient
        _sync_client = MongoClient(settings.mongo_uri)
    return _sync_client[settings.mongo_db]


def paper_progress_sync(email: str, assignment_lms_id: str) -> dict | None:
    doc = _sync_db()[HEADS].find_one(_key(email, assignment_lms_id),
                                     {"segments": 1})
    if not doc:
        return None
    return _progress_from_segments(doc.get("segments") or [])
