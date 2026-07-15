"""TermReports LangGraph — week-first, term-wide report for one student.

Replaces the calendar grid (`week_graph.py`) for the dock thread.
Instead of one Mon-Sun calendar canvas, this graph emits a list of
week-blocks across the active term; each block stacks the student's
courses inside.

Idempotency:
  thread_id = `reports-{email}-{active_term}` (e.g. `reports-foo@bar.com-SP26`).
  Same student + same term = same composed payload (Mongo checkpointed).

Read-only against the student's FalkorDB graph.

Week derivation (cascade — Tier 1 deferred):
  • Tier 2: parse term code (FA25 / SP26 / J26 / SU25) → NYU-style
    canonical (term_start, term_end). Each course's "Week N" label
    is `(item_date - term_start).days // 7 + 1`.
  • Tier 3: ISO week (Monday) of each dated item — used as the
    block key so a student with multiple courses sees one block per
    real calendar week, not two parallel "Week 3" blocks.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.neo4j_driver import get_student_graph
from app.today.today_graph import _current_term_prefixes

logger = logging.getLogger(__name__)


# ─── Term-window canon (Tier 2) ────────────────────────────────────────────
# NYU-style approximations. Generous edges so a course whose earliest
# assignment lands a few days before the official start still maps to
# Week 1 instead of Week 0 / "pre-term".

def _term_window(term_code: str) -> tuple[date, date] | None:
    """SP26 → (date(2026, 1, 19), date(2026, 5, 17)) etc.

    Returns None if the prefix doesn't parse. Approximations matched to
    NYU's published academic calendar shape; OK if a course's true
    start drifts by a day or two — week numbering is human-readable, not
    a legal artifact.
    """
    if not term_code or len(term_code) < 3:
        return None
    sfx = term_code[-2:]
    if not sfx.isdigit():
        return None
    yr = 2000 + int(sfx)
    if term_code.startswith("FA"):
        return (date(yr, 8, 25), date(yr, 12, 22))
    if term_code.startswith("SP"):
        return (date(yr, 1, 19), date(yr, 5, 17))
    if term_code.startswith("J"):
        return (date(yr, 1, 2), date(yr, 1, 23))
    if term_code.startswith("SU"):
        return (date(yr, 5, 18), date(yr, 8, 16))
    return None


def _term_of_code(raw: str | None) -> str | None:
    """SP26_MPAMB-UE_100_1_001 → 'SP26'.  J26_SP26_ATPT → 'J26'."""
    if not raw:
        return None
    up = raw.upper()
    for pfx in ("FA", "SP", "SU", "J"):
        if up.startswith(pfx) and len(up) >= len(pfx) + 2:
            tail = up[len(pfx):len(pfx) + 2]
            if tail.isdigit():
                return f"{pfx}{tail}"
    return None


def _iso_week_start(d: date) -> date:
    """Monday of the ISO week containing d."""
    return d - timedelta(days=d.weekday())


def _parse_iso_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).date()
    except Exception:
        return None


# ─── State ─────────────────────────────────────────────────────────────────


class ReportsState(TypedDict, total=False):
    student_email: str
    today_iso: str
    active_term: str
    term_start_iso: str
    term_end_iso: str
    courses: list[dict]
    deadlines: list[dict]
    class_meetings: list[dict]
    grades: list[dict]
    announcements: list[dict]
    discussions: list[dict]
    materials: list[dict]
    weeks: list[dict]
    payload: dict
    trace: list[dict]


def _trace(node: str, note: str = "") -> list[dict]:
    return [{"node": node, "at": datetime.now(timezone.utc).isoformat(), "note": note}]


# ─── Nodes ─────────────────────────────────────────────────────────────────


def _pick_active_term(today_dt: date) -> tuple[str, date, date]:
    """Pick the term most relevant to `today_dt`.

    Strategy:
      1. Enumerate plausible terms (FA/SP/SU/J for this year and the
         previous year — 8 candidates).
      2. Prefer the term whose window contains today.
      3. Otherwise: term whose end is at most 30 days before today
         (just-ended term — students still need to see what landed).
      4. Otherwise: term whose start is at most 30 days after today
         (just-about-to-start term).
      5. Last resort: the term with the latest end ≤ today.
    Returns (term_code, term_start, term_end) — empty tuple if no
    candidate qualifies (shouldn't happen given the 8-term net).
    """
    yy = today_dt.year % 100
    candidates: list[tuple[str, date, date]] = []
    for offset in (-1, 0):  # last year + this year
        y = yy + offset
        for pfx in ("FA", "SP", "SU", "J"):
            code = f"{pfx}{y:02d}"
            win = _term_window(code)
            if win:
                candidates.append((code, win[0], win[1]))
    # Contains today
    for code, ts, te in candidates:
        if ts <= today_dt <= te:
            return code, ts, te
    # Just-ended
    just_ended = [(c, ts, te) for c, ts, te in candidates
                  if 0 <= (today_dt - te).days <= 30]
    if just_ended:
        just_ended.sort(key=lambda x: x[2], reverse=True)
        return just_ended[0]
    # Just-about-to-start
    upcoming = [(c, ts, te) for c, ts, te in candidates
                if 0 <= (ts - today_dt).days <= 30]
    if upcoming:
        upcoming.sort(key=lambda x: x[1])
        return upcoming[0]
    # Latest past
    past = [(c, ts, te) for c, ts, te in candidates if te <= today_dt]
    if past:
        past.sort(key=lambda x: x[2], reverse=True)
        return past[0]
    # Should not reach here
    return "", today_dt, today_dt


def _student_enrolled_terms(graph, email: str) -> dict[str, int]:
    """Map term-code → count of enrolled courses for this student.

    Ranks terms by enrollment count so a student between terms (no
    course in the date-current term) still gets routed to their most
    recently enrolled term. No 'has content' predicate — even an
    empty course counts as enrollment in its term.
    """
    counts: dict[str, int] = {}
    try:
        rows = graph.query(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
            RETURN c.code
            """,
            {"email": email},
        )
        for (code,) in rows.result_set:
            term = _term_of_code(code)
            if term:
                counts[term] = counts.get(term, 0) + 1
    except Exception as e:
        logger.debug("_student_enrolled_terms: %s", e)
    return counts


