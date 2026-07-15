"""Cross-encoder reranker (BGE-Reranker-v2-m3, local, free).

A bi-encoder embedding model like all-MiniLM-L6-v2 retrieves chunks
*thematically* close to a query — it can't distinguish between "what's
the textbook for week 3?" and "what's *covered* in week 3?".  A
cross-encoder reads (query, document) pairs jointly and produces a
precise relevance score.  Use it as a precision filter on top of recall:
fetch N candidates by embedding, rerank them, keep top K.

We pick BAAI/bge-reranker-v2-m3 because:
  - Multilingual + strong English performance
  - 568MB, CPU-runnable, GPU-accelerated when available
  - Same sentence-transformers stack we already use for embeddings — no
    new dependency.

Lazy-loaded so first import doesn't pay the model download cost and so
processes that never rerank don't keep the model resident.

Concurrency: sentence-transformers CrossEncoder.predict is sync + heavy;
rerank() offloads to a threadpool so it can be awaited without blocking
the event loop.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from typing import Any, Sequence

logger = logging.getLogger(__name__)

RERANKER_MODEL = os.environ.get("RERANKER_MODEL", "BAAI/bge-reranker-v2-m3")
# Cap input lengths so a stray multi-page chunk doesn't blow tokenizer memory.
_MAX_DOC_CHARS = int(os.environ.get("RERANKER_MAX_DOC_CHARS", "1200"))


@lru_cache(maxsize=1)
def _get_model():
    from sentence_transformers import CrossEncoder
    logger.info("Loading cross-encoder reranker: %s", RERANKER_MODEL)
    return CrossEncoder(RERANKER_MODEL)


def _to_text(doc: dict[str, Any]) -> str:
    """Pick the most query-bearing text from a candidate dict.  Falls
    back through summary -> title.  Truncated to _MAX_DOC_CHARS."""
    for key in ("text", "summary", "title"):
        v = doc.get(key)
        if v:
            return str(v)[:_MAX_DOC_CHARS]
    return ""


def _rerank_sync(query: str, docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not docs:
        return []
    model = _get_model()
    pairs = [[query, _to_text(d) or "(empty)"] for d in docs]
    scores = model.predict(pairs)
    scored = [
        {**d, "rerank_score": float(scores[i])}
        for i, d in enumerate(docs)
    ]
    scored.sort(key=lambda x: x["rerank_score"], reverse=True)
    return scored


async def rerank(
    query: str, docs: Sequence[dict[str, Any]], *, top_k: int | None = None,
) -> list[dict[str, Any]]:
    """Async wrapper — offloads the cross-encoder call to a threadpool.

    docs: list of dicts with at least one of 'text' / 'summary' / 'title'.
    Returns the same dicts with `rerank_score` added, sorted high → low.
    Failure mode: logs + returns the docs unchanged (caller stays correct
    on degraded recall-only mode)."""
    import asyncio
    docs_list = list(docs)
    if not docs_list or not (query or "").strip():
        return docs_list[: top_k] if top_k else docs_list
    try:
        out = await asyncio.to_thread(_rerank_sync, query, docs_list)
    except Exception as e:
        logger.warning("[rerank] cross-encoder failed (%s) — returning original order", e)
        return docs_list[: top_k] if top_k else docs_list
    return out[: top_k] if top_k else out
