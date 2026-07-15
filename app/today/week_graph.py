"""WeekBrief LangGraph — composes one student's view of the current week.

Mirrors the TodayBrief pattern (load_context → score → compose) but at
week granularity. Keyed by (student_email, iso_week) so re-running
inside the same week produces the same brief.

Replaces the hardcoded mockup calendar grid that the week thread was
rendering. The grid data now reads from real :LMSCalendarEvent +
:LMSAssignment nodes, scoped to the Mon–Sun window of the current
ISO week.

Scope:
  • A "week" is Monday 00:00 UTC → Sunday 23:59 UTC of the student's
    today. ISO-8601 weeks; matches what /api/threads renders.
  • The graph emits both a grid representation (one row per event with
    day-of-week + hour) and a top-level summary (which course's next
    assessment lands this week, etc.).
  • Per-student-graph scoped — every query reads only this student's
    FalkorDB graph. No fan-out at 10k scale.

Idempotency:
  • thread_id = `week-{email}-{YYYY-Wxx}` so two opens within the same
    ISO week hit the same Mongo checkpoint.
  • Composition is deterministic — no Qwen on the brief path.
  • Read-only against the graph.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.neo4j_driver import get_student_graph
from app.today.today_graph import _current_term_prefixes

logger = logging.getLogger(__name__)


class WeekState(TypedDict, total=False):
    student_email: str
    today_iso: str
    week_start_iso: str
    week_end_iso: str
    active_term_prefixes: list[str]
    events: list[dict]
    assessments: list[dict]
    # Enrichment — picked from the week's due assessments + active-term
    # concept signal, then the same shared helpers as today/concept/course.
    week_headline: Optional[dict]
    grade_signals: list[dict]
    learning_resources: list[dict]
    related_concepts: list[dict]
    summary: str
    brief: dict
    trace: list[dict]


def _trace(node: str, note: str = "") -> list[dict]:
    return [{"node": node, "at": datetime.now(timezone.utc).isoformat(), "note": note}]


def _iso_week_bounds(today: date) -> tuple[str, str]:
    """Monday → Sunday of `today`'s ISO week, as ISO date strings."""
    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)
    return monday.isoformat(), sunday.isoformat()


def _iso_week_id(today: date) -> str:
    """`2026-W22` style identifier — stable Mongo thread key."""
    yr, wk, _ = today.isocalendar()
    return f"{yr}-W{wk:02d}"


# ─── Nodes ─────────────────────────────────────────────────────────────────


async def load_context(state: WeekState) -> dict:
    today_iso = state.get("today_iso") or datetime.now(timezone.utc).date().isoformat()
    today_dt = datetime.fromisoformat(today_iso).date()
    start, end = _iso_week_bounds(today_dt)
    return {
        "today_iso": today_iso,
        "week_start_iso": start,
        "week_end_iso": end,
        "active_term_prefixes": _current_term_prefixes(today_dt),
        "trace": _trace("load_context", f"week {start} → {end}"),
    }