async def load_context(state: ReportsState) -> dict:
    """Pick the active term + its window.

    Data-driven, not just date-driven: among terms the student
    actually has real coursework in, prefer the one containing today;
    fall back to the most recently ended; then most recently started.
    A student opening reports on May 28 with no SU courses still sees
    the just-ended SP term (where their finals landed) instead of an
    empty SU shell.
    """
    today_iso = state.get("today_iso") or datetime.now(timezone.utc).date().isoformat()
    today_dt = datetime.fromisoformat(today_iso).date()
    email = state["student_email"]
    graph = get_student_graph(email)
    enrolled = _student_enrolled_terms(graph, email)

    if enrolled:
        ranked = []
        for term, n in enrolled.items():
            win = _term_window(term)
            if not win:
                continue
            ts, te = win
            contains = (ts <= today_dt <= te)
            recently_ended = max(0, (today_dt - te).days)
            ranked.append((term, ts, te, contains, recently_ended, n))
        # Rank: contains-today first, then smaller recently-ended gap, then more courses.
        ranked.sort(key=lambda r: (not r[3], r[4], -r[5]))
        if ranked:
            term, ts, te, *_ = ranked[0]
            return {
                "today_iso": today_iso,
                "active_term": term,
                "term_start_iso": ts.isoformat(),
                "term_end_iso": te.isoformat(),
                "trace": _trace("load_context",
                                f"data-driven pick: {term} {ts} → {te} (enrolled in {len(enrolled)} terms)"),
            }

    # Fallback: pure date-driven (the student has no real enrollments
    # — fresh account, between-terms, or ingestion incomplete).
    term, ts, te = _pick_active_term(today_dt)
    if not term:
        return {"active_term": "", "term_start_iso": today_iso,
                "term_end_iso": today_iso,
                "trace": _trace("load_context", "no term — bail")}
    return {
        "today_iso": today_iso,
        "active_term": term,
        "term_start_iso": ts.isoformat(),
        "term_end_iso": te.isoformat(),
        "trace": _trace("load_context", f"date-driven pick: {term} {ts} → {te}"),
    }


