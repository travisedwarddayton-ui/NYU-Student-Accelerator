"""Discussion deadline extraction (G1).

For each :LMSDiscussion with body text, ask Qwen3-30B to extract any
"due by ...", "respond by ...", or other date-bearing deadline phrases.
Write them as :SyllabusEvent rows linked to both the discussion AND
the course, so reports_graph.load_deadlines picks them up uniformly
alongside syllabus-extracted events.

Idempotent via a Mongo tombstone keyed on
  (student_email, discussion_lms_id, body_hash)
so re-runs skip unchanged discussions at zero LLM cost.

Hooked into post_auth_graph after the syllabus_calendar_pipeline.

Cost: 12 discussions × ~3 s per Qwen call ≈ 36 s per student.  Most
discussions return zero events, so the cost-to-value ratio is fine.
For 10k students this is ~100 hours of GPU time — acceptable as a
background sweep.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone

from app.graph.agent_projection import (
    ProjectionRecord,
    project_batch,
    text_for_syllabus_event,
)
from app.neo4j_driver import get_student_graph
from app.qwen import chat_json, QwenError

logger = logging.getLogger(__name__)

_COLLECTION = "discussion_deadline_runs"
_MAX_INPUT_CHARS = 4000


SYSTEM = """/no_think
You are reading a course-discussion post body looking for student-facing
deadlines: response due dates, posting deadlines, peer-review windows,
quiz-by dates.

For each distinct deadline mentioned, emit a JSON object with:
  date  : YYYY-MM-DD (resolve relative dates if a posting date is given)
  kind  : "assignment_due" | "reading_due" | "exam" | "other"
  title : a short title for the deadline (≤ 80 chars)

Output ONLY:
  { "events": [ ... ] }

Rules:
- Only emit dated items. No date, no event.
- Skip historic dates and general background context.
- If no deadlines, return {"events": []}.
- No reasoning, no preamble, no code fences."""


def _body_hash(body: str) -> str:
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[_COLLECTION]


async def _tombstone_get(student_email: str, discussion_lms_id: str) -> dict | None:
    key = f"{student_email}:{discussion_lms_id}"
    return await _coll().find_one({"_id": key})


async def _tombstone_set(student_email: str, discussion_lms_id: str,
                         body_hash_value: str, events_n: int) -> None:
    key = f"{student_email}:{discussion_lms_id}"
    await _coll().update_one(
        {"_id": key},
        {"$set": {
            "student_email": student_email,
            "discussion_lms_id": discussion_lms_id,
            "body_hash": body_hash_value,
            "events_extracted": events_n,
            "extracted_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )


def _event_id(discussion_lms_id: str, ev: dict) -> str:
    key = "|".join([
        discussion_lms_id,
        ev.get("date", ""),
        ev.get("kind", ""),
        (ev.get("title") or "").lower(),
    ])
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


async def extract_discussion_deadlines(student_email: str) -> dict:
    """Sweep every :LMSDiscussion for the student, extract deadlines,
    write :SyllabusEvent, project."""
    graph = get_student_graph(student_email)
    rows = graph.query(
        "MATCH (c:LMSCourse {student_email: $email})"
        "  -[:HAS_DISCUSSION]->(d:LMSDiscussion {student_email: $email}) "
        "RETURN d.lms_id, coalesce(c.code, '') AS code, "
        "       coalesce(c.lms_id, '') AS course_lms_id, "
        "       coalesce(d.title, '') AS title, "
        "       coalesce(d.body, '') AS body",
        {"email": student_email},
    ).result_set

    total_processed = 0
    total_skipped = 0
    total_events = 0
    project_records: list[ProjectionRecord] = []
    written_events: list[tuple[str, str]] = []  # (course_code, event_id)

    for r in rows:
        d_lms_id, course_code, course_lms_id, title, body = r
        if not d_lms_id:
            continue
        body = (body or "").strip()[:_MAX_INPUT_CHARS]
        if len(body) < 60:
            continue

        bh = _body_hash(body)
        tomb = await _tombstone_get(student_email, d_lms_id)
        if tomb and tomb.get("body_hash") == bh:
            total_skipped += 1
            continue

        total_processed += 1
        try:
            data = await chat_json(
                [{"role": "system", "content": SYSTEM},
                 {"role": "user", "content":
                  f"Discussion title: {title}\n\nBody:\n{body}"}],
                max_tokens=800, temperature=0.1,
            )
        except QwenError as e:
            logger.warning("[disc-deadlines] qwen error for %s: %s",
                           d_lms_id, e)
            continue

        events = (data or {}).get("events", []) if isinstance(data, dict) else []
        ok_events: list[dict] = []
        for ev in events:
            date = ev.get("date") or ""
            kind = ev.get("kind") or "other"
            ttl = (ev.get("title") or "").strip()[:80]
            if not date or not ttl:
                continue
            try:
                datetime.fromisoformat(date)
            except Exception:
                continue
            ok_events.append({"date": date, "kind": kind, "title": ttl})

        now = datetime.now(timezone.utc).isoformat()
        for ev in ok_events:
            eid = _event_id(d_lms_id, ev)
            try:
                graph.query(
                    "MATCH (d:LMSDiscussion "
                    "  {lms_id: $dlms, student_email: $email}) "
                    "MERGE (e:SyllabusEvent "
                    "  {event_id: $eid, student_email: $email}) "
                    "  ON CREATE SET e.date = $date, e.kind = $kind, "
                    "    e.title = $title, e.course_code = $code, "
                    "    e.source_origin = 'discussion', "
                    "    e.source_discussion_lms_id = $dlms, "
                    "    e.created_at = $now "
                    "MERGE (d)-[:HAS_EVENT]->(e)",
                    {"dlms": d_lms_id, "email": student_email,
                     "eid": eid, "date": ev["date"], "kind": ev["kind"],
                     "title": ev["title"], "code": course_code, "now": now},
                )
                if course_lms_id:
                    graph.query(
                        "MATCH (c:LMSCourse {student_email: $email, lms_id: $cid}) "
                        "MATCH (e:SyllabusEvent {event_id: $eid, student_email: $email}) "
                        "MERGE (c)-[:HAS_EVENT]->(e)",
                        {"email": student_email, "cid": course_lms_id,
                         "eid": eid},
                    )
                total_events += 1
                written_events.append((course_code, eid))
                project_records.append(ProjectionRecord(
                    source_kind="syllabus_event",
                    source_node_label="SyllabusEvent",
                    source_node_key_prop="event_id",
                    source_node_id=eid,
                    text=text_for_syllabus_event(
                        course_code=course_code, date_iso=ev["date"],
                        kind=ev["kind"], title=ev["title"],
                    ),
                ))
            except Exception as e:
                logger.warning("[disc-deadlines] event write failed: %s", e)

        await _tombstone_set(student_email, d_lms_id, bh, len(ok_events))

    projected = 0
    if project_records:
        try:
            projected = await project_batch(
                graph, student_email=student_email,
                records=project_records,
            )
        except Exception as e:
            logger.warning("[disc-deadlines] projection batch failed: %s", e)

    logger.info("[disc-deadlines:%s] processed=%d skipped=%d events=%d projected=%d",
                student_email, total_processed, total_skipped,
                total_events, projected)
    return {
        "processed": total_processed,
        "skipped_unchanged": total_skipped,
        "events_written": total_events,
        "projected": projected,
    }
