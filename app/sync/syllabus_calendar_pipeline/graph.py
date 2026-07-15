"""Syllabus Calendar Pipeline — per-student LangGraph.

Topology:
    START → load_syllabi
              ↓  Send fan-out (bounded by SCP_MAX_SYLLABI)
            process_syllabus  (skip-on-tombstone → extract → write)
              ↓  Annotated reducer
            emit_summary → END

`process_syllabus` is the unit of work:
  1. Compute content hash of the syllabus chunk text
  2. Check Mongo tombstone — same hash → skip entirely (idempotent)
  3. Qwen extracts {recurring_meetings, events} as structured JSON
  4. Write `:SyllabusClassMeeting` + `:SyllabusEvent` nodes idempotently
     (MERGE on content-derived IDs)
  5. Update tombstone

Designed for 10k students:
  * SCP_MAX_SYLLABI bounds per-student concurrency (default 4)
  * Mongo tombstone makes re-runs nearly free for unchanged syllabi
  * One LLM call per syllabus (per change), no per-event round trips
  * Graph writes are per-row with MERGE — safe to re-run mid-pipeline
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import operator
import os
import uuid
from datetime import datetime, timezone
from typing import Annotated, TypedDict

from langgraph.constants import Send
from langgraph.graph import END, START, StateGraph

from app.graph.agent_projection import (
    ProjectionRecord,
    project_batch,
    text_for_class_meeting,
    text_for_office_hours,
    text_for_syllabus_event,
)
from app.neo4j_driver import get_student_graph

from .dedup import (
    content_hash as _content_hash,
    get_tombstone,
    record_tombstone,
)
from .extract import extract_calendar_from_syllabus
from .schemas import (
    ExtractedCalendar, OfficeHours, RecurringMeeting, SyllabusEvent,
)

logger = logging.getLogger(__name__)


SCP_MAX_SYLLABI = int(os.environ.get("SCP_MAX_SYLLABI", "4"))


class PipelineState(TypedDict, total=False):
    student_email: str
    run_id: str
    syllabi: list[dict]
    syllabus_results: Annotated[list[dict], operator.add]
    completed_syllabi: int
    total_meetings_written: int
    total_events_written: int
    total_skipped: int


# ── Nodes ──────────────────────────────────────────────────────────────


async def load_syllabi(state: PipelineState) -> dict:
    """Pull every syllabus-flagged :LMSResource + concatenated chunk text +
    the linked course code (for event → course wiring at write time)."""
    email = state["student_email"]
    graph = get_student_graph(email)
    rows = graph.query(
        "MATCH (r:LMSResource {student_email: $email}) "
        "WHERE coalesce(r.material_kind, r.kind) = 'syllabus' "
        "OPTIONAL MATCH (c:LMSCourse {student_email: $email})"
        "  -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r) "
        "OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk) "
        "WITH r, c, collect(ch.text) AS chunk_texts "
        "RETURN coalesce(r.resource_id, r.id) AS rid, "
        "       coalesce(r.title, '') AS title, "
        "       coalesce(c.code, '') AS course_code_hint, "
        "       coalesce(c.lms_id, '') AS course_lms_id, "
        "       reduce(s='', t IN chunk_texts | s + ' ' + coalesce(t, '')) AS text",
        {"email": email},
    ).result_set
    syllabi = [
        {
            "resource_id": r[0],
            "title": r[1] or "",
            "course_code_hint": r[2] or "",
            "course_lms_id": r[3] or "",
            "text": (r[4] or "").strip(),
        }
        for r in rows
        if r[0] and len((r[4] or "").strip()) >= 100
    ]
    logger.info("[scp:%s] found %d syllabi", email, len(syllabi))
    return {"syllabi": syllabi, "run_id": str(uuid.uuid4())}


def dispatch_syllabi(state: PipelineState):
    syllabi = state.get("syllabi", [])
    if not syllabi:
        return [Send("emit_summary", {})]
    return [
        Send("process_syllabus", {
            "student_email": state["student_email"],
            "run_id": state["run_id"],
            "syllabus": s,
        })
        for s in syllabi
    ]


async def process_syllabus(send_state: dict) -> dict:
    email = send_state["student_email"]
    syl = send_state["syllabus"]
    rid = syl["resource_id"]

    text = syl["text"]
    chash = _content_hash(text)

    # Idempotency: skip extraction if we've already processed this exact
    # content before. BUT — we still need to make sure every existing
    # structured node has a projection chunk, because projections were
    # added to the pipeline after some runs had already landed nodes.
    # Self-healing: on tombstone-skip, sweep the syllabus's existing
    # nodes and project any that are missing.
    tomb = await get_tombstone(email, rid)
    if tomb and tomb.get("content_hash") == chash:
        topped_up = await asyncio.to_thread(
            _project_existing_for_syllabus, email, rid)
        if topped_up:
            logger.info("[scp:%s] skip+top-up %s (projected %d existing)",
                        email, rid[:30], topped_up)
        else:
            logger.info("[scp:%s] skip (unchanged) %s", email, rid[:30])
        return {"syllabus_results": [{
            "syllabus_resource_id": rid,
            "skipped_unchanged": True,
            "topped_up_projections": topped_up,
            "meetings_written": 0, "events_written": 0,
        }]}

    # Extract
    try:
        cal = await extract_calendar_from_syllabus(text)
    except Exception as e:
        logger.exception("[scp:%s] extract failed for %s: %s", email, rid[:30], e)
        return {"syllabus_results": [{
            "syllabus_resource_id": rid,
            "meetings_written": 0, "events_written": 0,
            "errors": [f"extract: {e!r}"],
        }]}

    # Write source nodes (SyllabusClassMeeting, SyllabusEvent) + capture
    # the ids we successfully wrote so we can project each one as an
    # agent-visible :LMSChunk.
    course_code = (cal.course_code or syl.get("course_code_hint") or "").strip()
    written = await asyncio.to_thread(
        _write_calendar, email, rid, course_code,
        syl.get("course_lms_id") or "", cal,
    )

    # Universal projection contract — embed every structured node we just
    # wrote so the chat agents can find them via semantic retrieval.
    # See app/graph/agent_projection.py.
    try:
        graph = get_student_graph(email)
        records: list[ProjectionRecord] = []
        for m, mid in written.get("meeting_ids", []):
            records.append(ProjectionRecord(
                source_kind="syllabus_class_meeting",
                source_node_label="SyllabusClassMeeting",
                source_node_key_prop="meeting_id",
                source_node_id=mid,
                text=text_for_class_meeting(
                    course_code=course_code,
                    section=m.section,
                    weekdays=list(m.weekdays),
                    start_time=m.start_time, end_time=m.end_time,
                    room=m.room, instructor=m.instructor,
                ),
            ))
        for ev, eid in written.get("event_ids", []):
            records.append(ProjectionRecord(
                source_kind="syllabus_event",
                source_node_label="SyllabusEvent",
                source_node_key_prop="event_id",
                source_node_id=eid,
                text=text_for_syllabus_event(
                    course_code=course_code, date_iso=ev.date,
                    kind=ev.kind, title=ev.title, section=ev.section,
                ),
            ))
        for oh, ohid in written.get("office_hours_ids", []):
            records.append(ProjectionRecord(
                source_kind="office_hours",
                source_node_label="OfficeHours",
                source_node_key_prop="office_hours_id",
                source_node_id=ohid,
                text=text_for_office_hours(
                    course_code=course_code, instructor=oh.instructor,
                    weekdays=list(oh.weekdays),
                    start_time=oh.start_time, end_time=oh.end_time,
                    location=oh.location, notes=oh.notes,
                ),
            ))
        if records:
            projected = await project_batch(graph, student_email=email,
                                            records=records)
            logger.info("[scp:%s] %s: projected %d/%d chunks",
                        email, rid[:30], projected, len(records))
    except Exception as e:
        logger.warning("[scp:%s] projection step failed: %s", email, e)

    # Tombstone
    try:
        await record_tombstone(
            student_email=email, syllabus_resource_id=rid,
            content_hash_value=chash,
            meetings=written["meetings"], events=written["events"],
            course_code=course_code or None, term=cal.term,
        )
    except Exception as e:
        logger.warning("[scp:%s] tombstone write failed: %s", email, e)

    logger.info("[scp:%s] %s: meetings=%d events=%d",
                email, rid[:30], written["meetings"], written["events"])
    return {"syllabus_results": [{
        "syllabus_resource_id": rid,
        "course_code": course_code or None,
        "term": cal.term,
        "meetings_written": written["meetings"],
        "events_written": written["events"],
    }]}


async def emit_summary(state: PipelineState) -> dict:
    results = state.get("syllabus_results", [])
    skipped = sum(1 for r in results if r.get("skipped_unchanged"))
    total_meetings = sum(r.get("meetings_written", 0) for r in results)
    total_events = sum(r.get("events_written", 0) for r in results)
    logger.info(
        "[scp:%s] DONE syllabi=%d skipped=%d meetings=%d events=%d",
        state.get("student_email", "?"), len(results), skipped,
        total_meetings, total_events,
    )
    return {
        "completed_syllabi": len(results),
        "total_meetings_written": total_meetings,
        "total_events_written": total_events,
        "total_skipped": skipped,
    }


# ── Graph writes ───────────────────────────────────────────────────────


def _meeting_id(syllabus_rid: str, m: RecurringMeeting) -> str:
    key = "|".join([
        syllabus_rid,
        m.section or "",
        ",".join(m.weekdays),
        m.start_time or "",
        m.end_time or "",
        m.room or "",
    ])
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def _event_id(syllabus_rid: str, ev: SyllabusEvent) -> str:
    key = "|".join([
        syllabus_rid,
        ev.date,
        ev.kind,
        (ev.title or "").lower(),
        ev.section or "",
    ])
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def _office_hours_id(syllabus_rid: str, oh: OfficeHours) -> str:
    key = "|".join([
        syllabus_rid,
        (oh.instructor or "").lower(),
        ",".join(oh.weekdays),
        oh.start_time or "",
        oh.end_time or "",
        (oh.location or "").lower(),
        (oh.notes or "").lower(),
    ])
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def _project_existing_for_syllabus(student_email: str,
                                   syllabus_rid: str) -> int:
    """Find structured nodes already attached to this syllabus that
    don't yet have a projection chunk, and project them.  Used on
    tombstone-skip so historical nodes (written before the projection
    step landed) self-heal on the next run."""
    graph = get_student_graph(student_email)

    # Already-projected ids for this syllabus, by source_kind.
    done_meetings = {r[0] for r in graph.query(
        "MATCH (src:LMSResource)-[:HAS_CLASS_MEETING]->(m:SyllabusClassMeeting) "
        "  -[:HAS_CHUNK]->(k:LMSChunk {is_projection: true, "
        "    source_kind: 'syllabus_class_meeting'}) "
        "WHERE coalesce(src.resource_id, src.id) = $rid "
        "RETURN m.meeting_id",
        {"rid": syllabus_rid},
    ).result_set if r and r[0]}
    done_events = {r[0] for r in graph.query(
        "MATCH (src:LMSResource)-[:HAS_SYLLABUS_EVENT]->(e:SyllabusEvent) "
        "  -[:HAS_CHUNK]->(k:LMSChunk {is_projection: true, "
        "    source_kind: 'syllabus_event'}) "
        "WHERE coalesce(src.resource_id, src.id) = $rid "
        "RETURN e.event_id",
        {"rid": syllabus_rid},
    ).result_set if r and r[0]}

    # All structured nodes attached to this syllabus + their fields.
    meeting_rows = graph.query(
        "MATCH (src:LMSResource)-[:HAS_CLASS_MEETING]->(m:SyllabusClassMeeting) "
        "WHERE coalesce(src.resource_id, src.id) = $rid "
        "RETURN m.meeting_id, m.course_code, m.section, m.weekdays, "
        "       m.start_time, m.end_time, m.room, m.instructor",
        {"rid": syllabus_rid},
    ).result_set
    event_rows = graph.query(
        "MATCH (src:LMSResource)-[:HAS_SYLLABUS_EVENT]->(e:SyllabusEvent) "
        "WHERE coalesce(src.resource_id, src.id) = $rid "
        "RETURN e.event_id, e.course_code, e.date, e.kind, e.title, e.section",
        {"rid": syllabus_rid},
    ).result_set

    records = []
    for r in meeting_rows:
        mid, course_code, section, weekdays, start, end, room, instr = r
        if not mid or mid in done_meetings:
            continue
        records.append(ProjectionRecord(
            source_kind="syllabus_class_meeting",
            source_node_label="SyllabusClassMeeting",
            source_node_key_prop="meeting_id",
            source_node_id=mid,
            text=text_for_class_meeting(
                course_code=course_code or "", section=section or None,
                weekdays=list(weekdays) if weekdays else [],
                start_time=start or None, end_time=end or None,
                room=room or None, instructor=instr or None,
            ),
        ))
    for r in event_rows:
        eid, course_code, date_iso, kind, title, section = r
        if not eid or eid in done_events:
            continue
        records.append(ProjectionRecord(
            source_kind="syllabus_event",
            source_node_label="SyllabusEvent",
            source_node_key_prop="event_id",
            source_node_id=eid,
            text=text_for_syllabus_event(
                course_code=course_code or "",
                date_iso=date_iso or "",
                kind=kind or "event", title=title or "",
                section=section or None,
            ),
        ))

    if not records:
        return 0
    import asyncio as _asyncio
    return _asyncio.run(project_batch(
        graph, student_email=student_email, records=records,
    ))


def _write_calendar(
    student_email: str, syllabus_rid: str,
    course_code: str, course_lms_id: str,
    cal: ExtractedCalendar,
) -> dict:
    graph = get_student_graph(student_email)
    now = datetime.now(timezone.utc).isoformat()
    meetings_n = 0
    events_n = 0
    # Capture (model, id) tuples for the projection step.  Only ids the
    # write actually landed are returned so projection doesn't try to
    # link to a node that doesn't exist.
    meeting_ids: list[tuple[RecurringMeeting, str]] = []
    event_ids: list[tuple[SyllabusEvent, str]] = []
    office_hours_ids: list[tuple[OfficeHours, str]] = []

    for m in cal.recurring_meetings:
        mid = _meeting_id(syllabus_rid, m)
        try:
            graph.query(
                "MATCH (src:LMSResource) "
                "WHERE coalesce(src.resource_id, src.id) = $rid "
                "MERGE (mtg:SyllabusClassMeeting "
                "  {meeting_id: $mid, student_email: $email}) "
                "  ON CREATE SET mtg.section = $section, "
                "    mtg.weekdays = $weekdays, mtg.start_time = $start, "
                "    mtg.end_time = $end, mtg.room = $room, "
                "    mtg.instructor = $instructor, mtg.modality = $modality, "
                "    mtg.course_code = $course_code, mtg.term = $term, "
                "    mtg.source_syllabus_resource_id = $rid, "
                "    mtg.created_at = $now "
                "MERGE (src)-[:HAS_CLASS_MEETING]->(mtg)",
                {
                    "rid": syllabus_rid, "mid": mid, "email": student_email,
                    "section": m.section or "",
                    "weekdays": list(m.weekdays),
                    "start": m.start_time or "",
                    "end": m.end_time or "",
                    "room": m.room or "", "instructor": m.instructor or "",
                    "modality": m.modality, "course_code": course_code,
                    "term": cal.term or "", "now": now,
                },
            )
            # Link to LMSCourse if we have the course lms_id
            if course_lms_id:
                graph.query(
                    "MATCH (c:LMSCourse {student_email: $email, lms_id: $cid}) "
                    "MATCH (mtg:SyllabusClassMeeting "
                    "  {meeting_id: $mid, student_email: $email}) "
                    "MERGE (c)-[:MEETS_AT]->(mtg)",
                    {"email": student_email, "cid": course_lms_id, "mid": mid},
                )
            meetings_n += 1
            meeting_ids.append((m, mid))
        except Exception as e:
            logger.warning("[scp:%s] meeting write failed: %s",
                           student_email, e)

    for ev in cal.events:
        eid = _event_id(syllabus_rid, ev)
        try:
            graph.query(
                "MATCH (src:LMSResource) "
                "WHERE coalesce(src.resource_id, src.id) = $rid "
                "MERGE (e:SyllabusEvent "
                "  {event_id: $eid, student_email: $email}) "
                "  ON CREATE SET e.date = $date, e.kind = $kind, "
                "    e.title = $title, e.section = $section, "
                "    e.source_section = $source_section, "
                "    e.course_code = $course_code, e.term = $term, "
                "    e.source_syllabus_resource_id = $rid, "
                "    e.created_at = $now "
                "MERGE (src)-[:HAS_SYLLABUS_EVENT]->(e)",
                {
                    "rid": syllabus_rid, "eid": eid, "email": student_email,
                    "date": ev.date, "kind": ev.kind, "title": ev.title,
                    "section": ev.section or "",
                    "source_section": ev.source_section or "",
                    "course_code": course_code, "term": cal.term or "",
                    "now": now,
                },
            )
            if course_lms_id:
                graph.query(
                    "MATCH (c:LMSCourse {student_email: $email, lms_id: $cid}) "
                    "MATCH (e:SyllabusEvent "
                    "  {event_id: $eid, student_email: $email}) "
                    "MERGE (c)-[:HAS_EVENT]->(e)",
                    {"email": student_email, "cid": course_lms_id, "eid": eid},
                )
            events_n += 1
            event_ids.append((ev, eid))
        except Exception as e:
            logger.warning("[scp:%s] event write failed: %s",
                           student_email, e)

    office_hours_n = 0
    for oh in cal.office_hours:
        ohid = _office_hours_id(syllabus_rid, oh)
        try:
            graph.query(
                "MATCH (src:LMSResource) "
                "WHERE coalesce(src.resource_id, src.id) = $rid "
                "MERGE (o:OfficeHours "
                "  {office_hours_id: $ohid, student_email: $email}) "
                "  ON CREATE SET o.instructor = $instructor, "
                "    o.weekdays = $weekdays, o.start_time = $start, "
                "    o.end_time = $end, o.location = $location, "
                "    o.notes = $notes, o.course_code = $course_code, "
                "    o.term = $term, "
                "    o.source_syllabus_resource_id = $rid, "
                "    o.created_at = $now "
                "MERGE (src)-[:HAS_OFFICE_HOURS]->(o)",
                {
                    "rid": syllabus_rid, "ohid": ohid, "email": student_email,
                    "instructor": oh.instructor or "",
                    "weekdays": list(oh.weekdays),
                    "start": oh.start_time or "", "end": oh.end_time or "",
                    "location": oh.location or "", "notes": oh.notes or "",
                    "course_code": course_code, "term": cal.term or "",
                    "now": now,
                },
            )
            if course_lms_id:
                graph.query(
                    "MATCH (c:LMSCourse {student_email: $email, lms_id: $cid}) "
                    "MATCH (o:OfficeHours "
                    "  {office_hours_id: $ohid, student_email: $email}) "
                    "MERGE (c)-[:HAS_OFFICE_HOURS]->(o)",
                    {"email": student_email, "cid": course_lms_id,
                     "ohid": ohid},
                )
            office_hours_n += 1
            office_hours_ids.append((oh, ohid))
        except Exception as e:
            logger.warning("[scp:%s] office_hours write failed: %s",
                           student_email, e)

    return {
        "meetings": meetings_n, "events": events_n,
        "office_hours": office_hours_n,
        "meeting_ids": meeting_ids, "event_ids": event_ids,
        "office_hours_ids": office_hours_ids,
    }


# ── Compile ────────────────────────────────────────────────────────────


def build_pipeline():
    g = StateGraph(PipelineState)
    g.add_node("load_syllabi", load_syllabi)
    g.add_node("process_syllabus", process_syllabus)
    g.add_node("emit_summary", emit_summary)

    g.add_edge(START, "load_syllabi")
    g.add_conditional_edges(
        "load_syllabi", dispatch_syllabi,
        ["process_syllabus", "emit_summary"],
    )
    g.add_edge("process_syllabus", "emit_summary")
    g.add_edge("emit_summary", END)
    return g.compile()


_PIPELINE = None


def get_pipeline():
    global _PIPELINE
    if _PIPELINE is None:
        _PIPELINE = build_pipeline()
    return _PIPELINE


async def run_for_student(student_email: str) -> dict:
    pipeline = get_pipeline()
    return await pipeline.ainvoke(
        {"student_email": student_email},
        config={"recursion_limit": 200,
                "max_concurrency": SCP_MAX_SYLLABI},
    )