async def load_active_courses(state: ReportsState) -> dict:
    """Every course the student is ENROLLED_IN whose term-code matches
    the active term. Mirror of the dock's courses list — no
    'has-content' filter, so empty courses still appear. Deterministic
    ordering by (title, lms_id) for idempotency."""
    email = state["student_email"]
    term = state.get("active_term") or ""
    if not term:
        return {"courses": [], "trace": _trace("load_active_courses", "no term")}
    graph = get_student_graph(email)
    courses: list[dict] = []
    try:
        rows = graph.query(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
            WHERE c.code STARTS WITH $term
            OPTIONAL MATCH (c)-[:HAS_GRADE]->(g:LMSGrade)
            WITH c, count(g) AS grade_count
            OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WITH c, grade_count, count(a) AS assignment_count
            RETURN c.lms_id, c.code, c.title, grade_count, assignment_count
            ORDER BY c.title, c.lms_id
            """,
            {"email": email, "term": term},
        )
        for r in rows.result_set:
            lms_id, code, title, gc, ac = r
            courses.append({
                "lms_id": lms_id, "code": code, "title": title,
                "grade_count": int(gc or 0),
                "assignment_count": int(ac or 0),
            })
    except Exception as e:
        logger.debug("load_active_courses: %s", e)
    return {"courses": courses,
            "trace": _trace("load_active_courses", f"{len(courses)} enrolled courses in {term}")}


async def load_deadlines(state: ReportsState) -> dict:
    """Every deadline in the term window — LMSAssignment.due_date and
    point-in-time LMSCalendarEvent. Deduped by (course, day, title-lower)
    so a deadline published in both sources only counts once. Identical
    rule to week_graph's load_week_assessments — calendar grid and
    reports view never disagree."""
    email = state["student_email"]
    courses = state.get("courses") or []
    if not courses:
        return {"deadlines": [], "trace": _trace("load_deadlines", "no courses")}
    ids = [c["lms_id"] for c in courses]
    ts = state["term_start_iso"]
    te_excl = (datetime.fromisoformat(state["term_end_iso"]).date()
               + timedelta(days=1)).isoformat()
    graph = get_student_graph(email)

    rows: list[dict] = []
    seen: set[tuple[str, str, str]] = set()

    def _push(course_lms_id, course_code, title, when_iso, kind_hint):
        d = _parse_iso_date(when_iso)
        if not d:
            return
        key = ((course_code or "").lower(), d.isoformat(),
               (title or "").strip().lower())
        if key in seen:
            return
        seen.add(key)
        rows.append({
            "course_lms_id": course_lms_id,
            "course_code": course_code,
            "title": title or "",
            "date": d.isoformat(),
            "kind": kind_hint,
        })

    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE c.lms_id IN $ids
              AND a.due_date >= $start AND a.due_date < $end
            RETURN c.lms_id, c.code, a.title, a.due_date
            """,
            {"ids": ids, "start": ts, "end": te_excl},
        )
        for cid, code, title, due in res.result_set:
            _push(cid, code, title, str(due) if due else None, "assignment")
    except Exception as e:
        logger.debug("reports assignments: %s", e)

    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_CALENDAR_EVENT|HAS_MODULE*0..1]->(e:LMSCalendarEvent)
            WHERE c.lms_id IN $ids
              AND e.start >= $start AND e.start < $end
              AND (e.end IS NULL OR e.start = e.end)
            RETURN c.lms_id, c.code, e.title, e.start
            """,
            {"ids": ids, "start": ts, "end": te_excl},
        )
        for cid, code, title, when in res.result_set:
            _push(cid, code, title, str(when) if when else None, "deadline")
    except Exception as e:
        logger.debug("reports calendar deadlines: %s", e)

    # SyllabusEvent — exams, reading_due, assignment_due, lectures, breaks,
    # performances, holidays extracted from syllabus PDFs by the
    # syllabus_calendar_pipeline. These are the structured calendar entries
    # the LMS feed doesn't carry — the week view was blind to them before.
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_EVENT]->(e:SyllabusEvent)
            WHERE c.lms_id IN $ids AND e.date >= $start AND e.date < $end
            RETURN c.lms_id, c.code, e.title, e.date, e.kind
            """,
            {"ids": ids, "start": ts, "end": te_excl},
        )
        for cid, code, title, when, kind in res.result_set:
            _push(cid, code, title, str(when) if when else None, kind or "syllabus_event")
    except Exception as e:
        logger.debug("reports syllabus events: %s", e)

    # G3 — email-mined :ActionItem + :Deadline (golden_record writes).
    # These have due_date set by Qwen from email body parsing.  No-op
    # for students with no email data yet (PortalEmail = 0).
    try:
        res = graph.query(
            """
            MATCH (a:ActionItem {student_email: $email})
            WHERE a.due_date >= $start AND a.due_date < $end
              AND coalesce(a.status, 'active') = 'active'
            RETURN coalesce(a.course_code, '__personal__') AS cid,
                   coalesce(a.course_code, 'personal') AS code,
                   a.description AS title, a.due_date AS due_date
            """,
            {"email": email, "start": ts, "end": te_excl},
        )
        for cid, code, title, due in res.result_set:
            _push(cid, code, title, str(due) if due else None, "action_item")
    except Exception as e:
        logger.debug("reports action items: %s", e)
    try:
        res = graph.query(
            """
            MATCH (d:Deadline {student_email: $email})
            WHERE d.due_date >= $start AND d.due_date < $end
              AND coalesce(d.status, 'active') = 'active'
            RETURN coalesce(d.course_code, '__personal__') AS cid,
                   coalesce(d.course_code, 'personal') AS code,
                   d.title AS title, d.due_date AS due_date
            """,
            {"email": email, "start": ts, "end": te_excl},
        )
        for cid, code, title, due in res.result_set:
            _push(cid, code, title, str(due) if due else None, "email_deadline")
    except Exception as e:
        logger.debug("reports email deadlines: %s", e)

    # G2 — personal calendar (Google / Microsoft), written by
    # app.graph.builder._process_calendar_event from app.sync.run.  No
    # link to LMSCourse since these are personal events; we bucket
    # them under a synthetic "personal" course slot so they surface in
    # the week view alongside academic deadlines.  No-op for students
    # without a Microsoft/Google token.
    try:
        res = graph.query(
            """
            MATCH (ev:CalendarEvent {student_email: $email})
            WHERE ev.start >= $start AND ev.start < $end
            RETURN ev.title, ev.start, coalesce(ev.location, '') AS location
            ORDER BY ev.start ASC
            """,
            {"email": email, "start": ts, "end": te_excl},
        )
        for title, when, location in res.result_set:
            extra = f" ({location})" if location else ""
            _push("__personal__", "personal",
                  (title or "") + extra,
                  str(when) if when else None, "personal")
    except Exception as e:
        logger.debug("reports personal calendar events: %s", e)

    return {"deadlines": rows,
            "trace": _trace("load_deadlines", f"{len(rows)} unique deadlines")}


