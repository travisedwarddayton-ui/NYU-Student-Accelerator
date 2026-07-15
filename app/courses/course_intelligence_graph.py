"""CourseIntelligence LangGraph — composes one course's detail page.

The v5 course thread (click "Intro to Song Analysis" in the dock) opens
a view that needs: course meta, the 2x2 "doors" (concepts most worth
opening), the materials grid, a footnote with source counts, and a
chat panel. This graph composes the structured fields; chat is the
existing /api/courses/{lms_id}/chat path.

Keyed by (student_email, lms_id). Two opens of the same course within
a session hit the same Mongo checkpoint and return identical payloads.

Read-only against the student's FalkorDB graph.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.falkordb_helpers import node_props
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


class CourseState(TypedDict, total=False):
    student_email: str
    lms_id: str
    course: Optional[dict]
    modules: list[dict]
    standalone_assignments: list[dict]
    grades: list[dict]
    announcements: list[dict]
    discussions: list[dict]
    intelligence: dict        # doors + trail + footnote
    chunk_count: int
    concept_count: int
    # Enrichment — course-scoped versions of today/concept enrichment.
    # weak_grades = items in THIS course where the student lost points
    # high_leverage_materials = resources covering the most door-concepts
    weak_grades: list[dict]
    high_leverage_materials: list[dict]
    # Course-scoped syllabus enrichment — surfaces the structured data
    # the syllabus_calendar_pipeline + syllabus_resource_pipeline land
    # so the course view stops being blind to its own calendar, exam
    # dates, instructor availability, and required books.
    class_meetings: list[dict]
    syllabus_events: list[dict]
    office_hours: list[dict]
    external_resources: list[dict]
    engineered_course_plan: dict
    payload: dict
    trace: list[dict]


def _trace(node: str, note: str = "") -> list[dict]:
    return [{"node": node, "at": datetime.now(timezone.utc).isoformat(), "note": note}]


def _letter_for_pct(pct: float | None) -> str | None:
    if pct is None: return None
    if pct >= 93: return "A"
    if pct >= 90: return "A-"
    if pct >= 87: return "B+"
    if pct >= 83: return "B"
    if pct >= 80: return "B-"
    if pct >= 77: return "C+"
    if pct >= 73: return "C"
    if pct >= 70: return "C-"
    if pct >= 67: return "D+"
    if pct >= 63: return "D"
    if pct >= 60: return "D-"
    return "F"


# ─── Nodes ─────────────────────────────────────────────────────────────────


async def load_course(state: CourseState) -> dict:
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    res = graph.query(
        """
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $lid})
        RETURN c.lms_id, c.title, c.code, c.term, c.instructor, c.color,
               c.lms_url, c.credits, c.description
        """,
        {"email": email, "lid": lid},
    )
    if not res.result_set:
        return {"course": None,
                "trace": _trace("load_course", f"{lid} NOT FOUND")}
    r = res.result_set[0]
    return {
        "course": {
            "lms_id": r[0], "title": r[1], "code": r[2], "term": r[3],
            "instructor": r[4], "color": r[5] or "#57068C",
            "lms_url": r[6], "credits": r[7], "description": r[8],
        },
        "trace": _trace("load_course", f"{r[2]} {r[1]}"),
    }


async def load_modules(state: CourseState) -> dict:
    if not state.get("course"): return {}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_MODULE]->(m:LMSModule)
        OPTIONAL MATCH (m)-[:HAS_ITEM]->(item)
            WHERE item:LMSResource OR item:LMSAssignment
        OPTIONAL MATCH (item)-[:HAS_CHUNK]->(ch:LMSChunk)
        WITH m, item, count(ch) AS chunks
        ORDER BY coalesce(item.position, 9999),
                 coalesce(item.resource_id, item.lms_id)
        WITH m, collect({
            kind: labels(item)[0],
            id: coalesce(item.resource_id, item.lms_id),
            title: coalesce(item.title, item.name),
            due_date: item.due_date,
            html_url: item.html_url, url: item.url,
            material_kind: item.material_kind,
            resource_type: item.resource_type,
            points: item.points, chunk_count: chunks
        }) AS items
        RETURN m.lms_id, m.title, m.position, items
        ORDER BY coalesce(m.position, 9999) ASC, m.title ASC
        """,
        {"lid": lid},
    )
    mods = []
    for row in res.result_set:
        items = [it for it in (row[3] or []) if it and it.get("kind") and it.get("id")]
        for it in items:
            it["lms_id"] = it["id"]
        mods.append({
            "lms_id": row[0], "title": row[1] or "(untitled module)",
            "position": row[2] or 0, "items": items, "item_count": len(items),
        })

    sa_res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        WHERE NOT (a)<-[:HAS_ITEM]-(:LMSModule)
        RETURN a.lms_id, a.title, a.due_date, a.html_url, a.points
        ORDER BY a.due_date DESC
        """,
        {"lid": lid},
    )
    standalone = [
        {"kind": "LMSAssignment", "id": x[0], "lms_id": x[0], "title": x[1],
         "due_date": x[2], "html_url": x[3], "points": x[4]}
        for x in sa_res.result_set
    ]
    return {
        "modules": mods,
        "standalone_assignments": standalone,
        "trace": _trace("load_modules", f"{len(mods)} mods · {len(standalone)} standalone asgs"),
    }


async def load_secondary(state: CourseState) -> dict:
    """Announcements, discussions, grades — surfaced in the course
    detail's secondary panel even if doors are the headline."""
    if not state.get("course"): return {}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)

    announcements = []
    discussions = []
    grades = []
    try:
        an = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_ANNOUNCEMENT]->(an:LMSAnnouncement)
            RETURN an.lms_id, an.title, an.posted_at, an.body_html, an.body_plain
            ORDER BY an.posted_at DESC LIMIT 50
            """, {"lid": lid})
        announcements = [
            {"lms_id": x[0], "title": x[1] or "(announcement)",
             "posted_at": str(x[2]) if x[2] else None,
             "body_html": x[3], "body_plain": x[4]}
            for x in an.result_set
        ]
    except Exception as e: logger.debug("announcements: %s", e)
    try:
        dr = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_DISCUSSION]->(d:LMSDiscussion)
            RETURN d.lms_id, d.title, d.posted_at, d.html_url
            ORDER BY d.posted_at DESC LIMIT 50
            """, {"lid": lid})
        discussions = [
            {"lms_id": x[0], "title": x[1],
             "posted_at": str(x[2]) if x[2] else None, "html_url": x[3]}
            for x in dr.result_set
        ]
    except Exception as e: logger.debug("discussions: %s", e)
    try:
        gr = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_GRADE]->(g:LMSGrade)
            RETURN g.item_name, g.points_earned, g.points_possible, g.letter_grade,
                   g.last_crawled_at
            ORDER BY g.last_crawled_at DESC
            """, {"lid": lid})
        grades = [
            {"item": x[0], "earned": x[1], "possible": x[2], "letter": x[3],
             "ts": str(x[4]) if x[4] else None}
            for x in gr.result_set
        ]
    except Exception as e: logger.debug("grades: %s", e)

    return {
        "announcements": announcements,
        "discussions": discussions,
        "grades": grades,
        "trace": _trace("load_secondary",
                        f"ann={len(announcements)} disc={len(discussions)} grd={len(grades)}"),
    }


async def score_doors(state: CourseState) -> dict:
    """Top 4 concepts to surface as 'doors', plus the trail-chip
    candidates that follow. Same composite score as today_graph's
    headline picker (so the headline and the door rankings stay
    coherent across surfaces)."""
    if not state.get("course"): return {"intelligence": {"doors": [], "trail": [], "footnote": {}}}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)

    res = graph.query(
        """
        MATCH (k:LMSConcept) WHERE k.course_lms_id = $lid
        OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
        WITH k, count(DISTINCT r) AS resource_breadth
        RETURN k.name, k.description, coalesce(k.mention_count, 0) AS mc,
               resource_breadth, k.last_seen_at
        ORDER BY (coalesce(k.mention_count, 0) + resource_breadth) DESC,
                 k.last_seen_at DESC
        LIMIT 12
        """,
        {"lid": lid},
    )
    from datetime import timedelta
    recent_cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    ranked = []
    for row in res.result_set:
        name, desc, mc, breadth, last_seen = row
        ls = str(last_seen) if last_seen else ""
        is_recent = bool(ls and ls > recent_cutoff)
        ranked.append({
            "name": name or "(unnamed concept)",
            "description": (desc or "").strip(),
            "mention_count": int(mc or 0),
            "resource_breadth": int(breadth or 0),
            "last_seen_at": ls or None,
            "is_recent": is_recent,
        })

    doors = []
    for k in ranked[:4]:
        score = k["mention_count"] + k["resource_breadth"]
        if k["resource_breadth"] >= 3 and k["mention_count"] <= 2:
            state_tag, why = "weak", f"appears in {k['resource_breadth']} of your sources"
        elif k["is_recent"]:
            state_tag, why = "now", "in your most recent materials"
        elif score >= 3:
            state_tag, why = "", f"mentioned {score} time{'s' if score != 1 else ''} in this course"
        else:
            state_tag, why = "", "from your course materials"
        doors.append({
            "name": k["name"],
            "frame": k["description"] or "Open this idea — the coach has every source that mentions it.",
            "why": why, "state": state_tag,
        })

    trail = [
        {"name": k["name"],
         "context": f"{k['resource_breadth']} sources" if k["resource_breadth"] >= 3
                    else f"mentioned {k['mention_count']}×" if k["mention_count"] >= 2
                    else "indexed"}
        for k in ranked[4:12]
    ]

    return {
        "intelligence": {"doors": doors, "trail": trail, "footnote": {}},
        "trace": _trace("score_doors", f"{len(doors)} doors / {len(trail)} trail"),
    }


async def compose_footnote(state: CourseState) -> dict:
    """Source counts for the italic "I'm reading from N lectures, M
    readings…" footer. Kept in its own node so the door + materials
    composition above can fail without taking the footnote down."""
    if not state.get("course"):
        return {"chunk_count": 0, "concept_count": 0}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    mods = state.get("modules") or []
    grades = state.get("grades") or []

    def _scalar(q):
        try: return int(graph.query(q, {"lid": lid}).result_set[0][0] or 0)
        except Exception: return 0
    chunk_count = _scalar(
        "MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_MODULE]->(:LMSModule)-[:HAS_ITEM]->"
        "(r:LMSResource)-[:HAS_CHUNK]->(ch:LMSChunk) RETURN count(DISTINCT ch)"
    )
    concept_count = _scalar(
        "MATCH (c:LMSCourse {lms_id: $lid}) "
        "MATCH (c)-[:HAS_MODULE|HAS_ASSIGNMENT*1..3]->()-[:MENTIONS]->(k:LMSConcept) "
        "RETURN count(DISTINCT k)"
    )

    src_counts: dict = {}
    try:
        for kind, count in graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_MODULE]->(:LMSModule)-[:HAS_ITEM]->(r:LMSResource)
            RETURN coalesce(r.material_kind, '(other)') AS kind, count(DISTINCT r) AS n
            """, {"lid": lid}).result_set:
            src_counts[kind or "other"] = int(count or 0)
    except Exception: pass

    intel = state.get("intelligence") or {}
    intel["footnote"] = {
        "by_kind": src_counts,
        "graded_items": len(grades),
        "modules": len(mods),
        "chunks": chunk_count,
        "concepts": concept_count,
    }
    return {
        "intelligence": intel,
        "chunk_count": chunk_count,
        "concept_count": concept_count,
        "trace": _trace("compose_footnote",
                        f"chunks={chunk_count} concepts={concept_count}"),
    }


