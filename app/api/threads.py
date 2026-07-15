"""/api/threads — single endpoint that returns the dock data for v5.

The v5 "// threads" rail has four sections (orient, courses, concepts,
syllabi). The dashboard would otherwise fire three fetches on every
page load; this batches them so the rail renders synchronously.

Each section's per-item shape matches what the rail's renderer expects
verbatim — no client-side reshaping needed.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone

from fastapi import APIRouter, HTTPException, Request

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)
router = APIRouter()


def _student_email(request: Request) -> str:
    email = get_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


def _current_term_prefixes() -> set[str]:
    """Same date → term-code mapping the courses-workbench endpoint uses
    so the dock shows the same courses the student saw in v4."""
    today = datetime.now(timezone.utc).date()
    yy = today.year % 100
    m = today.month
    if 1 <= m <= 5:
        return {f"SP{yy:02d}", f"J{yy:02d}"}
    if 6 <= m <= 7:
        return {f"SU{yy:02d}", f"SP{yy:02d}"}
    return {f"FA{yy:02d}"}


def _parse_code(raw: str | None) -> str | None:
    """FA25_MPATC-UE_1300_1_006  →  MPATC-UE 1300  (matches the dashboard
    JS heuristic so dock + main view show the same code)."""
    if not raw:
        return None
    import re as _re
    m = _re.search(r"([A-Z]{2,6}-[A-Z]{2})_(\d+)", raw)
    return f"{m.group(1)} {m.group(2)}" if m else raw


def _section_from_code(raw: str | None) -> str | None:
    """SP26_MPAMB-UE_100_1_006_crse → '006'. Used to disambiguate two
    enrollments in the same course on the dock — students often take
    two sections of the same lab/seminar."""
    if not raw:
        return None
    import re as _re
    m = _re.search(r"_\d+_(\d{3,})(?:_|$)", raw)
    return m.group(1) if m else None


@router.get("/threads")
async def list_threads(request: Request):
    """Dock data in one round-trip."""
    email = _student_email(request)
    graph = get_student_graph(email)

    today = datetime.now(timezone.utc).date()
    # ── orient ──────────────────────────────────────────────────────────
    # today + this week are the durable anchors. Beneath them we surface
    # whatever the syllabus calendar pipeline (app/sync/
    # syllabus_calendar_pipeline) has indexed for this student — next
    # class meeting and next exam if either exists. Each is a real link
    # to the underlying SyllabusEvent / SyllabusClassMeeting node.
    orient: list[dict] = [
        {"id": "today", "name": "today",
         "sub": today.strftime("%A %m.%d · brief ready").lower(),
         "icon": "●"},
        {"id": "reports", "name": "this week",
         "sub": _reports_sub(today),
         "icon": "▦"},
    ]
    try:
        ne = _next_syllabus_event(graph, today, kinds=("exam",))
        if ne:
            orient.append({**ne, "id": "next-exam", "icon": "✎"})
    except Exception as e:
        logger.debug("next exam lookup failed: %s", e)
    try:
        nd = _next_syllabus_event(graph, today,
                                  kinds=("reading_due", "assignment_due"))
        if nd:
            orient.append({**nd, "id": "next-due", "icon": "→"})
    except Exception as e:
        logger.debug("next due lookup failed: %s", e)

    # ── courses (all active-term enrollments for this student) ───────────
    # Idempotent + complete: every course the student is ENROLLED_IN
    # whose term-code matches the current term prefix(es) — deterministic
    # ordering on (title, lms_id), section number surfaced for duplicate
    # titles. We intentionally do NOT filter by "has graded content" —
    # the dock is a listing of enrolled courses, not a productivity
    # filter. Empty courses (no posted assignments yet) still belong
    # because the student IS enrolled.
    prefixes = _current_term_prefixes()
    courses: list[dict] = []
    try:
        rows = graph.query(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
            OPTIONAL MATCH (c)-[:HAS_GRADE]->(g:LMSGrade)
            WITH c,
                 sum(coalesce(toFloat(g.points_earned), 0.0)) AS earned,
                 sum(coalesce(toFloat(g.points_possible), 0.0)) AS possible,
                 count(g) AS grade_count
            OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WITH c, earned, possible, grade_count, count(a) AS assignment_count
            RETURN c.lms_id, c.title, c.code, c.instructor,
                   earned, possible, grade_count, assignment_count
            ORDER BY c.title, c.lms_id
            """,
            {"email": email},
        )
        # Two-pass: first collect candidates by title so we can detect
        # duplicate-title sections; second pass adds a section suffix
        # only where there's a name collision.
        candidates: list[dict] = []
        title_counts: dict[str, int] = {}
        for r in rows.result_set:
            (lms_id, title, code, instructor,
             earned, possible, gc, assignment_count) = r
            up = (code or "").upper()
            if not any(up.startswith(p) for p in prefixes):
                continue
            candidates.append({
                "lms_id": lms_id, "title": title, "code": code,
                "instructor": instructor,
                "earned": earned, "possible": possible,
                "grade_count": int(gc or 0),
                "assignment_count": int(assignment_count or 0),
            })
            key = (title or "").strip().lower()
            title_counts[key] = title_counts.get(key, 0) + 1

        for c in candidates:
            lms_id = c["lms_id"]
            title = c["title"]
            code = c["code"]
            human_code = _parse_code(code) or ""
            pct = (100.0 * float(c["earned"]) / float(c["possible"])) if c["possible"] else None
            # Section suffix: only when this title has duplicates.
            section = None
            key = (title or "").strip().lower()
            if title_counts.get(key, 0) > 1:
                section = _section_from_code(code)
            sub_parts = []
            if human_code:
                sub_parts.append(human_code.lower())
            if section:
                sub_parts.append(f"sec {section}")
            if c["instructor"]:
                sub_parts.append(c["instructor"].split()[-1].lower())
            if pct is not None:
                sub_parts.append(f"{pct:.0f}%")
            courses.append({
                "id": f"course-{lms_id}",
                "name": (title or human_code or "(untitled course)").lower(),
                "sub": " · ".join(sub_parts),
                "icon": "▣",
                "lms_id": lms_id,
                "code": human_code,
                "section": section,
                "title": title,
                "grade_count": c["grade_count"],
                "grade_pct": round(pct, 1) if pct is not None else None,
            })
    except Exception as e:
        logger.debug("threads courses skipped: %s", e)

    # ── concepts (scoped to active-term courses) ─────────────────────────
    # Idempotent: top-N by (mention_count + breadth), but ONLY from
    # courses in the student's active term — otherwise last term's
    # heavily-ingested concepts drown out this term's. The dock has
    # to reflect "what to study right now", not "lifetime greatest hits".
    active_course_ids = [c["lms_id"] for c in courses]
    concepts: list[dict] = []
    try:
        # We inline a smaller scan instead of an HTTP self-call so this
        # single endpoint stays a single per-student round-trip.
        if active_course_ids:
            rows = graph.query(
                """
                MATCH (k:LMSConcept {student_email: $email})
                WHERE k.course_lms_id IN $cids
                OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
                WITH k, count(DISTINCT r) AS breadth
                RETURN k.name, k.name_key, k.course_lms_id,
                       coalesce(k.mention_count, 0), breadth, k.last_seen_at
                ORDER BY (coalesce(k.mention_count, 0) + breadth) DESC,
                         k.last_seen_at DESC
                LIMIT 10
                """,
                {"email": email, "cids": active_course_ids},
            )
        else:
            # No active-term courses (between terms, fresh account) —
            # fall back to the most recent concepts across the whole
            # graph so the dock isn't completely empty.
            rows = graph.query(
                """
                MATCH (k:LMSConcept {student_email: $email})
                OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
                WITH k, count(DISTINCT r) AS breadth
                RETURN k.name, k.name_key, k.course_lms_id,
                       coalesce(k.mention_count, 0), breadth, k.last_seen_at
                ORDER BY k.last_seen_at DESC,
                         (coalesce(k.mention_count, 0) + breadth) DESC
                LIMIT 10
                """,
                {"email": email},
            )
        # Build a code-by-course map once
        course_codes: dict = {}
        try:
            cmap = graph.query("MATCH (c:LMSCourse) RETURN c.lms_id, c.code", {})
            for row in cmap.result_set:
                course_codes[row[0]] = _parse_code(row[1])
        except Exception:
            pass
        for r in rows.result_set:
            name, key, course_lms_id, mc, breadth, last_seen = r
            if not name or not key:
                continue
            human_code = course_codes.get(course_lms_id) or ""
            concepts.append({
                "id": f"concept-{key}",
                "key": key,
                "name": (name or "").strip(),
                "sub": (f"{human_code.lower()} · " if human_code else "") + _relative_when(last_seen),
                "icon": "○",
                "course_code": human_code,
                "mention_count": int(mc or 0),
                "resource_breadth": int(breadth or 0),
            })
    except Exception as e:
        logger.debug("threads concepts skipped: %s", e)

    # ── syllabi (every indexed syllabus, active-term first) ──────────────
    # Show ALL indexed syllabi the student has, regardless of term — they
    # may want to reference last semester's syllabus for prerequisites or
    # repeat material. Active-term ones are listed FIRST (rank 0); past-
    # term ones still appear below (rank 1). Idempotent — deterministic
    # (rank, -chunks, title) ordering.
    active_term_prefixes = _current_term_prefixes()
    syllabi: list[dict] = []
    try:
        rows = graph.query(
            """
            MATCH (c:LMSCourse {student_email: $email})
                  -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r:LMSResource)
            WHERE (toLower(coalesce(r.title, "")) CONTAINS "syllabus"
                   OR toLower(coalesce(r.material_kind, "")) = "syllabus")
            OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
            WITH c, r, count(ch) AS chunks
            RETURN coalesce(r.resource_id, r.id), r.title, c.code, chunks
            ORDER BY chunks DESC, r.title ASC
            """,
            {"email": email},
        )
        for r in rows.result_set:
            rid, title, code, chunks = r
            if not rid:
                continue
            human_code = _parse_code(code) or ""
            up = (code or "").upper()
            is_active = any(up.startswith(p) for p in active_term_prefixes)
            ready = int(chunks or 0) > 0
            tail = "" if is_active else " · past term"
            readiness = "" if ready else " · not yet ingested"
            syllabi.append({
                "id": f"syllabus-{rid}",
                "syllabus_id": rid,
                "name": (title or "syllabus").lower(),
                "sub": (f"{human_code.lower()}{readiness}{tail}"
                        if human_code else f"syllabus{readiness}{tail}"),
                "icon": "☰",
                "chunk_count": int(chunks or 0),
                "is_active_term": is_active,
            })
        # Stable: active-term first (False sorts after True in DESC), then
        # by chunk count, then title.
        syllabi.sort(key=lambda s: (not s["is_active_term"],
                                     -s["chunk_count"],
                                     s["name"]))
    except Exception as e:
        logger.debug("threads syllabi skipped: %s", e)

    # ── homework (single node → opens the doc-builder tiles screen) ──────
    # One durable entry, like the orient anchors. Its sub-line surfaces how
    # many assignments are waiting so the rail hints at the workload without
    # listing every tile (the tiles live in the // homework landing view).
    # Count across ALL enrolled courses (not just active-term) so the hint
    # matches what the tiles screen renders — the tiles fall back to all
    # assignments when the active term has none posted yet.
    assignment_total = 0
    try:
        cnt = graph.query(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(:LMSCourse)
                  -[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            RETURN count(a)
            """,
            {"email": email},
        )
        assignment_total = int(cnt.result_set[0][0]) if cnt.result_set else 0
    except Exception as e:
        logger.debug("threads homework count skipped: %s", e)
    homework = [{
        "id": "homework",
        "name": "homework",
        "sub": (f"{assignment_total} assignment{'s' if assignment_total != 1 else ''} · write with accelerator"
                if assignment_total else "write a document with accelerator"),
        "icon": "✑",
    }]

    return {
        "student_email": email,
        "orient": orient,
        "homework": homework,
        "courses": courses,
        "concepts": concepts,
        "syllabi": syllabi,
        "counts": {
            "courses": len(courses),
            "concepts": len(concepts),
            "syllabi": len(syllabi),
            "homework": assignment_total,
        },
    }


def _week_range_sub(today: date) -> str:
    """09.07 — 09.13 style range for the 'this week' thread sub-line.
    Kept for the /api/week/_legacy rollback path."""
    start = today - timedelta(days=today.weekday())  # Monday
    end = start + timedelta(days=6)
    return f"{start.strftime('%m.%d')} — {end.strftime('%m.%d')}"


_WEEKDAY_IDX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3,
                "fri": 4, "sat": 5, "sun": 6}


def _next_class_meeting(graph, today: date) -> dict | None:
    """Find the soonest upcoming :SyllabusClassMeeting based on weekday.

    Resolves "next Monday at 11:00am" into a concrete date so the orient
    item can show a real date in its sub line."""
    rows = graph.query(
        "MATCH (m:SyllabusClassMeeting) "
        "WHERE m.weekdays IS NOT NULL AND size(m.weekdays) > 0 "
        "RETURN m.meeting_id AS mid, m.course_code AS code, "
        "       m.weekdays AS days, m.start_time AS start, "
        "       m.end_time AS end, m.room AS room"
    ).result_set
    if not rows:
        return None
    today_idx = today.weekday()
    best: tuple[int, str, str, str, str, str, str] | None = None
    for r in rows:
        mid, code, days, start, end, room = r
        if not days:
            continue
        for d in days:
            i = _WEEKDAY_IDX.get((d or "").lower()[:3])
            if i is None:
                continue
            delta = (i - today_idx) % 7
            # If it's today and we have a time, today still counts; we'd
            # need current time to know if class is in the past. For now,
            # treat "today" as 7 days out so it doesn't dominate.
            cmp = 7 if delta == 0 else delta
            cand = (cmp, mid or "", code or "", d, start or "", end or "",
                    room or "")
            if best is None or cand < best:
                best = cand
    if best is None:
        return None
    _, mid, code, day, start, end, room = best
    from datetime import timedelta
    delta_days = (_WEEKDAY_IDX[day] - today_idx) % 7 or 7
    when_date = today + timedelta(days=delta_days)
    when_label = (
        "tomorrow" if delta_days == 1
        else when_date.strftime("%A %m.%d").lower()
    )
    time_label = start if start else "tba"
    room_label = f" · {room}" if room else ""
    return {
        "id": f"next-class-{mid[:8] if mid else 'unknown'}",
        "name": "next class",
        "sub": f"{(code or '').lower()} · {when_label} {time_label}{room_label}",
        "icon": "◇",
    }


def _next_syllabus_event(graph, today: date,
                         kinds: tuple[str, ...]) -> dict | None:
    """Find the soonest :SyllabusEvent of the given kind(s) >= today."""
    kinds_list = list(kinds)
    rows = graph.query(
        "MATCH (e:SyllabusEvent) "
        "WHERE e.date >= $today AND e.kind IN $kinds "
        "RETURN e.date AS d, e.kind AS k, e.title AS t, "
        "       e.course_code AS code "
        "ORDER BY e.date LIMIT 1",
        {"today": today.isoformat(), "kinds": kinds_list},
    ).result_set
    if not rows:
        return None
    d, k, t, code = rows[0]
    title = (t or "").strip()
    if len(title) > 38:
        title = title[:35] + "…"
    return {
        "name": f"next {k.replace('_', ' ')}",
        "sub": f"{(code or '').lower()} · {d} · {title}",
    }


def _reports_sub(today: date) -> str:
    """'week 14 of sp26 · 5 reports' style sub-line for the reports
    dock entry. Lightweight: doesn't fan out the LangGraph here, just
    surfaces the term + a generic 'reports' label. The real counts
    come back inside the /api/reports payload."""
    from datetime import datetime as _dt
    yy = today.year % 100
    m = today.month
    if 1 <= m <= 5:
        term = f"sp{yy:02d}"
    elif 6 <= m <= 7:
        term = f"su{yy:02d}"
    else:
        term = f"fa{yy:02d}"
    return f"{term} · week-by-week"


def _relative_when(ts) -> str:
    """'2:03 pm' / 'yesterday' / 'sunday' / '09.05' depending on
    recency. Matches the v5 mockup's concept-sub copy."""
    if not ts:
        return "indexed"
    try:
        s = str(ts).replace("Z", "+00:00")
        t = datetime.fromisoformat(s)
        now = datetime.now(timezone.utc)
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        diff = now - t
        if diff.total_seconds() < 60 * 90:
            return t.strftime("%-I:%M %p").lower()
        if diff.days < 1:
            return t.strftime("%-I:%M %p").lower()
        if diff.days < 2:
            return "yesterday"
        if diff.days < 7:
            return t.strftime("%A").lower()
        return t.strftime("%m.%d")
    except Exception:
        return "indexed"


from datetime import timedelta  # noqa: E402  (used in _week_range_sub)