async def load_class_meetings(state: ReportsState) -> dict:
    """Recurring class meetings extracted from syllabi by the
    syllabus_calendar_pipeline.  One row per (course, meeting); the
    bucketer attaches them to every week slot for that course since the
    pattern is week-independent."""
    email = state["student_email"]
    courses = state.get("courses") or []
    if not courses:
        return {"class_meetings": [],
                "trace": _trace("load_class_meetings", "no courses")}
    ids = [c["lms_id"] for c in courses]
    graph = get_student_graph(email)
    rows: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:MEETS_AT]->(m:SyllabusClassMeeting)
            WHERE c.lms_id IN $ids
            RETURN c.lms_id, c.code, m.weekdays, m.start_time, m.end_time,
                   m.room, m.instructor, m.section
            """,
            {"ids": ids},
        )
        for cid, code, weekdays, start, end, room, instructor, section in res.result_set:
            rows.append({
                "course_lms_id": cid,
                "course_code": code,
                "weekdays": list(weekdays) if weekdays else [],
                "start_time": start or "",
                "end_time": end or "",
                "room": room or "",
                "instructor": instructor or "",
                "section": section or "",
            })
    except Exception as e:
        logger.debug("reports class_meetings: %s", e)
    return {"class_meetings": rows,
            "trace": _trace("load_class_meetings", f"{len(rows)} meetings")}


async def load_grades(state: ReportsState) -> dict:
    """Graded items, bucketed by the assignment's due_date (the week
    the work was *for*, not the day the crawler picked the score up).

    LMSGrade carries only `last_crawled_at` which is when our crawler
    ran — not when the score posted, and definitely not when the
    student did the work. To get a meaningful per-week bucket we join
    LMSGrade → LMSAssignment by title within the same course and use
    the assignment's due_date as the grade's report date. Falls back
    to last_crawled_at only if no title-matched assignment exists.
    """
    email = state["student_email"]
    courses = state.get("courses") or []
    if not courses:
        return {"grades": [], "trace": _trace("load_grades", "no courses")}
    ids = [c["lms_id"] for c in courses]
    ts = state["term_start_iso"]
    te_excl = (datetime.fromisoformat(state["term_end_iso"]).date()
               + timedelta(days=1)).isoformat()
    graph = get_student_graph(email)

    # Build a per-course (normalized assignment title → due_date) map
    # in Python so we can fuzzy-match. The LMS often duplicates an
    # assignment under two near-identical titles ("Ch. 3, 4, 5" vs.
    # "Ch. 3 4 & 5") with the due_date only on one — exact-string join
    # misses these; normalized join catches them.
    import re as _re
    def _norm(s: str | None) -> str:
        if not s:
            return ""
        s = s.lower()
        s = _re.sub(r"[^a-z0-9]+", " ", s)
        return _re.sub(r"\s+", " ", s).strip()

    due_by_course: dict[tuple[str, str], str] = {}
    try:
        ar = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE c.lms_id IN $ids AND a.due_date IS NOT NULL
            RETURN c.lms_id, a.title, a.due_date
            """,
            {"ids": ids},
        )
        for cid, atitle, due in ar.result_set:
            key = (cid, _norm(atitle))
            if key in due_by_course:
                continue
            due_by_course[key] = str(due) if due else ""
    except Exception as e:
        logger.debug("reports grade-assignment join prep: %s", e)

    rows: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_GRADE]->(g:LMSGrade)
            WHERE c.lms_id IN $ids
            RETURN c.lms_id, c.code, g.item_name,
                   g.points_earned, g.points_possible, g.letter_grade,
                   g.last_crawled_at
            """,
            {"ids": ids},
        )
        for cid, code, item, pe, pp, letter, fallback_when in res.result_set:
            resolved = due_by_course.get((cid, _norm(item)))
            when = resolved or (str(fallback_when) if fallback_when else None)
            d = _parse_iso_date(str(when) if when else None)
            if not d:
                continue
            # Bucket only if the resolved date falls in the term window
            # — keeps an old leftover grade from a prior term out of
            # this term's report.
            term_start = _parse_iso_date(ts)
            term_end_excl = _parse_iso_date(te_excl)
            if term_start and term_end_excl and not (term_start <= d < term_end_excl):
                continue
            try:
                pct = (100.0 * float(pe) / float(pp)) if pp else None
            except Exception:
                pct = None
            rows.append({
                "course_lms_id": cid, "course_code": code,
                "item": item or "",
                "earned": pe, "possible": pp, "letter": letter,
                "pct": round(pct, 1) if pct is not None else None,
                "weak": (pct is not None and pct < 80),
                "gap_to_mastery": round(90.0 - pct, 1) if pct is not None else None,
                "date": d.isoformat(),
            })
    except Exception as e:
        logger.debug("reports grades: %s", e)

    return {"grades": rows, "trace": _trace("load_grades", f"{len(rows)} grades")}


async def load_announcements(state: ReportsState) -> dict:
    """Announcements posted in the term window.

    Many courses (especially small seminars, writing workshops) carry
    most of their week-to-week signal in announcements rather than
    formal LMSAssignment / LMSGrade nodes. Surfacing them per week
    gives the student visibility into what the professor actually
    posted — even when the course has no graded items in the graph.
    """
    email = state["student_email"]
    courses = state.get("courses") or []
    if not courses:
        return {"announcements": [], "trace": _trace("load_announcements", "no courses")}
    ids = [c["lms_id"] for c in courses]
    ts = state["term_start_iso"]
    te_excl = (datetime.fromisoformat(state["term_end_iso"]).date()
               + timedelta(days=1)).isoformat()
    graph = get_student_graph(email)
    rows: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ANNOUNCEMENT]->(an:LMSAnnouncement)
            WHERE c.lms_id IN $ids
              AND an.posted_at >= $start AND an.posted_at < $end
            RETURN c.lms_id, c.code, an.title, an.posted_at
            ORDER BY an.posted_at ASC
            """,
            {"ids": ids, "start": ts, "end": te_excl},
        )
        for cid, code, title, posted in res.result_set:
            d = _parse_iso_date(str(posted) if posted else None)
            if not d:
                continue
            rows.append({
                "course_lms_id": cid, "course_code": code,
                "title": title or "(announcement)",
                "date": d.isoformat(),
            })
    except Exception as e:
        logger.debug("reports announcements: %s", e)
    return {"announcements": rows,
            "trace": _trace("load_announcements", f"{len(rows)} announcements")}


