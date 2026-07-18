"""Student-chunk retrieval through the FalkorDB vector index.

Every chat surface used to pull hundreds of :LMSChunk rows WITH their
embeddings over the wire and cosine-rank them in Python. That pattern
was broken twice over: the wire cost (up to 800 chunks × 4096 floats
per request), and the query vector came from Voyage (2048-d) while the
live chunks are embedded by the local qwen3-embedding-8b (4096-d) —
mismatched dims silently cosine to 0.0, so "semantic" ranking degraded
to arbitrary row order.

This module is the one retrieval choke-point, with two modes chosen at
call time:

  semantic — the local 4096-d embedder is resident on the card (or the
             caller already holds a query vector): KNN through the
             LMSChunk vector index (db.idx.vector.queryNodes), scope
             applied to the yielded nodes. ~30 ms on a 5.5k-chunk
             graph; no embeddings leave the DB. The embedder check is
             a 3 s ping — we never trigger a GPU swap from a chat path.
  lexical  — the usual case while the card serves chat: stopworded
             unigram/bigram CONTAINS scoring computed in-DB (~70 ms on
             the same graph). Honest fallback, same row shape.

Scopes mirror the queries they replaced (today / homework / lms
assignment chat / syllabus chat / concept chat). Rows come back as
{id, text, title, source, course_code, score} sorted by score
descending; semantic score is 1 − cosine distance. The second element
of the returned tuple names the mode actually used:
'semantic' | 'lexical' | 'none'.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

logger = logging.getLogger(__name__)

# Same stop set as app/populi/doc_chat_graph.py so lexical grounding
# behaves identically across the doc-chat and graph-chat surfaces.
_STOP = {
    "the", "and", "for", "are", "but", "not", "you", "all", "any", "can", "her",
    "was", "one", "our", "out", "his", "has", "had", "how", "what", "why", "who",
    "does", "did", "this", "that", "with", "from", "have", "them", "they", "will",
    "into", "than", "then", "when", "were", "been", "being", "about", "which",
    "mean", "meant", "means", "explain", "define", "definition", "document",
}


def _terms(question: str) -> tuple[list[str], list[str]]:
    """Content unigrams + adjacent bigrams from the question."""
    words = re.findall(r"[a-z0-9]+", (question or "").lower())
    content = [w for w in words if len(w) >= 3 and w not in _STOP]
    uni = list(dict.fromkeys(content))
    bi = [f"{content[i]} {content[i+1]}" for i in range(len(content) - 1)]
    return uni, list(dict.fromkeys(bi))


# ── Cypher templates ─────────────────────────────────────────────────────────
# One (semantic, lexical) pair per scope. Semantic templates start from the
# vector index and constrain the yielded nodes; lexical templates start from
# the scope and score terms in-DB. Neither returns an embedding.

_RETURN = (
    "RETURN DISTINCT coalesce(node.id, node.lms_id + ':' + toString(node.idx)) AS id, "
    "node.text AS text, coalesce(src.title, src.name) AS title, "
    "labels(src)[0] AS source, {course} AS course_code, sim "
    "ORDER BY sim DESC LIMIT $k"
)

# Chunks hang off LMSResource in the Populi shape and off
# LMSResource/LMSAssignment in the D2L shape; courses reach resources via
# HAS_RESOURCE (Populi) or HAS_MODULE*→HAS_ITEM (D2L).
_COURSE_PATHS = (
    "(({c})-[:HAS_RESOURCE]->(src) "
    "OR ({c})-[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(src) "
    "OR ({c})-[:HAS_ASSIGNMENT]->(src))"
)

_KNN = ("CALL db.idx.vector.queryNodes('LMSChunk', 'embedding', $fetch, "
        "vecf32($qv)) YIELD node, score ")

_LEX_SCORE = (
    "WITH src, node WHERE node.text IS NOT NULL "
    "WITH src, node, toLower(node.text) AS lt "
    "WITH src, node, size([t IN $uni WHERE lt CONTAINS t]) AS u, "
    "     size([b IN $bi WHERE lt CONTAINS b]) AS b2 "
    "WITH src, node, u + 3 * b2 AS sim WHERE sim > 0 "
)

_ALL_COURSE_JOIN = (
    "OPTIONAL MATCH (c1:LMSCourse)-[:HAS_RESOURCE]->(src) "
    "OPTIONAL MATCH (c2:LMSCourse)-[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(src) "
    "OPTIONAL MATCH (c3:LMSCourse)-[:HAS_ASSIGNMENT]->(src) "
)

_TEMPLATES: dict[tuple[str, str], str] = {
    ("all", "semantic"):
        _KNN
        + "MATCH (src)-[:HAS_CHUNK]->(node) "
          "WHERE src:LMSResource OR src:LMSAssignment "
          "WITH DISTINCT src, node, 1 - score AS sim "
          "ORDER BY sim DESC LIMIT $k "
        + _ALL_COURSE_JOIN
        + _RETURN.format(course="coalesce(c1.code, c2.code, c3.code)"),
    ("all", "lexical"):
        "MATCH (src)-[:HAS_CHUNK]->(node:LMSChunk) "
        "WHERE src:LMSResource OR src:LMSAssignment "
        + _LEX_SCORE
        + "WITH src, node, sim ORDER BY sim DESC LIMIT $k "
        + _ALL_COURSE_JOIN
        + _RETURN.format(course="coalesce(c1.code, c2.code, c3.code)"),

    ("course", "semantic"):
        _KNN
        + "MATCH (c:LMSCourse {lms_id: $cid}) "
          "MATCH (src)-[:HAS_CHUNK]->(node) "
          "WHERE " + _COURSE_PATHS.format(c="c") + " "
          "WITH src, node, c, 1 - score AS sim "
        + _RETURN.format(course="c.code"),
    ("course", "lexical"):
        "MATCH (c:LMSCourse {lms_id: $cid}) "
        "MATCH (src)-[:HAS_CHUNK]->(node:LMSChunk) "
        "WHERE " + _COURSE_PATHS.format(c="c") + " "
        + _LEX_SCORE.replace("WITH src, node", "WITH src, node, c")
        + _RETURN.format(course="c.code"),

    # Assignment scope mirrors lms.py::_candidate_chunks — the assignment's
    # own chunks plus same-course materials linked by a shared concept.
    ("assignment", "semantic"):
        _KNN
        + "MATCH (a:LMSAssignment {lms_id: $aid}) "
          "OPTIONAL MATCH (co:LMSCourse) WHERE co.lms_id = a.course_lms_id "
          "WITH node, score, a, co "
          "MATCH (src)-[:HAS_CHUNK]->(node) "
          "WHERE src = a OR ((src:LMSResource OR src:LMSAssignment) "
          "  AND src <> a "
          "  AND (a)-[:MENTIONS]->(:LMSConcept)<-[:MENTIONS]-(src) "
          "  AND co IS NOT NULL AND " + _COURSE_PATHS.format(c="co") + ") "
          "WITH src, node, 1 - score AS sim "
        + _RETURN.format(course="null"),
    ("assignment", "lexical"):
        "MATCH (a:LMSAssignment {lms_id: $aid}) "
        "OPTIONAL MATCH (co:LMSCourse) WHERE co.lms_id = a.course_lms_id "
        "WITH a, co "
        "MATCH (src)-[:HAS_CHUNK]->(node:LMSChunk) "
        "WHERE src = a OR ((src:LMSResource OR src:LMSAssignment) "
        "  AND src <> a "
        "  AND (a)-[:MENTIONS]->(:LMSConcept)<-[:MENTIONS]-(src) "
        "  AND co IS NOT NULL AND " + _COURSE_PATHS.format(c="co") + ") "
        + _LEX_SCORE
        + _RETURN.format(course="null"),

    # Single-resource scope (syllabus chat): the resource is addressed by
    # resource_id/id on LMSResource or lms_id on LMSAssignment.
    ("resource", "semantic"):
        _KNN
        + "MATCH (src)-[:HAS_CHUNK]->(node) "
          "WHERE (src:LMSResource AND coalesce(src.resource_id, src.id, src.lms_id) = $rid) "
          "   OR (src:LMSAssignment AND src.lms_id = $rid) "
          "WITH src, node, 1 - score AS sim "
        + _RETURN.format(course="null"),
    ("resource", "lexical"):
        "MATCH (src)-[:HAS_CHUNK]->(node:LMSChunk) "
        "WHERE (src:LMSResource AND coalesce(src.resource_id, src.id, src.lms_id) = $rid) "
        "   OR (src:LMSAssignment AND src.lms_id = $rid) "
        + _LEX_SCORE
        + _RETURN.format(course="null"),

    # Concept scope (concept chat): chunks of materials that MENTION the
    # concept. $email keeps the belt-and-suspenders student filter used by
    # the query this replaces; per-student graphs make it redundant but
    # harmless.
    ("concept", "semantic"):
        _KNN
        + "MATCH (src)-[:MENTIONS]->(kc:LMSConcept {name_key: $nk}) "
          "MATCH (src)-[:HAS_CHUNK]->(node) "
          "WHERE (src:LMSResource OR src:LMSAssignment) "
          "  AND ($email IS NULL OR kc.student_email = $email) "
          "WITH DISTINCT src, node, 1 - score AS sim "
        + _RETURN.format(course="null"),
    ("concept", "lexical"):
        "MATCH (src)-[:MENTIONS]->(kc:LMSConcept {name_key: $nk}) "
        "MATCH (src)-[:HAS_CHUNK]->(node:LMSChunk) "
        "WHERE (src:LMSResource OR src:LMSAssignment) "
        "  AND ($email IS NULL OR kc.student_email = $email) "
        "WITH DISTINCT src, node "
        + _LEX_SCORE
        + _RETURN.format(course="null"),
}


def _pick_scope(course_lms_id, assignment_lms_id, resource_id,
                concept_name_key, student_email) -> tuple[str, dict]:
    if assignment_lms_id:
        return "assignment", {"aid": assignment_lms_id}
    if resource_id:
        return "resource", {"rid": resource_id}
    if concept_name_key:
        return "concept", {"nk": concept_name_key, "email": student_email}
    if course_lms_id:
        return "course", {"cid": course_lms_id}
    return "all", {}


async def _query_vec(query_text: str) -> Optional[list[float]]:
    """4096-d query embedding IF the local embedder is resident.

    Never swaps the GPU — chat-path latency budget is milliseconds, a
    swap is ~90 s. Callers that want to force the swap (doc chat's
    "deep" mode) do it themselves before calling retrieve()."""
    try:
        from app.populi.embed_materials import embed_texts, embedder_ready
        if not await embedder_ready():
            return None
        return (await embed_texts([query_text], is_query=True))[0]
    except Exception as e:
        logger.debug("knn query embed unavailable: %s", e)
        return None


def _rows(result) -> list[dict]:
    out = []
    for id_, text, title, source, code, sim in result.result_set:
        out.append({
            "id": id_, "text": text or "", "title": title or "",
            "source": source or "", "course_code": code,
            "score": float(sim if sim is not None else 0.0),
        })
    return out


async def retrieve(
    graph,
    *,
    query_text: str,
    k: int = 8,
    query_vec: Optional[list[float]] = None,
    fetch: Optional[int] = None,
    course_lms_id: Optional[str] = None,
    assignment_lms_id: Optional[str] = None,
    resource_id: Optional[str] = None,
    concept_name_key: Optional[str] = None,
    student_email: Optional[str] = None,
) -> tuple[list[dict], str]:
    """Top-k chunks for `query_text` within one scope (see module doc).

    Scope precedence when several are passed: assignment > resource >
    concept > course > all. Returns ([], 'none') rather than raising —
    every caller has a no-context branch already."""
    scope, params = _pick_scope(course_lms_id, assignment_lms_id,
                                resource_id, concept_name_key, student_email)

    qv = query_vec if query_vec is not None else await _query_vec(query_text)
    if qv is not None:
        try:
            res = graph.query(_TEMPLATES[(scope, "semantic")], {
                **params, "qv": list(qv), "k": int(k),
                "fetch": int(fetch or max(64, k * 8)),
            })
            rows = _rows(res)
            if rows:
                return rows, "semantic"
        except Exception as e:
            logger.warning("knn semantic retrieve failed (%s scope): %s", scope, e)

    uni, bi = _terms(query_text)
    if uni:
        try:
            res = graph.query(_TEMPLATES[(scope, "lexical")], {
                **params, "uni": uni, "bi": bi, "k": int(k),
            })
            rows = _rows(res)
            if rows:
                return rows, "lexical"
        except Exception as e:
            logger.warning("knn lexical retrieve failed (%s scope): %s", scope, e)

    return [], "none"