async def load_week_events(state: WeekState) -> dict:
    """Real class meetings in the Mon-Sun window.

    Filters to LMSCalendarEvent rows where start < end — i.e. events
    with actual duration. Point-in-time rows (start == end) are
    deadline-shaped and handled by load_week_assessments instead, so
    the calendar grid and the assignment-deadline list always agree.
    """
    email = state["student_email"]
    start = state["week_start_iso"]
    end_excl = (
        datetime.fromisoformat(state["week_end_iso"]).date() + timedelta(days=1)
    ).isoformat()
    graph = get_student_graph(email)

    rows: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_CALENDAR_EVENT|HAS_MODULE*0..1]->(e:LMSCalendarEvent)
            WHERE e.start >= $start AND e.start < $end
              AND e.end IS NOT NULL AND e.start < e.end
            RETURN e.start, e.end, e.title, e.location, c.code, c.title
            ORDER BY e.start ASC
            """,
            {"start": start, "end": end_excl},
        )
        for row in res.result_set:
            s, en, title, loc, code, ctitle = row
            s_str = str(s) or ""
            try:
                t = datetime.fromisoformat(s_str.replace("Z", "+00:00"))
                day_of_week = t.weekday()         # 0=Mon
                hour = t.hour + t.minute / 60.0
            except Exception:
                day_of_week, hour = 0, 9.0
            try:
                te = datetime.fromisoformat(str(en).replace("Z", "+00:00"))
                dur_h = max(0.25, (te - t).total_seconds() / 3600.0)
            except Exception:
                dur_h = 1.25
            rows.append({
                "day": day_of_week,
                "start_h": round(hour, 2),
                "end_h": round(hour + dur_h, 2),
                "label": (code or ctitle or "").strip(),
                "sub": (loc or title or "").strip(),
                "kind": "cls",
            })
    except Exception as e:
        logger.debug("week events lookup failed: %s", e)

    # SyllabusClassMeeting — recurring meetings extracted from syllabi by
    # the syllabus_calendar_pipeline. The LMS calendar feed only carries
    # meetings the institution has published as discrete events; many
    # syllabi describe the meeting pattern in prose only ("Mon and Wed
    # 11:00AM-12:15PM"), and those rows never reach the LMS calendar.
    # We project the weekly pattern onto every weekday column for this
    # week so the grid paints them alongside the LMS-fed events.
    _WD_IDX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3,
               "fri": 4, "sat": 5, "sun": 6}

    def _hh(t: str | None) -> float | None:
        if not t or ":" not in t:
            return None
        try:
            h, m = t.split(":", 1)
            return int(h) + int(m) / 60.0
        except Exception:
            return None

    try:
        res = graph.query(
            "MATCH (c:LMSCourse {student_email: $email})"
            "  -[:MEETS_AT]->(m:SyllabusClassMeeting) "
            "RETURN c.code, c.title, m.weekdays, m.start_time, m.end_time, "
            "       m.room, m.instructor",
            {"email": email},
        )
        seen_slots: set[tuple[int, float, str]] = set()
        # Dedup against the LMS rows already in `rows` so a course whose
        # meeting comes from both sources doesn't double-paint.
        for r in rows:
            seen_slots.add((r["day"], r["start_h"],
                            (r["label"] or "").lower()))
        for code, ctitle, weekdays, start, end, room, instr in res.result_set:
            sh = _hh(start)
            eh = _hh(end)
            if sh is None or eh is None or eh <= sh:
                continue
            for d in weekdays or []:
                idx = _WD_IDX.get((d or "").lower()[:3])
                if idx is None:
                    continue
                lbl = (code or ctitle or "").strip()
                if (idx, round(sh, 2), lbl.lower()) in seen_slots:
                    continue
                seen_slots.add((idx, round(sh, 2), lbl.lower()))
                rows.append({
                    "day": idx,
                    "start_h": round(sh, 2),
                    "end_h": round(eh, 2),
                    "label": lbl,
                    "sub": (room or "").strip(),
                    "kind": "cls",
                })
    except Exception as e:
        logger.debug("week syllabus meetings lookup failed: %s", e)

    return {"events": rows, "trace": _trace("load_week_events", f"{len(rows)} class meetings")}


async def load_week_assessments(state: WeekState) -> dict:
    """Every deadline that lands in the week, from BOTH sources:

      • LMSAssignment.due_date — the canonical assignment record
      • LMSCalendarEvent where start == end — deadline-shaped calendar
        rows the LMS publishes alongside the assignment

    Some LMS ingests duplicate every assignment as a point-in-time
    calendar event with the same title + due timestamp. To keep the
    calendar grid and the assignment-deadline list consistent, we
    union both sources and dedupe by (course-code, day, title-lower).
    All rows are returned as submit-kind blocks so the grid colours
    them as deadlines and the deadlines strip lists the same ones.
    """
    email = state["student_email"]
    start = state["week_start_iso"]
    end_excl = (
        datetime.fromisoformat(state["week_end_iso"]).date() + timedelta(days=1)
    ).isoformat()
    graph = get_student_graph(email)

    rows: list[dict] = []
    seen: set[tuple[str, int, str]] = set()

    def _push(title: str | None, code: str | None, due_str: str | None):
        if not due_str:
            return
        try:
            t = datetime.fromisoformat(due_str.replace("Z", "+00:00"))
            day = t.weekday()
            hour = t.hour + t.minute / 60.0
        except Exception:
            return
        key = ((code or "").lower(), day, (title or "").strip().lower())
        if key in seen:
            return
        seen.add(key)
        rows.append({
            "day": day,
            "start_h": round(max(0.0, hour - 0.5), 2),
            "end_h": round(hour, 2),
            "label": f"due · {(code or '').lower()}",
            "sub": (title or "").strip(),
            "kind": "submit",
        })

    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.due_date >= $start AND a.due_date < $end
            RETURN a.title, c.code, a.due_date
            ORDER BY a.due_date ASC
            """,
            {"start": start, "end": end_excl},
        )
        for atitle, code, due in res.result_set:
            _push(atitle, code, str(due) if due else None)
    except Exception as e:
        logger.debug("week assignment lookup failed: %s", e)

    # Pull deadline-shaped calendar events (start == end) from the same
    # window so any deadline the LMS only published as a calendar entry
    # still appears on the grid + deadlines strip.
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_CALENDAR_EVENT|HAS_MODULE*0..1]->(e:LMSCalendarEvent)
            WHERE e.start >= $start AND e.start < $end
              AND (e.end IS NULL OR e.start = e.end)
            RETURN e.title, c.code, e.start
            ORDER BY e.start ASC
            """,
            {"start": start, "end": end_excl},
        )
        for etitle, code, when in res.result_set:
            _push(etitle, code, str(when) if when else None)
    except Exception as e:
        logger.debug("week calendar-deadline lookup failed: %s", e)

    # SyllabusEvent — structured dated entries from syllabi (exams,
    # reading_due, performance, etc.). Only events with a wall-clock
    # date inside this week's window are surfaced; without a time of day
    # we project to noon so the grid renders them as deadline-style
    # bars and the deadlines strip lists them by date.
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_EVENT]->(e:SyllabusEvent)
            WHERE e.date >= $start AND e.date < $end
            RETURN e.title, c.code, e.date, e.kind
            ORDER BY e.date ASC
            """,
            {"start": start, "end": end_excl},
        )
        for etitle, code, when, kind in res.result_set:
            if not when:
                continue
            # Treat as end-of-day-shaped; _push expects ISO timestamp,
            # so synthesise a noon stamp from the bare date.
            iso_stamp = f"{when}T12:00:00"
            label = f"{(kind or 'event')} · {(code or '').lower()}"
            _push(f"{etitle}", code, iso_stamp)
            # Re-label the last row with the SyllabusEvent kind so the
            # UI can colour-code (exam vs lecture vs break vs …).
            if rows:
                rows[-1]["label"] = label
    except Exception as e:
        logger.debug("week syllabus-event lookup failed: %s", e)

    return {"assessments": rows,
            "trace": _trace("load_week_assessments", f"{len(rows)} unique deadlines")}