async def bucket_into_weeks(state: ReportsState) -> dict:
    """Generate one week-block per week in the term window, fill each
    with the deadlines + grades that fall inside it.

    Every week of the term gets a slot (even if empty) so the prev/next
    navigator can land on any week the student wants — empty weeks
    aren't hidden, they're shown as 'nothing this week' which is
    honest signal during reading weeks / breaks.

    Each week-block carries:
      • iso_start  — Monday of the block, ISO string
      • iso_end    — Sunday (inclusive), ISO string
      • week_index — 1-based count from term start
      • is_current — true iff `today_iso` falls inside the block
      • courses    — list of course slots with deadlines + grades for
                     THIS week (only courses with content in the week
                     appear here; the dock has the full enrollment list)
    """
    today_iso = state.get("today_iso") or datetime.now(timezone.utc).date().isoformat()
    today_dt = datetime.fromisoformat(today_iso).date()
    ts = _parse_iso_date(state.get("term_start_iso")) or today_dt
    te = _parse_iso_date(state.get("term_end_iso")) or today_dt
    courses_by_id = {c["lms_id"]: c for c in state.get("courses") or []}

    # All weeks from term_start to term_end, week-aligned to Monday.
    weeks_by_start: dict[date, dict] = {}
    first_mon = _iso_week_start(ts)
    last_mon = _iso_week_start(te)
    cur_mon = first_mon
    n = 1
    while cur_mon <= last_mon:
        weeks_by_start[cur_mon] = {
            "iso_start": cur_mon.isoformat(),
            "iso_end": (cur_mon + timedelta(days=6)).isoformat(),
            "week_index": n,
            "is_current": (cur_mon == _iso_week_start(today_dt)),
            "courses": {},
        }
        cur_mon = cur_mon + timedelta(days=7)
        n += 1

    # Pre-index recurring meetings per course so every week slot picks
    # them up. The meetings themselves are week-independent (Mon+Wed
    # 11:00-12:15 for the whole term), so we attach the SAME list to
    # each week's slot for the course.
    meetings_by_course: dict[str, list[dict]] = {}
    for m in state.get("class_meetings") or []:
        meetings_by_course.setdefault(m["course_lms_id"], []).append({
            "weekdays":   m.get("weekdays") or [],
            "start_time": m.get("start_time") or "",
            "end_time":   m.get("end_time") or "",
            "room":       m.get("room") or "",
            "instructor": m.get("instructor") or "",
            "section":    m.get("section") or "",
        })

    def _course_slot(blk: dict, course_lms_id: str) -> dict:
        if course_lms_id not in blk["courses"]:
            c = courses_by_id.get(course_lms_id) or {}
            blk["courses"][course_lms_id] = {
                "lms_id": course_lms_id,
                "code": c.get("code", ""),
                "title": c.get("title", ""),
                "deadlines": [],
                "meetings": list(meetings_by_course.get(course_lms_id, [])),
                "grades": [],
                "announcements": [],
            }
        return blk["courses"][course_lms_id]

    for d in state.get("deadlines") or []:
        when = _parse_iso_date(d.get("date"))
        if not when:
            continue
        mon = _iso_week_start(when)
        if mon not in weeks_by_start:
            continue
        blk = weeks_by_start[mon]
        slot = _course_slot(blk, d["course_lms_id"])
        slot["deadlines"].append({
            "title": d["title"],
            "date": d["date"],
            "kind": d.get("kind", "assignment"),
        })

    for g in state.get("grades") or []:
        when = _parse_iso_date(g.get("date"))
        if not when:
            continue
        mon = _iso_week_start(when)
        if mon not in weeks_by_start:
            continue
        blk = weeks_by_start[mon]
        slot = _course_slot(blk, g["course_lms_id"])
        slot["grades"].append({
            "item": g["item"], "pct": g["pct"], "letter": g["letter"],
            "weak": g["weak"], "gap_to_mastery": g["gap_to_mastery"],
            "earned": g["earned"], "possible": g["possible"],
            "date": g["date"],
        })

    for a in state.get("announcements") or []:
        when = _parse_iso_date(a.get("date"))
        if not when:
            continue
        mon = _iso_week_start(when)
        if mon not in weeks_by_start:
            continue
        blk = weeks_by_start[mon]
        slot = _course_slot(blk, a["course_lms_id"])
        slot["announcements"].append({
            "title": a["title"],
            "date": a["date"],
        })

    # G9 — break-week awareness.  For each week, if any deadline rows
    # in that week are kind='break' or 'holiday', mark the week's
    # weekdays covered and suppress recurring meetings on those days.
    # Phantom-class painted on Spring Break weeks is the bug this fixes.
    weeks = []
    for ws in sorted(weeks_by_start.keys()):
        blk = weeks_by_start[ws]
        broken_weekdays: set[int] = set()
        break_titles: list[str] = []
        for c in blk["courses"].values():
            for d in c.get("deadlines") or []:
                if d.get("kind") in ("break", "holiday"):
                    when = _parse_iso_date(d.get("date"))
                    if when is not None:
                        broken_weekdays.add(when.weekday())
                        break_titles.append(d.get("title", "break"))
        if broken_weekdays:
            _wd_to_code = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
            broken_codes = {_wd_to_code[i] for i in broken_weekdays}
            for c in blk["courses"].values():
                kept = []
                for m in c.get("meetings") or []:
                    wks = {w.lower() for w in (m.get("weekdays") or [])}
                    # Drop the meeting iff EVERY weekday it lands on is
                    # broken; if it partially overlaps, keep it so a
                    # Mon+Wed meeting still shows on Wed if Mon is the
                    # only broken day.
                    if wks and wks.issubset(broken_codes):
                        continue
                    kept.append(m)
                c["meetings"] = kept
            blk["on_break"] = {
                "weekdays": sorted(broken_weekdays),
                "titles": list(dict.fromkeys(break_titles)),
            }

        blk["courses"] = sorted(blk["courses"].values(),
                                 key=lambda x: (x["title"] or "").lower())
        blk["has_content"] = any(
            (c.get("deadlines") or c.get("grades")
             or c.get("announcements") or c.get("meetings"))
            for c in blk["courses"]
        )
        weeks.append(blk)

    return {"weeks": weeks,
            "trace": _trace("bucket_into_weeks", f"{len(weeks)} weeks generated")}


