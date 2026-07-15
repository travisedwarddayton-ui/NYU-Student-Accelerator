"""Pull Canvas grades onto :LMSAssignment nodes.

For each LMSCourse the student is enrolled in, hit
  /api/v1/courses/{cid}/students/submissions/self?per_page=100&include[]=submission

and merge the score / grade / submission state onto the matching
LMSAssignment node.  The Coach uses these scores to compute weakness
signals (concepts where the student is underperforming).

Designed to be cheap and idempotent — runs periodically as part of the
material-extractor daemon.  Falls back to the per-assignment include
(`/api/v1/courses/{cid}/assignments?include[]=submission`) when the
submissions/self endpoint isn't available.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) Dio/grade-sync"
)


# ---------------------------------------------------------------------------
# Cookie loading — same pattern as material_extractor
# ---------------------------------------------------------------------------

def _cookies_for(student_email: str, host: str) -> dict[str, str]:
    graph = get_student_graph(student_email)
    r = first_dict(graph.query("""
        MATCH (ps:PortalSession {student_email: $email})
        WHERE ps.status = 'active'
          AND (ps.university_domain = $host OR $host ENDS WITH ps.university_domain)
        RETURN ps.cookies_json AS cookies LIMIT 1
        """, {"email": student_email, "host": host}))
    if not r:
        return {}
    try:
        raw = json.loads(r["cookies"])
    except (TypeError, json.JSONDecodeError):
        return {}
    out: dict[str, str] = {}
    if isinstance(raw, list):
        for c in raw:
            name, value = c.get("name"), c.get("value")
            if name and value:
                out[name] = value
    return out


# ---------------------------------------------------------------------------
# Course discovery
# ---------------------------------------------------------------------------

def _list_courses_for(student_email: str) -> list[dict]:
    graph = get_student_graph(student_email)
    return rows_to_dicts(graph.query("""
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
            RETURN c.lms_id AS lms_id, c.title AS title,
                   c.lms_url AS lms_url
            """, {"email": student_email}))


def _api_base_for(course: dict) -> str | None:
    """Derive the Canvas API base from any course URL.  We expect
    https://utampa.instructure.com/courses/<id> or similar."""
    url = course.get("lms_url") or ""
    if "instructure.com" in url:
        # Extract host
        host = url.split("/")[2] if "://" in url else url.split("/")[0]
        return f"https://{host}/api/v1"
    return None


# ---------------------------------------------------------------------------
# Fetch + write
# ---------------------------------------------------------------------------

async def _fetch_assignments_with_submissions(api_base: str, course_lms_id: str,
                                              cookies: dict[str, str]) -> list[dict]:
    """Returns a list of {id, name, points_possible, submission: {...}}."""
    url = f"{api_base}/courses/{course_lms_id}/assignments?per_page=100&include[]=submission"
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    out: list[dict] = []
    next_url: str | None = url
    async with httpx.AsyncClient(cookies=cookies, follow_redirects=True,
                                 timeout=45.0, headers=headers) as client:
        while next_url:
            r = await client.get(next_url)
            r.raise_for_status()
            page = r.json()
            if isinstance(page, list):
                out.extend(page)
            # Canvas pagination via Link header
            link = r.headers.get("Link") or r.headers.get("link") or ""
            next_url = None
            for part in link.split(","):
                if 'rel="next"' in part:
                    chunk = part.split(";")[0].strip().strip("<>")
                    next_url = chunk
                    break
    return out


def _write_grades(student_email: str, course_lms_id: str,
                  records: list[dict]) -> int:
    """Upsert submission fields onto matching :LMSAssignment nodes."""
    if not records:
        return 0
    graph = get_student_graph(student_email)
    now_iso = datetime.now(timezone.utc).isoformat()
    written = 0
    for rec in records:
        sub = rec.get("submission") or {}
        score = sub.get("score")
        grade = sub.get("grade")
        workflow = sub.get("workflow_state")
        submitted_at = sub.get("submitted_at")
        late = sub.get("late")
        missing = sub.get("missing")
        attempt = sub.get("attempt")
        if score is None and grade is None and workflow is None:
            continue
        res = graph.query("""
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $lid})
            SET a.submission_score = $score,
                a.submission_grade = $grade,
                a.submission_workflow = $workflow,
                a.submission_submitted_at = $submitted_at,
                a.submission_late = $late,
                a.submission_missing = $missing,
                a.submission_attempt = $attempt,
                a.points_possible = $points_possible,
                a.grade_synced_at = $now
            RETURN a.lms_id AS lid
            """, {"email": student_email, "lid": str(rec.get("id")), "score": score, "grade": grade, "workflow": workflow, "submitted_at": submitted_at, "late": late, "missing": missing, "attempt": attempt, "points_possible": rec.get("points_possible"), "now": now_iso})
        if first_dict(res):
            written += 1
    return written


async def sync_student_grades(student_email: str) -> dict:
    """Sync grades across every Canvas course this student is enrolled in."""
    courses = _list_courses_for(student_email)
    if not courses:
        return {"courses": 0, "graded_assignments": 0}

    by_course: dict[str, int] = {}
    total = 0
    for course in courses:
        api_base = _api_base_for(course)
        if not api_base:
            continue
        host = api_base.split("/")[2]
        cookies = _cookies_for(student_email, host)
        if not cookies:
            logger.warning("[grade_sync] no cookies for %s — skipping %s",
                           host, course.get("title"))
            continue
        try:
            recs = await _fetch_assignments_with_submissions(
                api_base, course["lms_id"], cookies,
            )
        except httpx.HTTPError as e:
            logger.warning("[grade_sync] fetch failed for %s: %s",
                           course.get("title"), e)
            continue
        wrote = _write_grades(student_email, course["lms_id"], recs)
        by_course[course["title"]] = wrote
        total += wrote

    return {
        "student_email": student_email,
        "courses": len(courses),
        "graded_assignments": total,
        "by_course": by_course,
    }


async def sync_all_students() -> dict:
    """Sweep grades for every student. Under per-student FalkorDB isolation,
    the central student list lives in Mongo (`students` collection), not in
    any single graph."""
    from app.mongo_driver import get_students_collection
    cursor = get_students_collection().find({}, {"email": 1})
    emails = [doc["email"] async for doc in cursor if doc.get("email")]
    out: dict[str, Any] = {"students": 0, "total_graded": 0, "results": []}
    for email in emails:
        if not email:
            continue
        try:
            res = await sync_student_grades(email)
            out["students"] += 1
            out["total_graded"] += res.get("graded_assignments", 0)
            out["results"].append(res)
        except Exception:
            logger.exception("[grade_sync] failed for %s", email)
    return out


if __name__ == "__main__":
    import asyncio, sys
    email = sys.argv[1] if len(sys.argv) > 1 else None
    out = asyncio.run(sync_student_grades(email)) if email else asyncio.run(sync_all_students())
    print(json.dumps(out, indent=2))
