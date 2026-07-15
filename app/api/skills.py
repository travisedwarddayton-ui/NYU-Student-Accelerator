"""Skills API — KSAV "S" of the OECD Learning Compass 2030.

Concepts answer "what do I know?", Skills answer "who am I becoming?".

Endpoints:
  GET  /api/skills/overview
       Whole-graph view: every Skill the student has touched, with
       evidence counts, last-exercised date, and the assignments that
       provided the evidence.

  GET  /api/skills/{name}
       Drill-down: every assignment that exercises this skill, the
       evidence text Qwen attached, and which courses the skill spans.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

router = APIRouter()


def _student_email(request: Request) -> str:
    return get_session_email(request)


@router.get("/skills/overview")
async def skills_overview(request: Request):
    """Full skills landscape for the dashboard.

    Returns:
      - skills: all Skill nodes (whether exercised or not), grouped by
        category, with evidence_count + last_exercised_at + course_count.
      - by_category: rolled-up totals per category for the cloud view.
      - top: top 8 skills by evidence count for a "Strongest skills" tile.
    """
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    graph = get_student_graph(email)
    skills = rows_to_dicts(graph.query("""
        MATCH (sk:Skill {student_email: $email})
        OPTIONAL MATCH (sk)<-[:EXERCISES]-(a:LMSAssignment {student_email: $email})
        OPTIONAL MATCH (c:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT|HAS_MODULE*1..2]->(a)
        WITH sk, count(DISTINCT a) AS asg_count, count(DISTINCT c) AS course_count
        RETURN sk.name AS name, sk.category AS category,
               sk.description AS description,
               coalesce(sk.evidence_count, asg_count) AS evidence_count,
               sk.last_exercised_at AS last_exercised_at,
               asg_count, course_count,
               coalesce(sk.is_oecd_core, false) AS is_oecd_core
        ORDER BY evidence_count DESC, sk.name
        """, {"email": email}))

    out = [dict(zip(['name', 'category', 'description', 'evidence_count', 'last_exercised_at', 'asg_count', 'course_count', 'is_oecd_core'], r)) for r in skills]
    by_cat: dict[str, dict] = {}
    for sk in out:
        cat = sk["category"] or "other"
        bucket = by_cat.setdefault(cat, {"category": cat, "skills": [], "total_evidence": 0})
        bucket["skills"].append(sk)
        bucket["total_evidence"] += sk["evidence_count"] or 0
    top = [sk for sk in out if (sk["evidence_count"] or 0) > 0][:8]
    return {
        "skills": out,
        "by_category": list(by_cat.values()),
        "top": top,
        "totals": {
            "skills_seeded": len(out),
            "skills_with_evidence": sum(1 for sk in out if (sk["evidence_count"] or 0) > 0),
            "total_evidence": sum((sk["evidence_count"] or 0) for sk in out),
        },
    }


@router.get("/skills/{name}")
async def skill_detail(name: str, request: Request):
    """Drill-down for one skill: every assignment + course that contributes."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    graph = get_student_graph(email)
    skill = first_dict(graph.query("""
        MATCH (sk:Skill {student_email: $email, name: $name})
        RETURN sk.name AS name, sk.category AS category,
               sk.description AS description,
               coalesce(sk.evidence_count, 0) AS evidence_count,
               sk.last_exercised_at AS last_exercised_at
        """, {"email": email, "name": name}))
    if not skill:
        raise HTTPException(404, f"Skill not found: {name}")

    evidence = rows_to_dicts(graph.query("""
        MATCH (a:LMSAssignment {student_email: $email})-[r:EXERCISES]->(sk:Skill {student_email: $email, name: $name})
        OPTIONAL MATCH (c:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT|HAS_MODULE*1..2]->(a)
        RETURN a.lms_id AS lms_id, a.title AS title, a.due_date AS due_date,
               r.evidence AS evidence,
               r.tagged_at AS tagged_at,
               c.title AS course_title, c.color AS course_color
        ORDER BY a.due_date DESC
        LIMIT 30
        """, {"email": email, "name": name}))

    courses = rows_to_dicts(graph.query("""
        MATCH (a:LMSAssignment {student_email: $email})-[:EXERCISES]->(:Skill {student_email: $email, name: $name})
        MATCH (c:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT|HAS_MODULE*1..2]->(a)
        RETURN DISTINCT c.lms_id AS lms_id, c.title AS title, c.color AS color
        ORDER BY c.title
        """, {"email": email, "name": name}))

    return {
        "skill": skill,
        "evidence": [dict(zip(['lms_id', 'title', 'due_date', 'evidence', 'tagged_at', 'course_title', 'course_color'], e)) for e in evidence],
        "courses": [dict(zip(['lms_id', 'title', 'color'], c)) for c in courses],
        "counts": {
            "evidence": len(evidence),
            "courses": len(courses),
        },
    }