async def compose(state: ReportsState) -> dict:
    weeks = state.get("weeks") or []
    courses = state.get("courses") or []
    return {
        "payload": {
            "student_email": state["student_email"],
            "today_iso": state["today_iso"],
            "active_term": state.get("active_term", ""),
            "term_start_iso": state.get("term_start_iso", ""),
            "term_end_iso": state.get("term_end_iso", ""),
            "course_count": len(courses),
            "week_count": len(weeks),
            "current_week_index": next(
                (w["week_index"] for w in weeks if w.get("is_current")), None
            ),
            "weeks": weeks,
        },
        "trace": _trace("compose", f"{len(weeks)} weeks, {len(courses)} courses"),
    }


# ─── Graph + runner ────────────────────────────────────────────────────────


async def synthesize_plans(state: ReportsState) -> dict:
    """G10 — engineered weekly plan synthesis.  Calls Qwen3-30B to write
    an actionable plan for the current week and the next 2 upcoming
    weeks with content.  Past weeks stay as data tables (no plan).
    Cached by content hash so re-renders are free."""
    from app.today.week_plan_synthesis import synthesize_week_plan
    weeks = state.get("weeks") or []
    if not weeks:
        return {"weeks": weeks,
                "trace": _trace("synthesize_plans", "no weeks")}

    weak_grades = [g for g in (state.get("grades") or []) if g.get("weak")]
    weak_grades = sorted(weak_grades, key=lambda g: g.get("date", ""),
                         reverse=True)[:8]

    cur_idx = next((i for i, w in enumerate(weeks)
                    if w.get("is_current")), -1)
    if cur_idx < 0:
        # Between terms — synthesise the LATEST week with content so the
        # student gets *something* helpful instead of a blank.
        cur_idx = max((i for i, w in enumerate(weeks)
                       if w.get("has_content")), default=0)

    target_indices = [cur_idx]
    # Look ahead up to 2 weeks with content for upcoming-deadline planning.
    look_ahead_count = 0
    for j in range(cur_idx + 1, len(weeks)):
        if weeks[j].get("has_content"):
            target_indices.append(j)
            look_ahead_count += 1
            if look_ahead_count >= 2:
                break

    plans_attached = 0
    for i in target_indices:
        try:
            plan = await synthesize_week_plan(
                state["student_email"], weeks[i], weak_grades,
            )
            if plan:
                weeks[i]["engineered_plan"] = plan
                plans_attached += 1
        except Exception as e:
            logger.warning("synthesize_week_plan failed for week %d: %s",
                           i, e)

    return {"weeks": weeks,
            "trace": _trace("synthesize_plans",
                            f"attached {plans_attached} plans "
                            f"to weeks {target_indices}")}


