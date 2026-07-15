"""Dio overview — the landing tab that answers "what should I be doing?"

DASHBOARD CALLER STATUS — v5: the v5 today brief (app/api/today.py)
replaces this view as the landing surface. The /api/dio endpoints
remain LIVE for the agents service (which still composes overview
data on demand) and the post-auth sync pipeline. Do not delete.
Reuse the analytics + time-bucket helpers here when extending
/api/today rather than duplicating.

One endpoint, one round-trip: time-bucketed work + analytics + positive
streaks all at once so the dashboard can render in a single paint.
"""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

router = APIRouter()


def _student_email(request: Request) -> str:
    return get_session_email(request)


@router.get("/dio/overview")
async def dio_overview(request: Request):
    """One-shot landing-tab payload.

    Buckets:
      - today        : items due today + study blocks scheduled today
      - this_week    : items due in the next 7 days (excluding today)
      - this_month   : items due in the next 30 days (excluding today + this_week)
      - completed_recent : the last 5 marked-complete assignments

    Analytics (all graph-derived, no extra LLM calls):
      - completion_rate_30d  : % of graded assignments at >= 80% in last 30 days
      - hours_studied_week   : sum of StudyBlock durations this week
      - hours_by_course_week : per-course breakdown for stacked-bar viz
      - weak_spots           : count of concepts < 75% (filtered: past-due, >=5pts, >=2 asg)
      - cross_course_threads : count of concepts in 2+ courses
      - at_risk_courses      : courses with avg grade < 70%
      - streak_days          : consecutive days with at least one StudyBlock OR completion
    """
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    today = datetime.now(timezone.utc).date()
    today_iso = today.isoformat()
    week_end = (today + timedelta(days=7)).isoformat()
    month_end = (today + timedelta(days=30)).isoformat()

    # ---- Time-bucketed assignments ----
    bucket_rows = rows_to_dicts(get_student_graph(email).query(
            """
            MATCH (a:LMSAssignment {student_email: $email})
            WHERE a.due_date IS NOT NULL AND a.due_date <> ''
              AND a.due_date >= $today AND a.due_date < $month_end
              AND a.completed_at IS NULL
            OPTIONAL MATCH (c:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT|HAS_MODULE*1..2]->(a)
            WITH a, c, substring(a.due_date, 0, 10) AS due_day
            RETURN a.lms_id AS lms_id, a.title AS title,
                   a.due_date AS due_date,
                   a.points AS points,
                   coalesce(a.material_kind, 'assignment') AS kind,
                   coalesce(a.synthesized, false) AS synthesized,
                   c.title AS course_title,
                   c.color AS course_color,
                   c.lms_id AS course_lms_id,
                   due_day
            ORDER BY a.due_date ASC
            LIMIT 60
            """,
            {
                "email": email,
                "today": today_iso,
                "month_end": month_end,
            },
        ))

    # ---- Today's study blocks + week's blocks (for hours_studied) ----
    sb_rows = rows_to_dicts(get_student_graph(email).query(
            """
            MATCH (b:StudyBlock {student_email: $email})
            WHERE b.block_date >= $today AND b.block_date < $month_end
            RETURN b.id AS id, b.title AS title, b.block_date AS block_date,
                   b.start AS start, b.end AS end, b.duration_min AS duration_min,
                   b.course_title AS course_title, b.color AS color,
                   b.theme AS theme, b.importance AS importance,
                   b.assignment_lms_ids AS assignment_lms_ids
            ORDER BY b.block_date, b.start
            """,
            {
                "email": email,
                "today": today_iso,
                "month_end": month_end,
            },
        ))

    # ---- Recent completions (positive signal) ----
    completed = rows_to_dicts(get_student_graph(email).query(
            """
            MATCH (a:LMSAssignment {student_email: $email})
            WHERE a.completed_at IS NOT NULL
            OPTIONAL MATCH (c:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT|HAS_MODULE*1..2]->(a)
            RETURN a.lms_id AS lms_id, a.title AS title,
                   a.completed_at AS completed_at,
                   c.title AS course_title, c.color AS course_color
            ORDER BY a.completed_at DESC
            LIMIT 6
            """,
            {"email": email},
        ))

    # ---- Completion rate: graded in last 30 days at >= 80% ----
    comp_rate = first_dict(get_student_graph(email).query(
        """
        MATCH (a:LMSAssignment {student_email: $email})
        WHERE a.submission_score IS NOT NULL
          AND coalesce(a.points_possible, a.points, 0) > 0
          AND a.due_date IS NOT NULL
          AND a.due_date >= $back_30
          AND a.due_date <= $today_iso
        WITH (toFloat(a.submission_score) / toFloat(coalesce(a.points_possible, a.points))) * 100.0 AS pct
        RETURN count(*) AS total,
               sum(CASE WHEN pct >= 80 THEN 1 ELSE 0 END) AS strong
        """,
        {
            "email": email,
            "back_30": (today - timedelta(days=30)).isoformat(),
            "today_iso": today_iso,
        },
    ))

    # ---- Weak spots count (uses same filter as /coach/weaknesses) ----
    weak_count = first_dict(get_student_graph(email).query(
        """
        MATCH (a:LMSAssignment {student_email: $email})-[:MENTIONS]->
              (lc:LMSConcept)-[:CANONICALIZES_AS]->(g:Concept {student_email: $email})
        WHERE a.submission_score IS NOT NULL
          AND coalesce(a.points_possible, a.points, 0) >= 5
          AND (a.due_date IS NULL OR a.due_date <= $today_iso)
        WITH g, a,
             (toFloat(a.submission_score) / toFloat(coalesce(a.points_possible, a.points))) * 100.0 AS pct
        WITH g, count(DISTINCT a) AS n, avg(pct) AS avg_pct
        WHERE n >= 2 AND avg_pct < 75.0
        RETURN count(g) AS weak_count
        """,
        {"email": email, "today_iso": today_iso},
    ))

    # ---- Cross-course concept threads ----
    cross = first_dict(get_student_graph(email).query(
        """
        MATCH (g:Concept {student_email: $email})
        WHERE g.course_count >= 2
        RETURN count(g) AS n
        """,
        {"email": email},
    ))

    # ---- Per-course average grade (last 60 days) → at-risk count ----
    course_grades = rows_to_dicts(get_student_graph(email).query(
            """
            MATCH (c:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT|HAS_MODULE*1..2]->(a:LMSAssignment)
            WHERE a.submission_score IS NOT NULL
              AND coalesce(a.points_possible, a.points, 0) > 0
              AND a.due_date IS NOT NULL AND a.due_date >= $back_60
            WITH c, (toFloat(a.submission_score) / toFloat(coalesce(a.points_possible, a.points))) * 100.0 AS pct
            WITH c, avg(pct) AS avg_pct, count(*) AS n
            WHERE n >= 1
            RETURN c.lms_id AS lms_id, c.title AS title, c.color AS color,
                   round(avg_pct * 10) / 10.0 AS avg_pct, n
            ORDER BY avg_pct ASC
            """,
            {
                "email": email,
                "back_60": (today - timedelta(days=60)).isoformat(),
            },
        ))

    # ---- Streak: consecutive days with a StudyBlock OR completion (back from today) ----
    active_days_rows = rows_to_dicts(get_student_graph(email).query(
            """
            MATCH (a:LMSAssignment {student_email: $email})
            WHERE a.completed_at IS NOT NULL
            RETURN DISTINCT substring(a.completed_at, 0, 10) AS day
            UNION
            MATCH (b:StudyBlock {student_email: $email})
            WHERE b.block_date IS NOT NULL
            RETURN DISTINCT substring(b.block_date, 0, 10) AS day
            """,
            {"email": email},
        ))

    # ---- Bucket the assignments in Python ----
    bucket = {"today": [], "this_week": [], "this_month": []}
    for r in bucket_rows:
        d = r[9]  # due_day
        item = {
            "lms_id": r[0],  # lms_id
            "title": r[1],  # title
            "due_date": r[2],  # due_date
            "points": r[3],  # points
            "kind": r[4],  # kind
            "synthesized": r[5],  # synthesized
            "course_title": r[6],  # course_title
            "course_color": r[7] or "#4A90D9",  # course_color
            "course_lms_id": r[8],  # course_lms_id
        }
        if d == today_iso:
            bucket["today"].append(item)
        elif d < week_end:
            bucket["this_week"].append(item)
        else:
            bucket["this_month"].append(item)

    # ---- Bucket study blocks ----
    sb_today = []
    sb_week  = []   # study blocks in (+1 .. +7 days)
    sb_month = []   # study blocks in (+7 .. +30 days)
    sb_week_total = 0
    sb_by_course: dict[str, dict] = {}
    for b in sb_rows:
        d = b[3][:10] if b[3] else ""  # block_date
        item = {
            "id": b[0],  # id
            "title": b[1],  # title
            "block_date": b[2],  # block_date
            "start": b[4],  # start
            "end": b[5],  # end
            "duration_min": b[6],  # duration_min
            "course_title": b[7],  # course_title
            "color": b[8] or "#4A90D9",  # color
            "theme": b[9],  # theme
            "importance": b[10],  # importance
            "kind": b[11].get("kind") if b[11] else "prep",  # kind
            "assignment_lms_ids": b[12] or [],  # assignment_lms_ids
        }
        if d == today_iso:
            sb_today.append(item)
        elif d and d < week_end:
            sb_week.append(item)
        elif d:
            sb_month.append(item)
        # Week aggregate (today + next 7) for the analytics tile.
        if d and d < week_end:
            mins = b[6] or 0  # duration_min
            sb_week_total += mins
            ck = b[7] or "Other"  # course_title
            sb_by_course.setdefault(ck, {"course": ck, "color": item["color"], "minutes": 0})
            sb_by_course[ck]["minutes"] += mins

    # ---- Streak calc ----
    active_days = sorted({r[0] for r in active_days_rows if r[0]}, reverse=True)  # day
    streak = 0
    cursor = today
    for day in active_days:
        if day == cursor.isoformat():
            streak += 1
            cursor -= timedelta(days=1)
        elif day > cursor.isoformat():
            continue
        else:
            break

    total_graded = (comp_rate[0] or 0) if comp_rate else 0  # total
    strong_graded = (comp_rate[1] or 0) if comp_rate else 0  # strong
    completion_rate = round((strong_graded / total_graded) * 100) if total_graded else None

    at_risk = [c for c in course_grades if c[3] is not None and c[3] < 70]  # avg_pct

    return {
        "ok": True,
        "as_of": datetime.now(timezone.utc).isoformat(),
        "buckets": {
            "today": {
                "due": bucket["today"],
                "study_blocks": sb_today,
            },
            "this_week": {
                "due": bucket["this_week"],
                "study_blocks": sb_week,
            },
            "this_month": {
                "due": bucket["this_month"],
                "study_blocks": sb_month,
            },
        },
        "completed_recent": [
            {
                "lms_id": r[0],  # lms_id
                "title": r[1],  # title
                "completed_at": r[2],  # completed_at
                "course_title": r[3],  # course_title
                "course_color": r[4] or "#4A90D9",  # course_color
            }
            for r in completed
        ],
        "analytics": {
            "completion_rate_30d": completion_rate,
            "graded_30d": total_graded,
            "hours_studied_week_min": sb_week_total,
            "hours_by_course_week": sorted(sb_by_course.values(),
                                           key=lambda x: x["minutes"], reverse=True),
            "weak_spots": (weak_count[0] if weak_count else 0) or 0,  # weak_count
            "cross_course_threads": (cross[0] if cross else 0) or 0,  # n
            "course_grades": [
                {
                    "lms_id": c[0],  # lms_id
                    "title": c[1],  # title
                    "color": c[2] or "#4A90D9",  # color
                    "avg_pct": c[3],  # avg_pct
                    "n": c[4],  # n
                }
                for c in course_grades
            ],
            "at_risk_courses": [
                {"lms_id": c[0], "title": c[1], "avg_pct": c[3]}  # lms_id, title, avg_pct
                for c in at_risk
            ],
            "streak_days": streak,
        },
    }