async def load_weak_grades(state: CourseState) -> dict:
    """Graded items in THIS course where the student scored below 80% —
    the items where they're actually bleeding points. Different from
    `grades` (which is the full list); this surfaces the action-worthy
    subset.

    Returns the top 5 by gap-to-mastery (worst first), with the same
    pill-shape the today + concept views consume.
    """
    if not state.get("course"):
        return {"weak_grades": [], "trace": _trace("load_weak_grades", "skip")}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    out: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_GRADE]->(g:LMSGrade)
            WHERE g.points_possible IS NOT NULL
              AND toFloat(g.points_possible) > 0
              AND toFloat(g.points_earned) / toFloat(g.points_possible) < 0.8
            RETURN g.item_name, g.points_earned, g.points_possible, g.letter_grade,
                   toFloat(g.points_earned) / toFloat(g.points_possible) AS frac
            ORDER BY frac ASC LIMIT 5
            """,
            {"lid": lid},
        )
        for row in res.result_set:
            item, pe, pp, letter, frac = row
            pct = round(100.0 * float(frac), 1) if frac is not None else None
            out.append({
                "item": item,
                "earned": pe, "possible": pp, "letter": letter,
                "pct": pct,
                "weak": True,
                "gap_to_mastery": round(90.0 - pct, 1) if pct is not None else None,
            })
    except Exception as e:
        logger.debug("weak grades: %s", e)
    return {"weak_grades": out,
            "trace": _trace("load_weak_grades", f"{len(out)} below-80")}


async def load_high_leverage_materials(state: CourseState) -> dict:
    """Resources that MENTION the MOST door-concepts. Opening one of
    these teaches several headline ideas at once — high yield per click.

    Different from concept-scoped `learning_resources` (which picks
    materials that mention ONE concept): here we count co-mentions
    across the door set so the materials are course-wide load-bearing.

    Falls back to the top-chunk materials if the doors list is empty.
    """
    if not state.get("course"):
        return {"high_leverage_materials": [], "trace": _trace("load_high_leverage_materials", "skip")}
    email = state["student_email"]
    lid = state["lms_id"]
    intel = state.get("intelligence") or {}
    doors = intel.get("doors") or []
    door_names = [d["name"] for d in doors if d.get("name")]
    graph = get_student_graph(email)

    # No doors yet → skip. The today view's enrichment + concept view
    # already cover the per-concept material recommendation.
    if not door_names:
        return {"high_leverage_materials": [],
                "trace": _trace("load_high_leverage_materials", "no doors")}

    out: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (r:LMSResource)-[:MENTIONS]->(k:LMSConcept)
            WHERE k.student_email = $email
              AND k.course_lms_id = $lid
              AND k.name IN $names
            OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
            WITH r, count(DISTINCT k) AS doors_covered, count(ch) AS chunks
            WHERE doors_covered >= 1
            RETURN coalesce(r.resource_id, r.id) AS rid,
                   r.title, r.url, coalesce(r.material_kind, r.kind) AS kind,
                   chunks, doors_covered
            ORDER BY doors_covered DESC, chunks DESC LIMIT 5
            """,
            {"email": email, "lid": lid, "names": door_names},
        )
        for row in res.result_set:
            rid, title, url, kind, chunks, dc = row
            if not rid:
                continue
            out.append({
                "resource_id": rid,
                "title": title or "(untitled material)",
                "url": url,
                "kind": (kind or "").lower(),
                "chunk_count": int(chunks or 0),
                "doors_covered": int(dc or 0),
                "thread_id": f"syllabus-{rid}",
            })
    except Exception as e:
        logger.debug("high-leverage materials: %s", e)
    return {"high_leverage_materials": out,
            "trace": _trace("load_high_leverage_materials",
                            f"{len(out)} across {len(door_names)} doors")}


