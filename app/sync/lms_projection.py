"""LMS-side projection sweep — applies the universal projection contract
to nodes the TypeScript agents service writes (course / module / grade /
calendar event).

The agents container (Node) writes :LMSCourse, :LMSModule, :LMSGrade,
:LMSCalendarEvent without embeddings.  This sweep runs after the agents
finish and projects every unprojected node into an :LMSChunk via
`app.graph.agent_projection`, so the chat agents can find them through
semantic retrieval.

Idempotent: the "needs projection" filter is the absence of a chunk at
the projected id, so re-runs only embed new nodes.  Future scale move
is to write the projection directly from the TS agents (one Voyage
client there); for now this Python sweep is the chosen seam because
it keeps every projection-text builder in one file.

Hook points:
  * post_auth_graph chain — runs after CourseAgent / GradeSync land
  * POST /api/sync/project-lms-nodes — manual trigger
  * scripts/backfill_projections.py --kind=lms_all --email=X | --all
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from app.graph.agent_projection import (
    ProjectionRecord,
    project_batch,
    projection_chunk_id,
    text_for_email_action_item,
    text_for_email_deadline,
    text_for_lms_calendar_event,
    text_for_lms_course,
    text_for_lms_grade,
    text_for_lms_module,
)
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


# ── Pull helpers — one per source kind. Each returns the list of
#    (ProjectionRecord, source_node_id) for nodes that don't yet have
#    a projection chunk in the graph. ───────────────────────────────────


def _ids_already_projected(graph, source_kind: str) -> set[str]:
    """Set of source_node_ids that already have a projection chunk so
    we don't re-embed them.  Cheap — one Falkor query per source kind."""
    rows = graph.query(
        "MATCH (k:LMSChunk) "
        "WHERE k.is_projection = true AND k.source_kind = $kind "
        "RETURN k.source_node_id",
        {"kind": source_kind},
    ).result_set
    return {r[0] for r in rows if r and r[0]}


def _course_records(graph, student_email: str,
                    course_lms_id: str | None = None) -> list[ProjectionRecord]:
    done = _ids_already_projected(graph, "lms_course")
    cypher = "MATCH (c:LMSCourse {student_email: $email}) "
    params: dict = {"email": student_email}
    if course_lms_id:
        cypher += "WHERE c.lms_id = $cid "
        params["cid"] = course_lms_id
    cypher += ("RETURN c.lms_id, coalesce(c.code, '') AS code, "
               "       coalesce(c.title, '') AS title, "
               "       coalesce(c.term, '') AS term")
    rows = graph.query(cypher, params).result_set
    out: list[ProjectionRecord] = []
    for lms_id, code, title, term in rows:
        if not lms_id or lms_id in done:
            continue
        out.append(ProjectionRecord(
            source_kind="lms_course",
            source_node_label="LMSCourse",
            source_node_key_prop="lms_id",
            source_node_id=lms_id,
            text=text_for_lms_course(code=code, title=title, term=term or None),
        ))
    return out


def _module_records(graph, student_email: str,
                    course_lms_id: str | None = None) -> list[ProjectionRecord]:
    done = _ids_already_projected(graph, "lms_module")
    cypher = (
        "MATCH (c:LMSCourse {student_email: $email})"
        "  -[:HAS_MODULE*1..3]->(m:LMSModule {student_email: $email}) "
    )
    params: dict = {"email": student_email}
    if course_lms_id:
        cypher += "WHERE c.lms_id = $cid "
        params["cid"] = course_lms_id
    cypher += ("RETURN m.lms_id, coalesce(c.code, '') AS code, "
               "       coalesce(m.title, '') AS title")
    rows = graph.query(cypher, params).result_set
    out: list[ProjectionRecord] = []
    seen: set[str] = set()
    for lms_id, code, title in rows:
        if not lms_id or lms_id in done or lms_id in seen:
            continue
        seen.add(lms_id)
        out.append(ProjectionRecord(
            source_kind="lms_module",
            source_node_label="LMSModule",
            source_node_key_prop="lms_id",
            source_node_id=lms_id,
            text=text_for_lms_module(course_code=code, title=title),
        ))
    return out