def build_reports_graph(checkpointer=None):
    g = StateGraph(ReportsState)
    g.add_node("load_context",         load_context)
    g.add_node("load_active_courses",  load_active_courses)
    g.add_node("load_deadlines",       load_deadlines)
    g.add_node("load_class_meetings",  load_class_meetings)
    g.add_node("load_grades",          load_grades)
    g.add_node("load_announcements",   load_announcements)
    g.add_node("bucket_into_weeks",    bucket_into_weeks)
    g.add_node("synthesize_plans",     synthesize_plans)
    g.add_node("compose",              compose)
    g.add_edge(START, "load_context")
    g.add_edge("load_context",        "load_active_courses")
    g.add_edge("load_active_courses", "load_deadlines")
    g.add_edge("load_deadlines",      "load_class_meetings")
    g.add_edge("load_class_meetings", "load_grades")
    g.add_edge("load_grades",         "load_announcements")
    g.add_edge("load_announcements",  "bucket_into_weeks")
    g.add_edge("bucket_into_weeks",   "synthesize_plans")
    g.add_edge("synthesize_plans",    "compose")
    g.add_edge("compose",             END)
    return g.compile(checkpointer=checkpointer) if checkpointer is not None else g.compile()


def _pick_term_for_student(student_email: str, today_dt: date) -> str:
    """Same data-driven rule load_context uses, called from the runner
    so the Mongo thread_id agrees with the term load_context ends up
    using. Read-only so it's safe to fire twice per request."""
    try:
        graph = get_student_graph(student_email)
        enrolled = _student_enrolled_terms(graph, student_email)
    except Exception:
        enrolled = {}
    if enrolled:
        ranked = []
        for term, n in enrolled.items():
            win = _term_window(term)
            if not win:
                continue
            ts, te = win
            contains = (ts <= today_dt <= te)
            recently_ended = max(0, (today_dt - te).days)
            ranked.append((term, contains, recently_ended, n))
        ranked.sort(key=lambda r: (not r[1], r[2], -r[3]))
        if ranked:
            return ranked[0][0]
    active_term, _, _ = _pick_active_term(today_dt)
    return active_term


