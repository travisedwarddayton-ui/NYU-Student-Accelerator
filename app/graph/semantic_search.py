"""Unified semantic retrieval across every text-bearing node type.

The v5 chat agents (today / course / concept / syllabus) used to
cosine-search ONLY LMSChunk embeddings. That leaves announcements,
discussions, and assignment descriptions invisible to retrieval — the
graph has them, the chat just never finds them.

This helper pools every embedded node type and returns a single
ranked list with mixed kinds. Each chat endpoint passes its own scope
filter (per course, per concept, all-graph) so the same retrieval
logic powers every agent.

Filtering by `embedding_model = MODEL_NAME` is important during model
upgrades: nodes still carrying old-dim embeddings (e.g. 384-dim MiniLM
when the current model is 4096-dim Qwen3-Embedding) are excluded —
otherwise cosine over mismatched dims silently returns zeros.
"""

from __future__ import annotations

import logging
import math
from typing import Iterable, Optional

from app.graph.embedder import MODEL_NAME

logger = logging.getLogger(__name__)


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _fetch_kind(
    graph,
    *,
    label: str,
    text_expr: str,
    title_expr: str,
    key_expr: str,
    where_clauses: list[str],
    params: dict,
    limit: int,
) -> list[dict]:
    where_clauses = list(where_clauses) + [
        "n.embedding IS NOT NULL",
        "n.embedding_model = $emb_model",
    ]
    where = " AND ".join(where_clauses) if where_clauses else "true"
    cypher = (
        f"MATCH (n:{label}) WHERE {where} "
        f"RETURN {key_expr} AS k, {text_expr} AS t, {title_expr} AS title, "
        f"       n.embedding AS emb "
        f"LIMIT $lim"
    )
    rows: list[dict] = []
    try:
        res = graph.query(cypher, {**params, "emb_model": MODEL_NAME, "lim": limit})
        for row in res.result_set:
            k, t, title, emb = row
            if not emb:
                continue
            rows.append({
                "kind": label,
                "key": k,
                "text": t or "",
                "title": title or "",
                "embedding": emb,
            })
    except Exception as e:
        logger.debug("semantic_search.%s fetch failed: %s", label, e)
    return rows