def _grade_records(graph, student_email: str,
                   course_lms_id: str | None = None) -> list[ProjectionRecord]:
    """LMSGrade canonical fields per the TS persist layer:
        item_name, points_earned, points_possible, letter_grade,
        last_crawled_at.  No `item` / `title` / `date` fields.  Letter
        grade is appended to the projection text when present so a
        chat query like "what did I get a B on" can find them."""
    done = _ids_already_projected(graph, "lms_grade")
    cypher = (
        "MATCH (c:LMSCourse {student_email: $email})"
        "  -[:HAS_GRADE]->(g:LMSGrade {student_email: $email}) "
    )
    params: dict = {"email": student_email}
    if course_lms_id:
        cypher += "WHERE c.lms_id = $cid "
        params["cid"] = course_lms_id
    cypher += ("RETURN g.lms_id, coalesce(c.code, '') AS code, "
               "       coalesce(g.item_name, '') AS item, "
               "       g.points_earned, g.points_possible, "
               "       coalesce(g.letter_grade, '') AS letter, "
               "       coalesce(g.last_crawled_at, '') AS when_iso")
    rows = graph.query(cypher, params).result_set
    out: list[ProjectionRecord] = []
    for lms_id, code, item, earned, possible, letter, when_iso in rows:
        if not lms_id or lms_id in done:
            continue
        e = _to_float(earned)
        p = _to_float(possible)
        pct = (100.0 * e / p) if (e is not None and p) else None
        # Letter grade is high-signal — append directly to the item text
        # so the projection-text builder doesn't lose it.
        item_with_letter = item if not letter else f"{item} ({letter})"
        out.append(ProjectionRecord(
            source_kind="lms_grade",
            source_node_label="LMSGrade",
            source_node_key_prop="lms_id",
            source_node_id=lms_id,
            text=text_for_lms_grade(
                course_code=code, item=item_with_letter,
                earned=e, possible=p, pct=pct,
                when_iso=str(when_iso) if when_iso else None,
            ),
        ))
    return out


def _action_item_records(graph, student_email: str) -> list[ProjectionRecord]:
    """Email-mined :ActionItem (written by app.mining.golden_record).
    No-op for students without email data."""
    done = _ids_already_projected(graph, "action_item")
    rows = graph.query(
        "MATCH (a:ActionItem {student_email: $email}) "
        "RETURN a.id, coalesce(a.description, '') AS description, "
        "       coalesce(a.type, '') AS action_type, "
        "       coalesce(a.priority, '') AS priority, "
        "       coalesce(a.due_date, '') AS due_date, "
        "       coalesce(a.source_subject, '') AS subject",
        {"email": student_email},
    ).result_set
    out: list[ProjectionRecord] = []
    for aid, description, action_type, priority, due_date, subject in rows:
        if not aid or aid in done:
            continue
        out.append(ProjectionRecord(
            source_kind="action_item",
            source_node_label="ActionItem",
            source_node_key_prop="id",
            source_node_id=aid,
            text=text_for_email_action_item(
                description=description, action_type=action_type or None,
                priority=priority or None, due_date=due_date or None,
                source_email_subject=subject or None,
            ),
        ))
    return out


def _deadline_records(graph, student_email: str) -> list[ProjectionRecord]:
    """Email-mined :Deadline (written by app.mining.golden_record).
    No-op for students without email data."""
    done = _ids_already_projected(graph, "email_deadline")
    rows = graph.query(
        "MATCH (d:Deadline {student_email: $email}) "
        "RETURN d.id, coalesce(d.title, '') AS title, "
        "       coalesce(d.due_date, '') AS due_date, "
        "       coalesce(d.course_code, '') AS course_code, "
        "       coalesce(d.type, '') AS deadline_type, "
        "       coalesce(d.source_subject, '') AS subject",
        {"email": student_email},
    ).result_set
    out: list[ProjectionRecord] = []
    for did, title, due_date, course_code, deadline_type, subject in rows:
        if not did or did in done:
            continue
        out.append(ProjectionRecord(
            source_kind="email_deadline",
            source_node_label="Deadline",
            source_node_key_prop="id",
            source_node_id=did,
            text=text_for_email_deadline(
                title=title, due_date=due_date or None,
                course_code=course_code or None,
                deadline_type=deadline_type or None,
                source_email_subject=subject or None,
            ),
        ))
    return out


