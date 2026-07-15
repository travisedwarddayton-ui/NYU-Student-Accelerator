"""Portfolio — OECD Learning Compass 2030, Phase 4.

The signature output of the Compass is the three transformative competencies:
  - Creating New Value
  - Reconciling Tensions
  - Taking Responsibility

This endpoint rolls up every piece of evidence (assignments, reflections,
courses) for each competency into a portfolio-ready narrative.  Useful for:
  - Advisor / scholarship conversations ("show me concrete examples")
  - Cover letters and grad-school applications
  - Self-narrative ("here's what I'm becoming")

The data already exists thanks to:
  - Phase 1 (AAR) — student reflections on assignments
  - Phase 2 (Skills) — Qwen-tagged :EXERCISES edges to transformative skills
  - Phase 3 (Agency) — student goals & values
"""

from fastapi import APIRouter, HTTPException, Request

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

router = APIRouter()

TRANSFORMATIVE = [
    "Creating New Value",
    "Reconciling Tensions",
    "Taking Responsibility",
]


def _student_email(request: Request) -> str:
    return get_session_email(request)


@router.get("/portfolio/transformative")
async def transformative_portfolio(request: Request):
    """Return a rich evidence chain for each of the three OECD transformative
    competencies.  Each entry includes:
      - the skill node (description + counts)
      - every assignment that exercised it (with Qwen evidence + course)
      - any reflection text the student wrote on those assignments
      - the courses that covered it (so a student can see breadth)
    """
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    competencies: list[dict] = []
    graph = get_student_graph(email)
    for name in TRANSFORMATIVE:
        sk = rows_to_dicts(graph.query("""
            MATCH (sk:Skill {student_email: $email, name: $name})
            RETURN sk.name AS name, sk.description AS description,
                   coalesce(sk.evidence_count, 0) AS evidence_count,
                   sk.last_exercised_at AS last_exercised_at
            """, {"email": email, "name": name}))
        if not sk:
            continue
        sk = sk[0]
        evidence = rows_to_dicts(graph.query("""
            MATCH (a:LMSAssignment {student_email: $email})
              -[r:EXERCISES]->(sk:Skill {student_email: $email, name: $name})
            OPTIONAL MATCH (c:LMSCourse {student_email: $email})
              -[:HAS_ASSIGNMENT|HAS_MODULE*1..2]->(a)
            RETURN a.lms_id AS lms_id,
                   a.title AS title,
                   a.due_date AS due_date,
                   coalesce(a.aar_anticipation, '') AS anticipation,
                   coalesce(a.aar_reflection, '') AS reflection,
                   a.aar_reflected_at AS reflected_at,
                   a.completed_at AS completed_at,
                   r.evidence AS evidence,
                   r.tagged_at AS tagged_at,
                   c.title AS course_title,
                   c.color AS course_color
            ORDER BY
              CASE WHEN a.aar_reflection IS NOT NULL AND a.aar_reflection <> '' THEN 0 ELSE 1 END,
              a.due_date DESC
            """, {"email": email, "name": name}))
        courses = rows_to_dicts(graph.query("""
            MATCH (a:LMSAssignment {student_email: $email})
              -[:EXERCISES]->(:Skill {student_email: $email, name: $name})
            MATCH (c:LMSCourse {student_email: $email})
              -[:HAS_ASSIGNMENT|HAS_MODULE*1..2]->(a)
            RETURN DISTINCT c.lms_id AS lms_id, c.title AS title, c.color AS color
            ORDER BY c.title
            """, {"email": email, "name": name}))
        evidence_cols = [
            "lms_id", "title", "due_date", "anticipation", "reflection",
            "reflected_at", "completed_at", "evidence", "tagged_at",
            "course_title", "course_color",
        ]
        course_cols = ["lms_id", "title", "color"]
        evidence_dicts = [dict(zip(evidence_cols, row)) for row in evidence]
        reflected_count = sum(1 for e in evidence_dicts if e["reflection"])
        competencies.append({
            "name": sk[0],
            "description": sk[1],
            "evidence_count": sk[2],
            "reflected_count": reflected_count,
            "last_exercised_at": sk[3],
            "courses": [dict(zip(course_cols, row)) for row in courses],
            "evidence": evidence_dicts,
        })

    return {
        "competencies": competencies,
        "totals": {
            "competencies_with_evidence": sum(1 for c in competencies if c["evidence_count"] > 0),
            "total_evidence": sum(c["evidence_count"] for c in competencies),
            "total_reflected": sum(c["reflected_count"] for c in competencies),
        },
    }
