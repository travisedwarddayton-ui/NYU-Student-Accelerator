"""Reranker — Voyage AI cloud (rerank-2.5).

Cross-encoder re-scoring of top-50 cosine candidates into final top-K.
This is the lever that makes the embedding-first architecture work:
the LLM gets the right chunks, so a small-to-medium LLM can answer
correctly without compensating for noisy retrieval.

Voyage rerank-2.5 is calibrated, multilingual, and handles label
queries ("email?", "office?") significantly better than dense-only
retrieval — the cross-encoder sees the query and document together
so even one-word queries get sensible scores.
"""

from __future__ import annotations

import logging
import os
import time

import httpx

logger = logging.getLogger(__name__)

VOYAGE_RERANK_URL = os.environ.get("VOYAGE_RERANK_URL",
                                   "https://api.voyageai.com/v1/rerank")
MODEL_NAME = os.environ.get("DIO_RERANK_MODEL", "rerank-2.5")
TIMEOUT = float(os.environ.get("DIO_RERANK_TIMEOUT", "30"))
RETRIES = int(os.environ.get("DIO_RERANK_RETRIES", "3"))


class RerankError(RuntimeError):
    pass


def _api_key() -> str:
    k = os.environ.get("VOYAGE_API_KEY", "").strip()
    if not k:
        raise RerankError("VOYAGE_API_KEY env var is empty or missing")
    return k


def warmup() -> None:
    """No-op — Voyage is cloud, nothing to load. Kept for lifespan compat."""
    return


def score(query: str, docs: list[str]) -> list[float]:
    """Return relevance scores in [0, 1] for each (query, doc) pair, in order."""
    if not docs:
        return []
    payload = {
        "model": MODEL_NAME,
        "query": query,
        "documents": docs,
        "return_documents": False,
    }
    headers = {
        "Authorization": f"Bearer {_api_key()}",
        "Content-Type": "application/json",
    }
    last_err: Exception | None = None
    for attempt in range(RETRIES + 1):
        try:
            with httpx.Client(timeout=TIMEOUT) as c:
                r = c.post(VOYAGE_RERANK_URL, json=payload, headers=headers)
            if r.status_code == 429 or r.status_code >= 500:
                raise httpx.HTTPStatusError(
                    f"transient {r.status_code}", request=r.request, response=r)
            if r.status_code >= 400:
                raise RerankError(
                    f"voyage rerank {r.status_code}: {r.text[:300]}")
            data = r.json()
            # Voyage returns results in score-desc order with an `index`
            # pointing back into the original list. Rebuild the original
            # order so callers can zip scores with their docs.
            results = data.get("data", [])
            scores = [0.0] * len(docs)
            for item in results:
                scores[int(item["index"])] = float(item["relevance_score"])
            return scores
        except (httpx.HTTPStatusError, httpx.ConnectError,
                httpx.ReadTimeout, httpx.RemoteProtocolError) as e:
            last_err = e
            if attempt < RETRIES:
                wait = 0.5 * (2 ** attempt)
                logger.warning("voyage rerank retry %d/%d after %s",
                               attempt + 1, RETRIES, type(e).__name__)
                time.sleep(wait)
                continue
            break
    raise RerankError(f"voyage rerank failed after {RETRIES} retries: {last_err}")


def rerank(query: str, docs: list[dict], text_key: str = "text",
           top_k: int | None = None) -> list[dict]:
    """Sort `docs` by reranker score (desc) and return top_k (or all).

    Each doc dict gains a `rerank_score` field. Original `score` (cosine)
    is preserved so callers can compare or weight."""
    if not docs:
        return []
    texts = [d.get(text_key, "") or "" for d in docs]
    s = score(query, texts)
    for d, sc in zip(docs, s):
        d["rerank_score"] = sc
    docs.sort(key=lambda d: d["rerank_score"], reverse=True)
    return docs[:top_k] if top_k else docs