async def pick_week_headline(state: WeekState) -> dict:
    """Pick the concept to anchor the week around.

    Strategy:
      1. If there's at least one assessment due this week, narrow to
         the courses of those assessments — that's the work the
         student CAN'T defer — and pick the highest-yield concept in
         that course set.
      2. Otherwise, fall back to active-term concepts course-wide.

    Inline scoring (mirrors today's _score_concept rule):
        score = mention_count + resource_breadth
                + 3 if there's a weak grade matching the seed
                + 2 if any grade matches the seed
    Self-contained so the week graph doesn't depend on today_graph's
    internals — both files implement the same rule, in case today's
    refactors again.
    """
    email = state["student_email"]
    graph = get_student_graph(email)
    assessments = state.get("assessments") or []
    prefixes = state.get("active_term_prefixes") or []

    course_ids: list[str] = []
    if assessments:
        try:
            start = state["week_start_iso"]
            end_excl = (datetime.fromisoformat(state["week_end_iso"]).date()
                        + timedelta(days=1)).isoformat()
            r = graph.query(
                """
                MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
                WHERE a.due_date >= $start AND a.due_date < $end
                RETURN DISTINCT c.lms_id
                """,
                {"start": start, "end": end_excl},
            )
            course_ids = [row[0] for row in r.result_set if row[0]]
        except Exception as e:
            logger.debug("week course scope: %s", e)

    # Pull candidate concepts. If we have course_ids from this week's
    # assessments, narrow to those — otherwise fall back to all concepts
    # in active-term courses.
    try:
        if course_ids:
            rows = graph.query(
                """
                MATCH (k:LMSConcept) WHERE k.course_lms_id IN $cids
                OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
                WITH k, count(DISTINCT r) AS breadth
                OPTIONAL MATCH (c:LMSCourse) WHERE c.lms_id = k.course_lms_id
                RETURN k.name, k.name_key, k.description, k.course_lms_id,
                       coalesce(k.mention_count, 0) AS mc, breadth, c.code
                """,
                {"cids": course_ids},
            )
        else:
            rows = graph.query(
                """
                MATCH (k:LMSConcept)
                OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
                WITH k, count(DISTINCT r) AS breadth
                OPTIONAL MATCH (c:LMSCourse) WHERE c.lms_id = k.course_lms_id
                RETURN k.name, k.name_key, k.description, k.course_lms_id,
                       coalesce(k.mention_count, 0) AS mc, breadth, c.code
                """,
                {},
            )
    except Exception as e:
        logger.debug("week candidates: %s", e)
        return {"week_headline": None,
                "trace": _trace("pick_week_headline", "query failed")}

    scored: list[dict] = []
    for row in rows.result_set:
        name, key, desc, course_lms_id, mc, breadth, c_code = row
        if not name or not key:
            continue
        # Active-term gate applies only in the fall-back (no assessments)
        # path — when an assessment is due THIS week, the term filter
        # is implied by the assessment.
        if not course_ids:
            c_up = (c_code or "").upper()
            if prefixes and not any(c_up.startswith(p) for p in prefixes):
                continue
        # Weak signal
        is_weak = False
        has_grade = False
        try:
            seed = (name or "").split()[0]
            if seed and course_lms_id:
                g = graph.query(
                    """
                    MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
                    WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
                    RETURN count(g),
                           sum(CASE WHEN g.points_possible IS NOT NULL
                                    AND toFloat(g.points_earned) / toFloat(g.points_possible) < 0.8
                                    THEN 1 ELSE 0 END)
                    """,
                    {"cid": course_lms_id, "seed": seed},
                )
                if g.result_set:
                    total, weak_n = g.result_set[0]
                    has_grade = (int(total or 0) > 0)
                    is_weak = (int(weak_n or 0) > 0)
        except Exception:
            pass
        score = int(mc or 0) + int(breadth or 0)
        if is_weak:
            score += 3
        elif has_grade:
            score += 2
        scored.append({
            "name": name, "key": key,
            "tagline": (desc or "").strip(),
            "course_lms_id": course_lms_id,
            "score": score, "weak": is_weak,
            "has_assessment": has_grade or bool(course_ids),
        })
    scored.sort(key=lambda c: c["score"], reverse=True)
    head = scored[0] if scored else None
    return {"week_headline": head,
            "trace": _trace("pick_week_headline",
                            f"{(head or {}).get('name')} (pool={len(scored)})")}


