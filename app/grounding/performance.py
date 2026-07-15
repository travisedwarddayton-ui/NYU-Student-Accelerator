"""Performance snapshot — the student's demonstrated trajectory, for the Coach.

Travis (2026-07-11): "the coach should consider your quizlet scores… and the
assignment scores… the purpose of the coach is to maximise the trajectory of
their material. Clearly the coach is a coach."

Two honest signals, both already recorded by the product:
  * quizlet attempts (Mongo ``quizlet_attempts``) — per-course accuracy plus
    the ACTUAL questions recently missed (a missed question is the most
    concrete weak-spot signal we hold; it carries lesson scope too);
  * LMS grades (:LMSGrade in the student graph) — graded work below par.

The block is compact (≤ ~1200 chars), states only what the data shows, and
is empty when there's no signal — the Coach never fabricates a trajectory.
The PROMPT (coach_graph/_base_system) owns how to use it: connect answers to
demonstrated weak spots when genuinely related, steer the next step, never
shame, never force a connection that isn't there.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_MAX_MISSES = 5


async def performance_block(email: str) -> str:
    parts: list[str] = []

    # ── quizlet signal ──────────────────────────────────────────────────
    try:
        from app.mongo_driver import get_db
        coll = get_db()["quizlet_attempts"]
        per_course: dict[str, dict] = {}
        async for row in coll.aggregate([
            {"$match": {"student_email": email}},
            {"$group": {"_id": "$offering_id",
                        "attempts": {"$sum": 1},
                        "correct": {"$sum": {"$cond": ["$correct", 1, 0]}}}},
        ]):
            per_course[str(row["_id"])] = row
        misses = []
        async for row in coll.find({"student_email": email, "correct": False},
                                   {"question": 1, "offering_id": 1}
                                   ).sort("ts", -1).limit(_MAX_MISSES):
            q = (row.get("question") or "").strip()
            if q:
                misses.append((str(row.get("offering_id") or ""), q))
        if per_course:
            codes = {}
            try:
                from app.neo4j_driver import get_student_graph
                for cid, code in get_student_graph(email).query(
                        "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse) "
                        "RETURN c.lms_id, coalesce(c.code, c.title)", {"e": email}).result_set:
                    codes[str(cid)] = code
            except Exception:
                pass
            lines = ["Quiz accuracy so far:"]
            for cid, st in per_course.items():
                pct = round(100 * st["correct"] / max(st["attempts"], 1))
                lines.append(f"  - {codes.get(cid, cid)}: {st['correct']}/{st['attempts']} ({pct}%)")
            if misses:
                lines.append("Questions they recently got WRONG (their concrete weak spots):")
                for cid, q in misses:
                    lines.append(f"  - [{codes.get(cid, cid)}] {q[:140]}")
            parts.append("\n".join(lines))
    except Exception as e:
        logger.warning("[performance] quizlet signal failed: %s", e)

    # ── grade signal ────────────────────────────────────────────────────
    try:
        from app.neo4j_driver import get_student_graph
        rows = get_student_graph(email).query(
            """
            MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse)-[:HAS_GRADE]->(g:LMSGrade)
            WHERE g.score IS NOT NULL AND g.points_possible IS NOT NULL
              AND toFloat(g.points_possible) > 0
            RETURN coalesce(c.code, c.title), g.title,
                   toFloat(g.score), toFloat(g.points_possible)
            ORDER BY toFloat(g.score)/toFloat(g.points_possible) ASC LIMIT 8
            """, {"e": email}).result_set
        graded = [(c, t, sc, pp) for c, t, sc, pp in rows]
        if graded:
            low = [(c, t, sc, pp) for c, t, sc, pp in graded if sc / pp < 0.75]
            lines = ["Graded work (lowest first):"]
            for c, t, sc, pp in (low or graded)[:5]:
                lines.append(f"  - {c} · {t}: {sc:g}/{pp:g} ({round(100*sc/pp)}%)")
            parts.append("\n".join(lines))
    except Exception as e:
        logger.warning("[performance] grade signal failed: %s", e)

    if not parts:
        return ""
    return ("\nPERFORMANCE SNAPSHOT (what this student's own scores show — "
            "use it to COACH: when the current question genuinely touches one "
            "of their demonstrated weak spots, connect it and steer their next "
            "step; when it doesn't, do NOT force a connection. Encourage — "
            "never shame, never recite this list back verbatim):\n"
            + "\n".join(parts) + "\n")