def search(
    graph,
    *,
    question_vec: list[float],
    top_k: int = 8,
    course_lms_ids: Optional[list[str]] = None,
    concept_name_key: Optional[str] = None,
    resource_id: Optional[str] = None,
    candidate_cap_per_kind: int = 600,
) -> list[dict]:
    """Pool chunks + announcements + discussions + assignments matching
    the scope filter, cosine-rank against `question_vec`, return top_k.

    Scope filters (any combination):
      • course_lms_ids — restrict to nodes attached to these courses
      • concept_name_key — restrict via MENTIONS edge (chunks only)
      • resource_id — restrict to one LMSResource (chunks only)

    Each returned candidate has: {kind, key, text, title, score}.
    """
    candidates: list[dict] = []

    # Build common scope clauses + params
    where_clauses: list[str] = []
    params: dict = {}

    # Per-kind text/title/key/where overrides because every label has
    # a different shape.
    if concept_name_key:
        # CHUNKS only — concept scope is defined by MENTIONS edges on
        # resources. We embed the constraint in a different MATCH clause
        # rather than a WHERE. Build cypher inline for this case.
        try:
            cypher = (
                "MATCH (r:LMSResource)-[:MENTIONS]->(:LMSConcept {name_key: $nk}) "
                "MATCH (r)-[:HAS_CHUNK]->(n:LMSChunk) "
                "WHERE n.embedding IS NOT NULL AND n.embedding_model = $emb_model "
                "RETURN n.id AS k, n.text AS t, r.title AS title, n.embedding AS emb "
                f"LIMIT {candidate_cap_per_kind}"
            )
            res = graph.query(cypher, {"nk": concept_name_key,
                                       "emb_model": MODEL_NAME})
            for row in res.result_set:
                k, t, title, emb = row
                if not emb:
                    continue
                candidates.append({
                    "kind": "LMSChunk", "key": k, "text": t or "",
                    "title": title or "", "embedding": emb,
                })
        except Exception as e:
            logger.debug("semantic_search concept-chunks failed: %s", e)
    elif resource_id:
        # SINGLE-resource scope (used by syllabus chat).
        try:
            cypher = (
                "MATCH (r:LMSResource)-[:HAS_CHUNK]->(n:LMSChunk) "
                "WHERE coalesce(r.resource_id, r.id) = $rid "
                "  AND n.embedding IS NOT NULL "
                "  AND n.embedding_model = $emb_model "
                "RETURN n.id AS k, n.text AS t, r.title AS title, n.embedding AS emb "
                f"LIMIT {candidate_cap_per_kind}"
            )
            res = graph.query(cypher, {"rid": resource_id,
                                       "emb_model": MODEL_NAME})
            for row in res.result_set:
                k, t, title, emb = row
                if not emb:
                    continue
                candidates.append({
                    "kind": "LMSChunk", "key": k, "text": t or "",
                    "title": title or "", "embedding": emb,
                })
        except Exception as e:
            logger.debug("semantic_search resource-chunks failed: %s", e)
    else:
        # GENERIC scope (course-wide or all-graph). Pool every kind.
        if course_lms_ids:
            chunk_cypher = (
                "MATCH (c:LMSCourse)-[:HAS_MODULE]->(:LMSModule)"
                "      -[:HAS_ITEM]->(r:LMSResource)-[:HAS_CHUNK]->(n:LMSChunk) "
                "WHERE c.lms_id IN $cids "
                "  AND n.embedding IS NOT NULL "
                "  AND n.embedding_model = $emb_model "
                "RETURN n.id AS k, n.text AS t, r.title AS title, n.embedding AS emb "
                f"LIMIT {candidate_cap_per_kind}"
            )
        else:
            chunk_cypher = (
                "MATCH (r:LMSResource)-[:HAS_CHUNK]->(n:LMSChunk) "
                "WHERE n.embedding IS NOT NULL "
                "  AND n.embedding_model = $emb_model "
                "RETURN n.id AS k, n.text AS t, r.title AS title, n.embedding AS emb "
                f"LIMIT {candidate_cap_per_kind}"
            )
        try:
            res = graph.query(chunk_cypher,
                              {"cids": course_lms_ids or [],
                               "emb_model": MODEL_NAME})
            for row in res.result_set:
                k, t, title, emb = row
                if not emb:
                    continue
                candidates.append({
                    "kind": "LMSChunk", "key": k, "text": t or "",
                    "title": title or "", "embedding": emb,
                })
        except Exception as e:
            logger.debug("semantic_search chunks failed: %s", e)

        # Announcements
        if course_lms_ids:
            ann_w = ["c.lms_id IN $cids"]
            ann_params = {"cids": course_lms_ids}
        else:
            ann_w = []
            ann_params = {}
        try:
            ann_cypher = (
                "MATCH (c:LMSCourse)-[:HAS_ANNOUNCEMENT]->(n:LMSAnnouncement) "
                + ("WHERE " + " AND ".join(ann_w) + " AND " if ann_w else "WHERE ")
                + "n.embedding IS NOT NULL AND n.embedding_model = $emb_model "
                "RETURN n.lms_id AS k, "
                "       coalesce(n.title, '') + ' | ' + coalesce(n.body, '') AS t, "
                "       n.title AS title, n.embedding AS emb "
                f"LIMIT {candidate_cap_per_kind}"
            )
            res = graph.query(ann_cypher, {**ann_params, "emb_model": MODEL_NAME})
            for row in res.result_set:
                k, t, title, emb = row
                if not emb:
                    continue
                candidates.append({
                    "kind": "LMSAnnouncement", "key": k,
                    "text": t or "", "title": title or "",
                    "embedding": emb,
                })
        except Exception as e:
            logger.debug("semantic_search announcements failed: %s", e)

        # Discussions
        try:
            d_cypher = (
                "MATCH (c:LMSCourse)-[:HAS_DISCUSSION]->(n:LMSDiscussion) "
                + ("WHERE " + " AND ".join(ann_w) + " AND " if ann_w else "WHERE ")
                + "n.embedding IS NOT NULL AND n.embedding_model = $emb_model "
                "RETURN n.lms_id AS k, "
                "       coalesce(n.title, '') + ' | ' + coalesce(n.body, '') AS t, "
                "       n.title AS title, n.embedding AS emb "
                f"LIMIT {candidate_cap_per_kind}"
            )
            res = graph.query(d_cypher, {**ann_params, "emb_model": MODEL_NAME})
            for row in res.result_set:
                k, t, title, emb = row
                if not emb:
                    continue
                candidates.append({
                    "kind": "LMSDiscussion", "key": k,
                    "text": t or "", "title": title or "",
                    "embedding": emb,
                })
        except Exception as e:
            logger.debug("semantic_search discussions failed: %s", e)

        # Assignments (with embedding)
        try:
            asg_cypher = (
                "MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(n:LMSAssignment) "
                + ("WHERE " + " AND ".join(ann_w) + " AND " if ann_w else "WHERE ")
                + "n.embedding IS NOT NULL AND n.embedding_model = $emb_model "
                "RETURN n.lms_id AS k, "
                "       coalesce(n.title, '') + ' | ' + coalesce(n.description, '') + ' | ' + coalesce(n.body_plain, '') AS t, "
                "       n.title AS title, n.embedding AS emb "
                f"LIMIT {candidate_cap_per_kind}"
            )
            res = graph.query(asg_cypher, {**ann_params, "emb_model": MODEL_NAME})
            for row in res.result_set:
                k, t, title, emb = row
                if not emb:
                    continue
                candidates.append({
                    "kind": "LMSAssignment", "key": k,
                    "text": t or "", "title": title or "",
                    "embedding": emb,
                })
        except Exception as e:
            logger.debug("semantic_search assignments failed: %s", e)

    if not candidates:
        return []
    for c in candidates:
        c["score"] = _cosine(question_vec, c["embedding"])
    candidates.sort(key=lambda x: x["score"], reverse=True)
    return candidates[:top_k]