async def enrich_headline(state: WeekState) -> dict:
    """Run the shared enrichment helpers against the week's headline.
    Identical shape to today's enrichment — same CSS components render
    grade pills + material tiles + cluster chips on the week view."""
    from app.concepts.enrichment import (
        grade_signals_for_concept,
        learning_resources_for_concept,
        related_concepts_of,
    )
    hc = state.get("week_headline") or {}
    if not hc.get("key"):
        return {"grade_signals": [], "learning_resources": [],
                "related_concepts": [],
                "trace": _trace("enrich_headline", "skip — no headline")}
    student_email = state["student_email"]
    grades = await grade_signals_for_concept(
        student_email=student_email,
        concept_name=hc.get("name") or "",
        course_lms_id=hc.get("course_lms_id"),
    )
    mats = await learning_resources_for_concept(
        student_email=student_email, concept_key=hc["key"],
    )
    rel = await related_concepts_of(
        student_email=student_email, concept_key=hc["key"],
    )
    return {
        "grade_signals": grades,
        "learning_resources": mats,
        "related_concepts": rel,
        "trace": _trace("enrich_headline",
                        f"grades={len(grades)} mats={len(mats)} rel={len(rel)}"),
    }


async def compose_week(state: WeekState) -> dict:
    """Build the week brief + the merged event grid."""
    events = (state.get("events") or []) + (state.get("assessments") or [])
    events.sort(key=lambda r: (r["day"], r["start_h"]))

    start = state["week_start_iso"]
    end = state["week_end_iso"]
    n_events = len(events)
    n_assess = len(state.get("assessments") or [])

    if n_events == 0:
        summary = (
            f"Nothing on the calendar for the week of {start}. Either "
            f"the LMS hasn't published this week's events yet, or you're "
            f"between terms. Use the open time to drill weak concepts — "
            f"the today view shows which one is highest yield."
        )
    elif n_assess > 0:
        # Pick the closest assessment for the headline framing.
        first = sorted(state["assessments"], key=lambda r: (r["day"], r["start_h"]))[0]
        DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        summary = (
            f"This week is shaped by <em>{first['sub']}</em> ({DAYS[first['day']]}). "
            f"There are <b>{n_assess}</b> assessment(s) and "
            f"<b>{n_events - n_assess}</b> class meeting(s) in the window."
        )
    else:
        summary = (
            f"<b>{n_events}</b> class meeting(s) this week, no due dates. "
            f"Light work — use it to get ahead on the headline concept."
        )

    return {
        "brief": {
            "today_iso": state["today_iso"],
            "week_start_iso": start,
            "week_end_iso": end,
            "iso_week": _iso_week_id(datetime.fromisoformat(state["today_iso"]).date()),
            "active_term_prefixes": state.get("active_term_prefixes") or [],
            "summary": summary,
            "events": events,
            "counts": {
                "total": n_events,
                "classes": n_events - n_assess,
                "assessments": n_assess,
            },
            # Enrichment — same shape today/concept/course consume
            "headline_concept":    state.get("week_headline"),
            "grade_signals":       state.get("grade_signals") or [],
            "learning_resources":  state.get("learning_resources") or [],
            "related_concepts":    state.get("related_concepts") or [],
        },
        "trace": _trace("compose_week", f"summary chars={len(summary)}"),
    }


