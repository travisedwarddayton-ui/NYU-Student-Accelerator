"""Mastery Map — the student-facing view of their own trajectory.

Repurposes the dead "Skills Map" (Travis, 2026-07-11: "mastery map"). A pure
READ-MODEL over data the product already records — no new mining, nothing
speculative, nothing invented:

  * quiz attempts per week   (Mongo ``quizlet_attempts`` — lesson_id scoped)
  * the questions missed     (the concrete weak-spot evidence)
  * paper progress           (Mongo paper store — sections approved / total)
  * grades where Populi has them (:LMSGrade)

Status per week is an ORDERING heuristic (documented, honest thresholds —
the allowed exception to agentic-not-rules): untouched → no signal yet;
weak < 50% quiz accuracy; working < 80%; strong ≥ 80%. The Coach consumes
the same signals (app.grounding.performance) — this page is the student's
own window onto them.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)
router = APIRouter()


def _email(request: Request) -> str:
    return get_session_email(request)


@router.get("/mastery")
async def mastery(request: Request):
    email = _email(request)
    if not email:
        return JSONResponse({"error": "auth"}, status_code=401)
    g = get_student_graph(email)
    from app.mongo_driver import get_db

    # quiz signal, grouped per (course, lesson) — lesson_id '' = whole-course decks
    per_scope: dict = {}
    misses: dict = {}
    coll = get_db()["quizlet_attempts"]
    async for row in coll.aggregate([
        {"$match": {"student_email": email}},
        {"$group": {"_id": {"off": "$offering_id", "lid": {"$ifNull": ["$lesson_id", ""]}},
                    "attempts": {"$sum": 1},
                    "correct": {"$sum": {"$cond": ["$correct", 1, 0]}}}},
    ]):
        per_scope[(str(row["_id"]["off"]), str(row["_id"]["lid"] or ""))] = row
    async for row in coll.find({"student_email": email, "correct": False},
                               {"question": 1, "offering_id": 1, "lesson_id": 1}
                               ).sort("ts", -1).limit(30):
        key = (str(row.get("offering_id") or ""), str(row.get("lesson_id") or ""))
        misses.setdefault(key, [])
        if len(misses[key]) < 3 and (row.get("question") or "").strip():
            misses[key].append(row["question"].strip()[:160])

    # paper progress per assignment (papers live in Mongo, append-only versioned)
    from app.homework.paper_store import papers_progress
    papers = await papers_progress(email)

    # grades per course (graded work only)
    grades: dict = {}
    for cid, title, sc, pp in g.query(
            "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse)-[:HAS_GRADE]->(gr:LMSGrade) "
            "WHERE gr.score IS NOT NULL AND toFloat(gr.points_possible) > 0 "
            "RETURN c.lms_id, gr.title, toFloat(gr.score), toFloat(gr.points_possible)",
            {"e": email}).result_set:
        grades.setdefault(str(cid), []).append(
            {"title": title, "pct": round(100 * sc / pp)})

    from app.populi.lessons import build_course_weeks
    out = []
    for cid, code, title in g.query(
            "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse) "
            "WHERE coalesce(c.is_current, true) "
            "RETURN c.lms_id, coalesce(c.code,''), coalesce(c.title,'')",
            {"e": email}).result_set:
        weeks_out = []
        for w in build_course_weeks(email, cid):
            lid = str(w.get("id") or "")
            qz = per_scope.get((str(cid), lid))
            pct = round(100 * qz["correct"] / qz["attempts"]) if qz and qz["attempts"] else None
            wk_papers = []
            for a in (w.get("assignments") or []):
                if a.get("kind") == "essay":
                    pr = papers.get(str(a.get("id") or ""))
                    wk_papers.append({"title": a.get("title"), "id": a.get("id"),
                                      "approved": (pr or {}).get("approved", 0),
                                      "total": (pr or {}).get("total", 0)})
            paper_touched = any(p["total"] for p in wk_papers)
            if pct is None and not paper_touched:
                status = "untouched"
            elif pct is not None and pct < 50:
                status = "weak"
            elif pct is not None and pct < 80:
                status = "working"
            elif pct is not None:
                status = "strong"
            else:
                status = "working"          # paper started, no quiz signal yet
            weeks_out.append({
                "lesson_id": lid, "title": w.get("title"),
                "quiz": ({"attempts": qz["attempts"], "correct": qz["correct"], "pct": pct}
                         if qz else None),
                "misses": misses.get((str(cid), lid), []),
                "papers": wk_papers,
                "status": status,
            })
        course_quiz = per_scope.get((str(cid), ""))
        out.append({
            "offering_id": cid, "code": code or title, "title": title,
            "weeks": weeks_out,
            "course_quiz": ({"attempts": course_quiz["attempts"],
                             "correct": course_quiz["correct"],
                             "pct": round(100 * course_quiz["correct"] / course_quiz["attempts"])}
                            if course_quiz and course_quiz["attempts"] else None),
            "course_misses": misses.get((str(cid), ""), []),
            "grades": grades.get(str(cid), []),
        })
    return {"courses": out}
