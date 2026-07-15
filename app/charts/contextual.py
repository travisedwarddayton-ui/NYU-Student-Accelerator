"""Contextual chart composers.

Build small JSON chart specs from the student's graph data so the
dashboard can render data-grounded mini-charts INSIDE chat bubbles.
The bar is: every chart must enhance the LEARNING experience. We
intentionally do NOT surface system-internal stats like 'chunks
indexed', 'modules', or 'resources ingested' — those describe the
crawler's progress, not the student's.

What qualifies as a learning chart:
  • grade trajectory + mastery distance — where the student stands
  • upcoming deadlines — what's coming, sorted by urgency
  • weak concepts — which ideas cost them points
  • per-concept grade signal — does mastering this concept move grades?

Idempotent: same (student_email, scope) → same charts.

Spec shape:
  {
    "id": str,              # stable identifier so the renderer can key on it
    "type": "bars"|"dots"|"donut",
    "title": str,           # e.g. "// recent grades"
    "subtitle": str,        # learning-framed one-liner, no chunk counts
    "rows": [
      { "label": str, "value": float, "weak": bool?, "x": int? }
    ],
    "y_max": float?,        # optional explicit ceiling
    "threshold": float?,    # optional reference line (e.g. mastery=90)
  }
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


def _safe_pct(earned, possible) -> float | None:
    try:
        if possible is None:
            return None
        pp = float(possible)
        if pp <= 0:
            return None
        return round(100.0 * float(earned) / pp, 1)
    except Exception:
        return None


def _today() -> date:
    return datetime.now(timezone.utc).date()


# ─── Course-level learning charts ─────────────────────────────────────────


def course_charts(*, student_email: str, course_lms_id: str) -> list[dict[str, Any]]:
    """Up to three charts for a course chat — all learning-focused:
       1. grade trajectory (where you stand, mastery line at 90)
       2. mastery distance (top 5 items by gap-to-90 — what to fix first)
       3. upcoming deadlines for THIS course in the next 30 days
       Returns [] for courses with no learning signal — the chat bubble
       stays text-only rather than rendering a chunk-count chart.
    """
    graph = get_student_graph(student_email)
    charts: list[dict[str, Any]] = []

    # ── Chart 1: recent grades trajectory ───────────────────────────────
    grades_recent: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
            WHERE g.points_possible IS NOT NULL
            RETURN g.item_name, g.points_earned, g.points_possible,
                   g.last_crawled_at
            ORDER BY g.last_crawled_at DESC LIMIT 10
            """,
            {"cid": course_lms_id},
        )
        for row in res.result_set:
            item, pe, pp, _when = row
            pct = _safe_pct(pe, pp)
            if pct is None:
                continue
            grades_recent.append({
                "label": (item or "").strip()[:24],
                "value": pct,
                "weak": pct < 80,
            })
    except Exception as e:
        logger.debug("course_charts.grades: %s", e)
    if grades_recent:
        grades_recent.reverse()  # oldest → newest reads left-to-right
        avg = round(sum(r["value"] for r in grades_recent) / len(grades_recent), 1)
        weak_n = sum(1 for r in grades_recent if r["weak"])
        if weak_n:
            sub = f"avg {avg}% · {weak_n} below 80% — pattern to fix"
        elif avg >= 90:
            sub = f"avg {avg}% · holding mastery — deepen, don't repeat"
        else:
            sub = f"avg {avg}% · room to push toward mastery (90%)"
        charts.append({
            "id": "grade-trajectory",
            "type": "bars",
            "title": "// where you stand",
            "subtitle": sub,
            "rows": grades_recent,
            "y_max": 100,
            "threshold": 90,
        })

    # ── Chart 2: mastery distance (which items are bleeding most points) ─
    gaps: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
            WHERE g.points_possible IS NOT NULL
              AND toFloat(g.points_possible) > 0
              AND toFloat(g.points_earned) / toFloat(g.points_possible) < 0.9
            RETURN g.item_name, g.points_earned, g.points_possible,
                   toFloat(g.points_earned) / toFloat(g.points_possible) AS frac
            ORDER BY frac ASC LIMIT 5
            """,
            {"cid": course_lms_id},
        )
        for row in res.result_set:
            item, pe, pp, frac = row
            pct = _safe_pct(pe, pp)
            if pct is None:
                continue
            gaps.append({
                "label": (item or "").strip()[:24],
                "value": round(90.0 - pct, 1),
                "weak": pct < 80,
            })
    except Exception as e:
        logger.debug("course_charts.mastery_gap: %s", e)
    if gaps:
        worst = gaps[0]
        charts.append({
            "id": "mastery-gap",
            "type": "bars",
            "title": "// fixing these moves your grade",
            "subtitle": (f"the top opener is <em>{worst['label']}</em> · "
                         f"{worst['value']} points to mastery"),
            "rows": gaps,
        })

    # ── Chart 3: upcoming work for THIS course (next 30 days) ────────────
    upcoming: list[dict] = []
    try:
        today = _today()
        end = today + timedelta(days=30)
        res = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.due_date IS NOT NULL
              AND a.due_date >= $start AND a.due_date < $end
            RETURN a.title, a.due_date
            ORDER BY a.due_date ASC LIMIT 6
            """,
            {"cid": course_lms_id,
             "start": today.isoformat(),
             "end": end.isoformat()},
        )
        for row in res.result_set:
            title, due = row
            try:
                d = datetime.fromisoformat(str(due).replace("Z", "+00:00")).date()
            except Exception:
                continue
            days_left = max(0, (d - today).days)
            upcoming.append({
                "label": (title or "").strip()[:24],
                "value": days_left,
                "weak": days_left <= 2,
            })
    except Exception as e:
        logger.debug("course_charts.upcoming: %s", e)
    if upcoming:
        next_due = upcoming[0]
        charts.append({
            "id": "course-upcoming",
            "type": "bars",
            "title": "// what's coming",
            "subtitle": (f"next: <em>{next_due['label']}</em> in "
                         f"{next_due['value']} day"
                         + ("" if next_due["value"] == 1 else "s")),
            "rows": upcoming,
        })

    return charts