async def run_reports_graph(student_email: str, today_iso: str | None = None) -> dict:
    """Read-only view composer — no graph-level checkpointer.

    The previous design cached the entire compose payload under
    thread_id `reports-{email}-{term}`, which never rotated within a
    term.  Any pipeline that updated the graph (new SyllabusEvent,
    new ActionItem, new grade) would never reach the view until the
    term rolled over.  And any change to the graph SHAPE (new loader,
    new field) needed a manual thread-id version bump.

    Now: re-run every request.  Falkor reads cost ~50 ms total.  The
    expensive parts (Qwen synthesis in synthesize_plans) have their
    own content-hash cache in `week_plan_cache`, so plans are cached
    per-week-per-data-state and only re-synthesize when data drifts.
    """
    iso = today_iso or datetime.now(timezone.utc).date().isoformat()
    today_dt = datetime.fromisoformat(iso).date()
    active_term = _pick_term_for_student(student_email, today_dt)
    graph = build_reports_graph()
    out = await graph.ainvoke({
        "student_email": student_email,
        "today_iso": iso,
        "trace": [],
    }, config={"recursion_limit": 30})
    return out.get("payload") or {
        "student_email": student_email, "today_iso": iso,
        "active_term": active_term, "weeks": [],
        "course_count": 0, "week_count": 0,
    }
