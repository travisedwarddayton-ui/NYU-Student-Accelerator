"""Coursework grounding for the homework doc agent.

Retrieval goes through app.graph.knn — the FalkorDB vector index when
the local embedder is resident, in-DB lexical scoring otherwise — with
the same scope ladder as before:

  • when the doc is tied to an assignment → that assignment's own chunks
    plus sibling materials in the course linked by shared concepts;
  • when the doc is course-scoped only (a blank document the student
    pointed at a course) → every chunk in that course;
  • otherwise → the student's whole chunk universe.

Ranking happens inside the graph DB; chunk embeddings never cross the
wire (the old shape pulled up to 600 chunks × 4096 floats per call and
cosine-ranked them in Python against a mismatched-dimension query
vector, which silently scored everything 0.0).
"""

from __future__ import annotations

import logging

from app.falkordb_helpers import rows_to_dicts
from app.graph.knn import retrieve as knn_retrieve
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


def _course_chunks(*, email: str, course_lms_id: str) -> list[dict]:
    """Every chunk attached to a course's materials (text only — used by
    course_excerpts for voice/frame grounding, not for ranking).

    The graph shape is course → HAS_MODULE → module → HAS_ITEM → resource →
    HAS_CHUNK (D2L) or course → HAS_RESOURCE → resource → HAS_CHUNK (Populi).
    We also union in assignment-attached chunks if any exist."""
    graph = get_student_graph(email)
    rows = rows_to_dicts(graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $cid})
              -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r:LMSResource)
              -[:HAS_CHUNK]->(ch:LMSChunk)
        RETURN DISTINCT ch.id AS id, ch.text AS text,
               r.title AS material_title, 'LMSResource' AS source
        LIMIT 400
        """,
        {"cid": course_lms_id},
    ))
    rows += rows_to_dicts(graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_RESOURCE]->(r:LMSResource)
              -[:HAS_CHUNK]->(ch:LMSChunk)
        RETURN DISTINCT ch.id AS id, ch.text AS text,
               coalesce(r.title, r.name) AS material_title,
               'LMSResource' AS source
        LIMIT 400
        """,
        {"cid": course_lms_id},
    ))
    rows += rows_to_dicts(graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
              -[:HAS_CHUNK]->(ch:LMSChunk)
        RETURN DISTINCT ch.id AS id, ch.text AS text,
               a.title AS material_title, 'LMSAssignment' AS source
        LIMIT 200
        """,
        {"cid": course_lms_id},
    ))
    seen, out = set(), []
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        out.append(r)
    return out


def course_excerpts(*, email: str, course_lms_id: str,
                    k: int = 5, max_chars: int = 260) -> list[str]:
    """A few short, DIVERSE excerpts of the course's real material — one per
    distinct material — so frame/spec synthesis is grounded in what the course
    actually sounds like, not just its concept labels.  Returns labelled
    strings ("[material] excerpt…")."""
    if not course_lms_id:
        return []
    try:
        chunks = _course_chunks(email=email, course_lms_id=course_lms_id)
    except Exception:
        return []
    out, seen = [], set()
    for ch in chunks:
        title = (ch.get("material_title") or "").strip()
        text = " ".join((ch.get("text") or "").split())
        if len(text) < 80 or title in seen:
            continue
        seen.add(title)
        out.append(f"[{title or 'material'}] {text[:max_chars]}")
        if len(out) >= k:
            break
    return out


async def ground(
    *,
    email: str,
    query: str,
    assignment_lms_id: str | None,
    course_lms_id: str | None,
    top_k: int = 6,
) -> tuple[str, list[dict]]:
    """Retrieve the most relevant coursework for `query`.

    Returns (context_block, citations) where context_block is the
    newline-joined source text ready to drop into a Qwen prompt and
    citations is a UI-friendly list of what was used.

    Never raises on an empty graph — returns ("", []) so the agent can
    still write from the student's instructions alone.
    """
    graph = get_student_graph(email)
    try:
        rows, _mode = await knn_retrieve(
            graph, query_text=query, k=top_k,
            assignment_lms_id=assignment_lms_id,
            course_lms_id=course_lms_id,
        )
    except Exception as e:  # retrieval must never fail the writing turn
        logger.warning("homework grounding retrieval failed: %s", e)
        return "", []

    top = [r for r in rows if r.get("text") and r.get("score", 0) > 0]
    if not top:
        return "", []

    citations = [
        {
            "chunk_id": c["id"],
            "material_title": c.get("title") or "course material",
            "source": c.get("source") or "LMSResource",
            "score": round(float(c["score"]), 4),
            "preview": (c.get("text") or "")[:200],
        }
        for c in top
    ]
    context_block = "\n\n".join(
        f"[Source: {c.get('title') or 'course material'}]\n{c.get('text') or ''}"
        for c in top
    )
    return context_block, citations