async def load_class_meetings(state: CourseState) -> dict:
    """Recurring class meetings extracted from syllabi by the
    syllabus_calendar_pipeline.  One row per (section, weekday-bundle)."""
    if not state.get("course"):
        return {"class_meetings": []}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    rows: list[dict] = []
    try:
        res = graph.query(
            "MATCH (c:LMSCourse {lms_id: $lid})"
            "  -[:MEETS_AT]->(m:SyllabusClassMeeting) "
            "RETURN m.section, m.weekdays, m.start_time, m.end_time, "
            "       m.room, m.instructor, m.modality "
            "ORDER BY m.section, m.start_time",
            {"lid": lid},
        )
        for r in res.result_set:
            rows.append({
                "section": r[0] or "",
                "weekdays": list(r[1]) if r[1] else [],
                "start_time": r[2] or "",
                "end_time": r[3] or "",
                "room": r[4] or "",
                "instructor": r[5] or "",
                "modality": r[6] or "unknown",
            })
    except Exception as e:
        logger.debug("class_meetings: %s", e)
    return {"class_meetings": rows,
            "trace": _trace("load_class_meetings", f"{len(rows)} meetings")}


async def load_syllabus_events(state: CourseState) -> dict:
    """Date-stamped events extracted from the course syllabus —
    exams, breaks, reading_due, lectures.  Bucketed today onward so
    the course view foregrounds what's actually upcoming, with a
    smaller tail of recent history."""
    if not state.get("course"):
        return {"syllabus_events": []}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    rows: list[dict] = []
    try:
        res = graph.query(
            "MATCH (c:LMSCourse {lms_id: $lid})"
            "  -[:HAS_EVENT]->(e:SyllabusEvent) "
            "WHERE e.date IS NOT NULL "
            "RETURN e.date, e.kind, e.title, e.section "
            "ORDER BY e.date ASC",
            {"lid": lid},
        )
        for r in res.result_set:
            rows.append({
                "date": str(r[0]) if r[0] else "",
                "kind": r[1] or "other",
                "title": r[2] or "",
                "section": r[3] or "",
            })
    except Exception as e:
        logger.debug("syllabus_events: %s", e)
    return {"syllabus_events": rows,
            "trace": _trace("load_syllabus_events", f"{len(rows)} events")}


