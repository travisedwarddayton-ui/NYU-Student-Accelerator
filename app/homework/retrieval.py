"""Coursework grounding for the homework doc agent.

Reuses the proven assignment-scoped retrieval from app.api.lms (Jina
768d cosine over chunk embeddings) so the doc agent pulls from exactly
the same material universe the assignment chat already grounds on:

  • when the doc is tied to an assignment → that assignment's own chunks
    plus sibling materials in the course linked by shared concepts;
  • when the doc is course-scoped only (a blank document the student
    pointed at a course) → every chunk in that course;
  • otherwise → the student's whole chunk universe.

We deliberately do NOT re-implement embedding/ranking here — that logic
lives once, in lms.py, and is shared.
"""

from __future__ import annotations

import asyncio
import logging

from app.api.lms import _candidate_chunks, _cosine
from app.falkordb_helpers import rows_to_dicts
from app.graph.embedder import embed_text
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


async def _embed_query(text: str) -> list[float]:
    """Embed a retrieval query with the SAME model the chunks use
    (Voyage voyage-3-large, 2048d) so cosine is comparable.  The earlier
    Jina path is dead and produced 768d vectors that silently scored 0
    against the 2048d chunk embeddings."""
    return await asyncio.to_thread(embed_text, text, input_type="query")


def _course_chunks(*, email: str, course_lms_id: str) -> list[dict]:
    """Every chunk attached to a course's materials.

    The graph shape is course → HAS_MODULE → module → HAS_ITEM → resource →
    HAS_CHUNK (same path the unified semantic_search uses).  We also union in
    assignment-attached chunks if any exist."""
    graph = get_student_graph(email)
    rows = rows_to_dicts(graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $cid})
              -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r:LMSResource)
              -[:HAS_CHUNK]->(ch:LMSChunk)
        RETURN DISTINCT ch.id AS id, ch.text AS text, ch.embedding AS embedding,
               r.title AS material_title, 'LMSResource' AS source
        LIMIT 400
        """,
        {"cid": course_lms_id},
    ))
    rows += rows_to_dicts(graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
              -[:HAS_CHUNK]->(ch:LMSChunk)
        RETURN DISTINCT ch.id AS id, ch.text AS text, ch.embedding AS embedding,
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


def _all_chunks(*, email: str) -> list[dict]:
    """Fallback universe — the student's resource chunks across all courses."""
    graph = get_student_graph(email)
    return rows_to_dicts(graph.query(
        """
        MATCH (r:LMSResource {student_email: $e})-[:HAS_CHUNK]->(ch:LMSChunk)
        RETURN ch.id AS id, ch.text AS text, ch.embedding AS embedding,
               r.title AS material_title, 'LMSResource' AS source
        LIMIT 400
        """,
        {"e": email},
    ))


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
    if assignment_lms_id:
        candidates = _candidate_chunks(email=email, lms_id=assignment_lms_id)
    elif course_lms_id:
        candidates = _course_chunks(email=email, course_lms_id=course_lms_id)
    else:
        candidates = _all_chunks(email=email)

    candidates = [c for c in candidates if c.get("embedding") and c.get("text")]
    if not candidates:
        return "", []

    try:
        qvec = await _embed_query(query)
    except Exception as e:  # embed service down — degrade, don't fail the turn
        logger.warning("homework grounding embed failed: %s", e)
        return "", []
    # Guard against any stale-dimension chunks (e.g. old 768d Jina rows): a
    # mismatched length silently scores 0, so just skip them.
    qdim = len(qvec)
    candidates = [c for c in candidates if len(c.get("embedding") or []) == qdim]
    if not candidates:
        return "", []

    scored = [
        {**c, "score": _cosine(qvec, c.get("embedding") or [])}
        for c in candidates
    ]
    scored.sort(key=lambda x: x["score"], reverse=True)
    top = [c for c in scored if c["score"] > 0][:top_k]
    if not top:
        return "", []

    citations = [
        {
            "chunk_id": c["id"],
            "material_title": c.get("material_title") or "course material",
            "source": c.get("source") or "LMSResource",
            "score": round(float(c["score"]), 4),
            "preview": (c.get("text") or "")[:200],
        }
        for c in top
    ]
    context_block = "\n\n".join(
        f"[Source: {c.get('material_title') or 'course material'}]\n{c.get('text') or ''}"
        for c in top
    )
    return context_block, citations
