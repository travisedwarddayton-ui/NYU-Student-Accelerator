"""The ingest TAXONOMY — the declared shape of a course, checked as a contract.

Travis (2026-07-11): "we know there are lessons, lessons have assignments,
some assignments are papers, some are discussions, there are links, there
are files — build a taxonomy, and if the integration does not discover it,
keep evolving until the taxonomy is satisfied."

This module is phase one of that design: the contract (SLOTS) plus the
coverage engine that walks it. Every slot resolves to exactly one of three
states — never a silent pass:

  satisfied    — verified data in the graph meets the slot's predicate.
  absent       — absent WITH EVIDENCE: the source provably doesn't have it
                 (an index that lists 0 lessons, a chrome-only assignment
                 page distilled to honest-empty, a link whose fetch failed
                 and is flagged). Absence is a finding, not a failure.
  unsatisfied  — we cannot show either; this is what the evolution ladder
                 (retry → heal → discover) exists to climb.

Runs at the end of every initial/full sync and on ad-hoc poll requests
(routes in app/api/sync.py). The report is stamped on the course node
(coverage_json / coverage_pct / coverage_at) so it is dean-inspectable and
cheap to read back.

Honesty rules inherited from the rest of the pipeline: predicates read only
verified stored data; nothing here crawls, generates, or guesses. A slot
marked `optional` never counts against coverage (weight %, key points).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


def _one(graph, q: str, params: dict) -> list:
    rs = graph.query(q, params).result_set
    return rs[0] if rs else []


# ── slot checkers ───────────────────────────────────────────────────────────
# Each returns (state, detail) for one course. `n_bad/n_total` style detail
# strings keep the report readable without a schema.

def _lessons_captured(g, cid):
    idx, stored = _one(g, """
        MATCH (c:LMSCourse {lms_id:$c}) OPTIONAL MATCH (c)-[:HAS_LESSON]->(l)
        RETURN c.lessons_index_count, count(l)""", {"c": cid}) or (None, 0)
    if idx is None:
        return ("unsatisfied", "lessons index never counted — course not synced by the lessons pass")
    if int(idx) == 0:
        return ("absent", "the Populi lessons index lists 0 lessons")
    if stored >= int(idx):
        return ("satisfied", f"{stored} stored of {idx} on the index")
    return ("unsatisfied", f"capture loss: {stored} stored of {idx} on the index")


def _assignments_captured(g, cid):
    idx, stored = _one(g, """
        MATCH (c:LMSCourse {lms_id:$c}) OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a)
        RETURN c.assignments_index_count, count(a)""", {"c": cid}) or (None, 0)
    if idx is None:
        return ("unsatisfied", "assignments index never counted")
    if int(idx) == 0:
        return ("absent", "the Populi assignments index lists 0 assignments")
    if stored >= int(idx):
        return ("satisfied", f"{stored} stored of {idx} on the index")
    return ("unsatisfied", f"capture loss: {stored} stored of {idx} on the index")


def _lesson_prose(g, cid):
    total, ok, shell = _one(g, """
        MATCH (:LMSCourse {lms_id:$c})-[:HAS_LESSON]->(l:LMSLesson)
        RETURN count(l),
               sum(CASE WHEN size(coalesce(l.summary,'')) >= 80 THEN 1 ELSE 0 END),
               sum(CASE WHEN coalesce(l.fetch_status,'') = 'shell' THEN 1 ELSE 0 END)
        """, {"c": cid}) or (0, 0, 0)
    if not total:
        return ("absent", "no lessons to carry prose")
    if ok == total:
        return ("satisfied", f"professor prose on {ok}/{total} lessons")
    if ok + shell == total:
        return ("absent", f"{ok}/{total} with prose; {shell} flagged shells (page capture failed, visible)")
    return ("unsatisfied", f"only {ok}/{total} lessons carry prose (no shell evidence for the rest)")


def _lesson_key_points(g, cid):
    total, ok = _one(g, """
        MATCH (:LMSCourse {lms_id:$c})-[:HAS_LESSON]->(l:LMSLesson)
        WHERE size(coalesce(l.summary,'')) >= 80
        RETURN count(l),
               sum(CASE WHEN l.bullets_json IS NOT NULL THEN 1 ELSE 0 END)
        """, {"c": cid}) or (0, 0)
    if not total:
        return ("absent", "no prose to summarise")
    if ok == total:
        return ("satisfied", f"key points cached on {ok}/{total} prose lessons")
    return ("unsatisfied", f"key points on {ok}/{total} (generated lazily on week-page view)")


def _assignment_kind(g, cid):
    total, ok = _one(g, """
        MATCH (:LMSCourse {lms_id:$c})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        RETURN count(a),
               sum(CASE WHEN coalesce(a.deliverable_kind,'') IN ['essay','discussion','other']
                   THEN 1 ELSE 0 END)""", {"c": cid}) or (0, 0)
    if not total:
        return ("absent", "no assignments to classify")
    if ok == total:
        return ("satisfied", f"kind (essay/discussion/other) on {ok}/{total}")
    return ("unsatisfied", f"kind on only {ok}/{total}")


def _assignment_requirements(g, cid):
    total, clean, honest_empty = _one(g, """
        MATCH (:LMSCourse {lms_id:$c})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        RETURN count(a),
               sum(CASE WHEN size(coalesce(a.description_clean,'')) > 0 THEN 1 ELSE 0 END),
               sum(CASE WHEN size(coalesce(a.description_clean,'')) = 0
                         AND a.desc_clean_hash IS NOT NULL THEN 1 ELSE 0 END)
        """, {"c": cid}) or (0, 0, 0)
    if not total:
        return ("absent", "no assignments to carry requirements")
    if clean == total:
        return ("satisfied", f"distilled instructions on {clean}/{total}")
    if clean + honest_empty == total:
        return ("absent", f"{clean}/{total} with instructions; {honest_empty} provably have "
                          "no written prompt in Populi (distilled honest-empty)")
    return ("unsatisfied", f"{total - clean - honest_empty}/{total} never distilled")


def _assignment_due(g, cid):
    total, ok = _one(g, """
        MATCH (:LMSCourse {lms_id:$c})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        RETURN count(a),
               sum(CASE WHEN size(coalesce(a.due_date,'')) > 0
                         OR size(coalesce(a.due_window,'')) > 0 THEN 1 ELSE 0 END)
        """, {"c": cid}) or (0, 0)
    if not total:
        return ("absent", "no assignments to date")
    if ok == total:
        return ("satisfied", f"due signal (date or window) on {ok}/{total}")
    return ("unsatisfied", f"due signal on only {ok}/{total}")


def _assignment_weight(g, cid):
    total, ok = _one(g, """
        MATCH (:LMSCourse {lms_id:$c})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        RETURN count(a),
               sum(CASE WHEN size(coalesce(a.weight_pct,'')) > 0 THEN 1 ELSE 0 END)
        """, {"c": cid}) or (0, 0)
    if not total:
        return ("absent", "no assignments to weight")
    if ok == total:
        return ("satisfied", f"grade weight on {ok}/{total}")
    return ("unsatisfied", f"grade weight on {ok}/{total} (index may not publish a % column)")


def _assignment_home(g, cid):
    n_lessons, has_map = _one(g, """
        MATCH (c:LMSCourse {lms_id:$c}) OPTIONAL MATCH (c)-[:HAS_LESSON]->(l)
        RETURN count(l), c.asg_map_json IS NOT NULL""", {"c": cid}) or (0, False)
    if not n_lessons:
        return ("absent", "no lessons to map assignments onto")
    if has_map:
        return ("satisfied", "assignment→lesson map cached (unmapped items go to Course-wide, visibly)")
    return ("unsatisfied", "assignment→lesson map missing")


def _links_fetched(g, cid):
    total, ok, failed = _one(g, """
        MATCH (:LMSCourse {lms_id:$c})-[:HAS_RESOURCE]->(r:LMSResource {kind:'Link'})
        RETURN count(r),
               sum(CASE WHEN r.mongo_id IS NOT NULL THEN 1 ELSE 0 END),
               sum(CASE WHEN r.mongo_id IS NULL AND coalesce(r.fetch_status,'')='failed'
                   THEN 1 ELSE 0 END)""", {"c": cid}) or (0, 0, 0)
    if not total:
        return ("absent", "no external links in this course")
    if ok == total:
        return ("satisfied", f"link targets captured {ok}/{total}")
    if ok + failed == total:
        return ("absent", f"{ok}/{total} captured; {failed} fetch-failed and flagged (heal retries)")
    return ("unsatisfied", f"{total - ok - failed}/{total} links never attempted")


def _resources_embedded(g, cid):
    total, done, unsup = _one(g, """
        MATCH (:LMSCourse {lms_id:$c})-[:HAS_RESOURCE]->(r:LMSResource)
        WHERE r.mongo_id IS NOT NULL
        RETURN count(r),
               sum(CASE WHEN coalesce(r.embed_status,'')='done' THEN 1 ELSE 0 END),
               sum(CASE WHEN coalesce(r.embed_status,'')='unsupported' THEN 1 ELSE 0 END)
        """, {"c": cid}) or (0, 0, 0)
    if not total:
        return ("absent", "no stored resources to embed")
    if done == total:
        return ("satisfied", f"embedded {done}/{total}")
    if done + unsup == total:
        return ("absent", f"{done}/{total} embedded; {unsup} have no extractable text (flagged, reader falls back to viewer)")
    return ("unsatisfied", f"{total - done - unsup}/{total} awaiting an embed window")


# ── the contract ────────────────────────────────────────────────────────────
SLOTS = [
    {"slot": "lessons.captured",         "expect": "every lesson the index lists is stored",            "optional": False, "fn": _lessons_captured},
    {"slot": "assignments.captured",     "expect": "every assignment the index lists is stored",        "optional": False, "fn": _assignments_captured},
    {"slot": "lesson.prose",             "expect": "each lesson carries the professor's prose",         "optional": False, "fn": _lesson_prose},
    {"slot": "lesson.key_points",        "expect": "prose lessons carry AI key points",                 "optional": True,  "fn": _lesson_key_points},
    {"slot": "assignment.kind",          "expect": "each assignment is typed essay/discussion/other",   "optional": False, "fn": _assignment_kind},
    {"slot": "assignment.requirements",  "expect": "each assignment carries its distilled instruction or provable absence", "optional": False, "fn": _assignment_requirements},
    {"slot": "assignment.due",           "expect": "each assignment carries a due date or window",      "optional": False, "fn": _assignment_due},
    {"slot": "assignment.weight",        "expect": "each assignment carries its share of the grade",    "optional": True,  "fn": _assignment_weight},
    {"slot": "assignment.home",          "expect": "assignments map to their lesson (or Course-wide, visibly)", "optional": False, "fn": _assignment_home},
    {"slot": "links.fetched",            "expect": "every external link's target is captured or flagged", "optional": False, "fn": _links_fetched},
    {"slot": "resources.embedded",       "expect": "every stored resource is embedded or provably unembeddable", "optional": False, "fn": _resources_embedded},
]


def course_coverage(email: str) -> list[dict]:
    """Walk the taxonomy for every current course. Pure graph reads."""
    g = get_student_graph(email)
    out = []
    for cid, code, title in g.query(
            "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse) "
            "WHERE coalesce(c.is_current, true) "
            "RETURN c.lms_id, coalesce(c.code,''), coalesce(c.title,'')",
            {"e": email}).result_set:
        slots, unsat = {}, []
        for s in SLOTS:
            try:
                state, detail = s["fn"](g, cid)
            except Exception as e:  # a broken checker is itself unsatisfied, loudly
                state, detail = "unsatisfied", f"checker error: {e}"
                logger.exception("[taxonomy] %s failed for %s", s["slot"], cid)
            slots[s["slot"]] = {"state": state, "detail": detail,
                                "expect": s["expect"], "optional": s["optional"]}
            if state == "unsatisfied" and not s["optional"]:
                unsat.append(s["slot"])
        graded = [s for s in SLOTS if not s["optional"]]
        pct = round(100 * sum(1 for s in graded
                              if slots[s["slot"]]["state"] != "unsatisfied") / max(len(graded), 1))
        out.append({"offering_id": cid, "code": code or title, "title": title,
                    "slots": slots, "unsatisfied": unsat, "coverage_pct": pct})
    return out


def stamp_coverage(email: str) -> dict:
    """Compute coverage and persist it on each course node — called at the
    end of every full sync and by the ad-hoc poll. Returns a summary."""
    g = get_student_graph(email)
    now = datetime.now(timezone.utc).isoformat()
    report = course_coverage(email)
    for c in report:
        g.query(
            "MATCH (c:LMSCourse {lms_id:$c}) "
            "SET c.coverage_json=$j, c.coverage_pct=$p, c.coverage_at=$now",
            {"c": c["offering_id"], "j": json.dumps(c["slots"]),
             "p": c["coverage_pct"], "now": now})
    return {"courses": len(report),
            "min_coverage_pct": min((c["coverage_pct"] for c in report), default=100),
            "unsatisfied_total": sum(len(c["unsatisfied"]) for c in report)}