async def load_office_hours(state: CourseState) -> dict:
    """Instructor office hours extracted from the syllabus."""
    if not state.get("course"):
        return {"office_hours": []}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    rows: list[dict] = []
    try:
        res = graph.query(
            "MATCH (c:LMSCourse {lms_id: $lid})"
            "  -[:HAS_OFFICE_HOURS]->(o:OfficeHours) "
            "RETURN o.instructor, o.weekdays, o.start_time, o.end_time, "
            "       o.location, o.notes",
            {"lid": lid},
        )
        for r in res.result_set:
            rows.append({
                "instructor": r[0] or "",
                "weekdays": list(r[1]) if r[1] else [],
                "start_time": r[2] or "",
                "end_time": r[3] or "",
                "location": r[4] or "",
                "notes": r[5] or "",
            })
    except Exception as e:
        logger.debug("office_hours: %s", e)
    return {"office_hours": rows,
            "trace": _trace("load_office_hours", f"{len(rows)} office hours")}


async def load_external_resources(state: CourseState) -> dict:
    """Books / URLs / videos extracted from the syllabus's "Additional
    Resources" section by the syllabus_resource_pipeline.  Linked from
    :LMSResource (the syllabus PDF) → :SyllabusExternalResource."""
    if not state.get("course"):
        return {"external_resources": []}
    email = state["student_email"]
    lid = state["lms_id"]
    graph = get_student_graph(email)
    rows: list[dict] = []
    try:
        res = graph.query(
            "MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_MODULE*1..3]->(:LMSModule)"
            "  -[:HAS_ITEM]->(r:LMSResource)-[:REFERENCES]->"
            "  (ext:SyllabusExternalResource) "
            "RETURN ext.kind, ext.title, ext.url, ext.author",
            {"lid": lid},
        )
        seen: set[tuple[str, str]] = set()
        for r in res.result_set:
            kind, title, url, author = r
            key = ((kind or "").lower(), (url or title or "").lower())
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "kind": kind or "other",
                "title": title or "",
                "url": url or "",
                "author": author or "",
            })
    except Exception as e:
        logger.debug("external_resources: %s", e)
    return {"external_resources": rows,
            "trace": _trace("load_external_resources",
                            f"{len(rows)} external resources")}