# ─── Graph + runner ────────────────────────────────────────────────────────


def build_week_graph(checkpointer=None):
    g = StateGraph(WeekState)
    g.add_node("load_context",          load_context)
    g.add_node("load_week_events",      load_week_events)
    g.add_node("load_week_assessments", load_week_assessments)
    g.add_node("pick_week_headline",    pick_week_headline)
    g.add_node("enrich_headline",       enrich_headline)
    g.add_node("compose_week",          compose_week)
    g.add_edge(START, "load_context")
    g.add_edge("load_context",          "load_week_events")
    g.add_edge("load_week_events",      "load_week_assessments")
    # Headline pick needs assessments first so the course-scope filter
    # has something to anchor on.
    g.add_edge("load_week_assessments", "pick_week_headline")
    g.add_edge("pick_week_headline",    "enrich_headline")
    g.add_edge("enrich_headline",       "compose_week")
    g.add_edge("compose_week",          END)
    return g.compile(checkpointer=checkpointer) if checkpointer is not None else g.compile()


async def run_week_graph(student_email: str, today_iso: str | None = None) -> dict:
    from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
    iso = today_iso or datetime.now(timezone.utc).date().isoformat()
    week_id = _iso_week_id(datetime.fromisoformat(iso).date())
    async with AsyncMongoDBSaver.from_conn_string(settings.mongo_uri, db_name="dio") as cp:
        graph = build_week_graph(cp)
        config = {
            "configurable": {"thread_id": f"week-{student_email}-{week_id}"},
            "recursion_limit": 30,
        }
        out = await graph.ainvoke({
            "student_email": student_email,
            "today_iso": iso,
            "trace": [],
        }, config=config)
    return out.get("brief") or {
        "today_iso": iso, "summary": "Week brief unavailable.",
        "events": [], "counts": {"total": 0, "classes": 0, "assessments": 0},
    }