# ─── Concept-level learning charts ────────────────────────────────────────


def concept_charts(*, student_email: str, concept_key: str) -> list[dict[str, Any]]:
    """Two charts for a concept chat — both learning-focused:
       1. grade signal for the concept (does mastering this move grades?)
       2. concept cluster strength (which related concepts move with it)
    """
    graph = get_student_graph(student_email)
    charts: list[dict[str, Any]] = []

    # ── Concept seed + course context (needed by both charts) ───────────
    name = ""
    course_lms_id = None
    try:
        cinfo = graph.query(
            """
            MATCH (k:LMSConcept {student_email: $email, name_key: $nk})
            RETURN k.name, k.course_lms_id LIMIT 1
            """,
            {"email": student_email, "nk": concept_key},
        )
        if cinfo.result_set:
            name, course_lms_id = cinfo.result_set[0]
    except Exception as e:
        logger.debug("concept_charts.info: %s", e)
    seed = (name or "").split()[0] if name else ""

    # ── Chart 1: grade signal — items in this course whose name contains
    # the concept's seed word. Sorted oldest → newest left-to-right.
    grade_rows: list[dict] = []
    if seed and course_lms_id:
        try:
            res = graph.query(
                """
                MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
                WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
                  AND g.points_possible IS NOT NULL
                RETURN g.item_name, g.points_earned, g.points_possible,
                       g.last_crawled_at
                ORDER BY g.last_crawled_at DESC LIMIT 8
                """,
                {"cid": course_lms_id, "seed": seed},
            )
            for row in res.result_set:
                item, pe, pp, _when = row
                pct = _safe_pct(pe, pp)
                if pct is None:
                    continue
                grade_rows.append({
                    "label": (item or "").strip()[:22],
                    "value": pct,
                    "weak": pct < 80,
                })
        except Exception as e:
            logger.debug("concept_charts.grades: %s", e)
    if grade_rows:
        grade_rows.reverse()
        weak_n = sum(1 for r in grade_rows if r["weak"])
        charts.append({
            "id": "concept-grade-signal",
            "type": "bars",
            "title": "// does this move your grade?",
            "subtitle": (f"{weak_n} weak score{'' if weak_n == 1 else 's'} "
                         f"on graded work tied to this concept"
                         if weak_n else f"{len(grade_rows)} graded items here are clean — keep them"),
            "rows": grade_rows,
            "y_max": 100,
            "threshold": 90,
        })

    # ── Chart 2: cluster strength — related concepts by how many of YOUR
    # materials they share with the current concept. Higher x = more
    # interlocked: mastering one likely shifts the other.
    cluster: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (r:LMSResource)-[:MENTIONS]->(k:LMSConcept {student_email: $email, name_key: $nk})
            MATCH (r)-[:MENTIONS]->(other:LMSConcept)
            WHERE other.name_key <> $nk
              AND other.student_email = $email
            WITH other, count(DISTINCT r) AS strength
            RETURN other.name, strength
            ORDER BY strength DESC LIMIT 6
            """,
            {"email": student_email, "nk": concept_key},
        )
        for row in res.result_set:
            other, strength = row
            if not other:
                continue
            cluster.append({
                "label": (other or "").strip()[:22],
                "value": int(strength or 0),
            })
    except Exception as e:
        logger.debug("concept_charts.cluster: %s", e)
    if cluster:
        top = cluster[0]
        charts.append({
            "id": "concept-cluster",
            "type": "bars",
            "title": "// learns alongside",
            "subtitle": (f"<em>{top['label']}</em> moves with this one — "
                         "drill them together"),
            "rows": cluster,
        })

    return charts


# ─── Today-level learning chart ───────────────────────────────────────────


def today_charts(*, student_email: str) -> list[dict[str, Any]]:
    """Two charts for the today chat:
       1. deadline density — when is the next week loaded?
       2. weakest concepts across active courses — what to drill today
    """
    graph = get_student_graph(student_email)
    charts: list[dict[str, Any]] = []

    today = _today()
    end = today + timedelta(days=14)

    # ── Chart 1: deadline density next 14 days ──────────────────────────
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.due_date IS NOT NULL
              AND a.due_date >= $start AND a.due_date < $end
            RETURN a.due_date
            """,
            {"start": today.isoformat(), "end": end.isoformat()},
        )
        counts: dict[str, int] = {}
        for row in res.result_set:
            due = row[0]
            try:
                d = datetime.fromisoformat(str(due).replace("Z", "+00:00")).date()
            except Exception:
                continue
            key = d.isoformat()
            counts[key] = counts.get(key, 0) + 1
        rows = []
        for i in range(14):
            d = today + timedelta(days=i)
            rows.append({"label": d.strftime("%a").lower(),
                         "value": counts.get(d.isoformat(), 0),
                         "weak": i <= 2 and counts.get(d.isoformat(), 0) > 0})
        if any(r["value"] > 0 for r in rows):
            total = sum(counts.values())
            charts.append({
                "id": "deadline-density",
                "type": "bars",
                "title": "// the week ahead",
                "subtitle": (f"{total} item{'' if total == 1 else 's'} due "
                             "in the next 14 days — the red bars are within 48 hours"),
                "rows": rows,
            })
    except Exception as e:
        logger.debug("today_charts.density: %s", e)

    # ── Chart 2: weakest concepts across the student's active term ──────
    weak_rows: list[dict] = []
    try:
        # Active courses for this student
        rows = graph.query(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
            RETURN c.lms_id, c.code LIMIT 50
            """,
            {"email": student_email},
        )
        # Build concept→weakness across this student's courses
        weak_map: dict[str, float] = {}
        for c_id, _code in rows.result_set:
            res = graph.query(
                """
                MATCH (k:LMSConcept {student_email: $email})
                WHERE k.course_lms_id = $cid
                WITH k, split(k.name, ' ')[0] AS seed
                OPTIONAL MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
                WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower(seed)
                  AND g.points_possible IS NOT NULL
                  AND toFloat(g.points_possible) > 0
                  AND toFloat(g.points_earned) / toFloat(g.points_possible) < 0.9
                WITH k.name AS name,
                     min(toFloat(g.points_earned) / toFloat(g.points_possible)) AS worst_frac
                WHERE worst_frac IS NOT NULL
                RETURN name, worst_frac
                LIMIT 8
                """,
                {"email": student_email, "cid": c_id},
            )
            for nm, frac in res.result_set:
                if nm is None or frac is None:
                    continue
                pct = round(100.0 * float(frac), 1)
                # keep the WORST occurrence across courses
                prev = weak_map.get(nm)
                if prev is None or pct < prev:
                    weak_map[nm] = pct
        # Sort by lowest pct (most weakness) and take top 5.
        ordered = sorted(weak_map.items(), key=lambda kv: kv[1])[:5]
        for nm, pct in ordered:
            weak_rows.append({
                "label": (nm or "").strip()[:22],
                "value": round(90.0 - pct, 1),
                "weak": pct < 80,
            })
    except Exception as e:
        logger.debug("today_charts.weak_concepts: %s", e)
    if weak_rows:
        top = weak_rows[0]
        charts.append({
            "id": "today-weak-concepts",
            "type": "bars",
            "title": "// drill these to move your grade",
            "subtitle": (f"<em>{top['label']}</em> is the highest-leverage "
                         "concept to fix — points to mastery shown"),
            "rows": weak_rows,
        })

    return charts