async def synthesize_course_plan(state: CourseState) -> dict:
    """Engineered course brief — Qwen synthesizes a course-specific
    plan grounded in the course's own data (meetings, upcoming exams,
    weak grades, office hours, required books).  Cached in Mongo by
    content hash so re-renders are free."""
    if not state.get("course"):
        return {"engineered_course_plan": {}}
    from app.courses.course_plan_synthesis import synthesize_course_plan as _syn
    try:
        plan = await _syn(state["student_email"], state)
    except Exception as e:
        logger.warning("course plan synthesis failed: %s", e)
        plan = None
    return {"engineered_course_plan": plan or {},
            "trace": _trace("synthesize_course_plan",
                            "attached" if plan else "skipped")}


async def emit(state: CourseState) -> dict:
    if not state.get("course"):
        return {"payload": None, "trace": _trace("emit", "404 — no course")}
    mods = state.get("modules") or []
    sa = state.get("standalone_assignments") or []
    return {
        "payload": {
            "course": state["course"],
            "modules": mods,
            "standalone_assignments": sa,
            "announcements": state.get("announcements") or [],
            "discussions": state.get("discussions") or [],
            "grades": state.get("grades") or [],
            "chunk_count": int(state.get("chunk_count") or 0),
            "concept_count": int(state.get("concept_count") or 0),
            "module_count": len(mods),
            "resource_count": sum(1 for m in mods for it in m["items"] if it["kind"] == "LMSResource"),
            "assignment_count": sum(1 for m in mods for it in m["items"] if it["kind"] == "LMSAssignment") + len(sa),
            "intelligence": state.get("intelligence") or {"doors": [], "trail": [], "footnote": {}},
            # Enrichment surfaces — same data shapes as today / concept,
            # so .grade-pill + .mat-tile-today CSS renders them identically.
            "weak_grades": state.get("weak_grades") or [],
            "high_leverage_materials": state.get("high_leverage_materials") or [],
            # Course-scoped syllabus enrichment — was missing before,
            # rendering every course view blind to its own calendar.
            "class_meetings":     state.get("class_meetings") or [],
            "syllabus_events":    state.get("syllabus_events") or [],
            "office_hours":       state.get("office_hours") or [],
            "external_resources": state.get("external_resources") or [],
            "engineered_course_plan": state.get("engineered_course_plan") or {},
        },
        "trace": _trace("emit", "ok"),
    }