def _calendar_event_records(graph, student_email: str,
                            course_lms_id: str | None = None) -> list[ProjectionRecord]:
    done = _ids_already_projected(graph, "lms_calendar_event")
    # When course-scoped, switch OPTIONAL MATCH to required and filter by
    # course lms_id — events without a course anchor are excluded.
    if course_lms_id:
        cypher = (
            "MATCH (c:LMSCourse {student_email: $email})"
            "  -[:HAS_CALENDAR_EVENT|HAS_MODULE*0..2]->"
            "  (e:LMSCalendarEvent {student_email: $email}) "
            "WHERE c.lms_id = $cid "
            "RETURN e.lms_id, coalesce(c.code, '') AS code, "
            "       coalesce(toString(e.start), '') AS start, "
            "       coalesce(toString(e.end), '') AS endi, "
            "       coalesce(e.title, '') AS title, "
            "       coalesce(e.location, '') AS location"
        )
        params = {"email": student_email, "cid": course_lms_id}
    else:
        cypher = (
            "MATCH (e:LMSCalendarEvent {student_email: $email}) "
            "OPTIONAL MATCH (c:LMSCourse {student_email: $email})"
            "  -[:HAS_CALENDAR_EVENT|HAS_MODULE*0..2]->(e) "
            "RETURN e.lms_id, coalesce(c.code, '') AS code, "
            "       coalesce(toString(e.start), '') AS start, "
            "       coalesce(toString(e.end), '') AS endi, "
            "       coalesce(e.title, '') AS title, "
            "       coalesce(e.location, '') AS location"
        )
        params = {"email": student_email}
    rows = graph.query(cypher, params).result_set
    out: list[ProjectionRecord] = []
    seen: set[str] = set()
    for lms_id, code, start, endi, title, location in rows:
        if not lms_id or lms_id in done or lms_id in seen:
            continue
        if not start:
            continue
        seen.add(lms_id)
        out.append(ProjectionRecord(
            source_kind="lms_calendar_event",
            source_node_label="LMSCalendarEvent",
            source_node_key_prop="lms_id",
            source_node_id=lms_id,
            text=text_for_lms_calendar_event(
                course_code=code or None, start_iso=start,
                end_iso=endi or None, title=title,
                location=location or None,
            ),
        ))
    return out


# ── Public sweep ───────────────────────────────────────────────────────


async def project_lms_nodes(
    student_email: str,
    course_lms_id: str | None = None,
) -> dict:
    """Project all unprojected LMS-side nodes for one student.

    Returns per-kind counts.  Idempotent: nodes already projected are
    skipped via _ids_already_projected.

    When course_lms_id is set, scope to one course — only the
    course-bound kinds (lms_course, lms_module, lms_grade,
    lms_calendar_event) run; action_item / email_deadline are skipped
    because they aren't course-keyed in the graph.
    """
    graph = get_student_graph(student_email)

    course_scoped_spec = [
        ("lms_course", _course_records),
        ("lms_module", _module_records),
        ("lms_grade", _grade_records),
        ("lms_calendar_event", _calendar_event_records),
    ]
    if course_lms_id:
        spec = course_scoped_spec
    else:
        spec = course_scoped_spec + [
            ("action_item", _action_item_records),
            ("email_deadline", _deadline_records),
        ]

    results: dict[str, dict] = {}
    for kind, fn in spec:
        try:
            # Course-scoped builders accept the filter; the email-mined ones
            # don't (they aren't course-keyed) — selected out of `spec` above.
            if course_lms_id:
                records = fn(graph, student_email, course_lms_id=course_lms_id)
            else:
                records = fn(graph, student_email)
        except Exception as e:
            logger.exception("[lms-proj:%s] %s fetch failed: %s",
                             student_email, kind, e)
            results[kind] = {"pending": 0, "projected": 0,
                             "error": f"fetch: {e!r}"}
            continue
        pending = len(records)
        if not records:
            results[kind] = {"pending": 0, "projected": 0}
            continue
        try:
            projected = await project_batch(
                graph, student_email=student_email, records=records,
            )
        except Exception as e:
            logger.exception("[lms-proj:%s] %s project failed: %s",
                             student_email, kind, e)
            results[kind] = {"pending": pending, "projected": 0,
                             "error": f"project: {e!r}"}
            continue
        results[kind] = {"pending": pending, "projected": projected}
        logger.info("[lms-proj:%s] %s: %d/%d projected",
                    student_email, kind, projected, pending)

    return results


def _to_float(v) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