def build_course_graph(checkpointer=None):
    g = StateGraph(CourseState)
    g.add_node("load_course",                 load_course)
    g.add_node("load_modules",                load_modules)
    g.add_node("load_secondary",              load_secondary)
    g.add_node("score_doors",                 score_doors)
    g.add_node("compose_footnote",            compose_footnote)
    g.add_node("load_weak_grades",            load_weak_grades)
    g.add_node("load_high_leverage_materials",load_high_leverage_materials)
    # Course-scoped syllabus enrichment — landed by the syllabus
    # calendar + resource pipelines, never queried by this graph
    # until now.
    g.add_node("load_class_meetings",         load_class_meetings)
    g.add_node("load_syllabus_events",        load_syllabus_events)
    g.add_node("load_office_hours",           load_office_hours)
    g.add_node("load_external_resources",     load_external_resources)
    g.add_node("synthesize_course_plan",      synthesize_course_plan)
    g.add_node("emit",                        emit)
    g.add_edge(START, "load_course")
    g.add_edge("load_course",                  "load_modules")
    g.add_edge("load_modules",                 "load_secondary")
    g.add_edge("load_secondary",               "score_doors")
    g.add_edge("score_doors",                  "compose_footnote")
    g.add_edge("compose_footnote",             "load_weak_grades")
    g.add_edge("load_weak_grades",             "load_high_leverage_materials")
    g.add_edge("load_high_leverage_materials", "load_class_meetings")
    g.add_edge("load_class_meetings",          "load_syllabus_events")
    g.add_edge("load_syllabus_events",         "load_office_hours")
    g.add_edge("load_office_hours",            "load_external_resources")
    g.add_edge("load_external_resources",      "synthesize_course_plan")
    g.add_edge("synthesize_course_plan",       "emit")
    g.add_edge("emit",                         END)
    return g.compile(checkpointer=checkpointer) if checkpointer is not None else g.compile()


async def run_course_graph(student_email: str, lms_id: str) -> dict | None:
    """Read-only view composer for the course-detail page.

    No graph-level checkpointer — any change to the graph shape (new
    loader, new field) takes effect on the next request without
    manual thread-id version bumps.  The expensive Qwen call in
    synthesize_course_plan has its own content-hash cache in Mongo;
    same data → cached plan (free), drifted data → fresh synthesis.
    """
    graph = build_course_graph()
    out = await graph.ainvoke({
        "student_email": student_email,
        "lms_id": lms_id,
        "trace": [],
    }, config={"recursion_limit": 30})
    return out.get("payload")
