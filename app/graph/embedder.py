"""Embedding service — Voyage AI cloud (voyage-3-large @ 2048d).

Moved off the local GPU on 2026-05-28 to free the 4090 for the LLM.
The trade-off was conscious: cloud round-trip (~50 ms) instead of
local GPU (~50 ms also), in exchange for (a) no 16 GiB embedder
hogging VRAM, (b) no 2-minute cold-load on container start, (c) the
ability to run Qwen3-30B-A3B-AWQ as the actual chat brain.

Voyage `input_type` matters: pass "query" when embedding a user's
search question, "document" when embedding chunks that get stored.
Same model, different normalisation under the hood — improves
retrieval ~3-5 points NDCG over using one type for both.

Cross-system note: hivemind chat persistence and incose-ontology are
still on Qwen3-Embedding-8B / 4096d. Dio's vectors no longer share
that space. If cross-system search becomes a real workload, those
will need migrating too.
"""

import logging
import os
import time

import httpx

logger = logging.getLogger(__name__)

VOYAGE_API_URL = os.environ.get("VOYAGE_API_URL",
                                "https://api.voyageai.com/v1/embeddings")
MODEL_NAME = os.environ.get("DIO_EMBED_MODEL", "voyage-3-large")
VECTOR_DIMENSIONS = int(os.environ.get("DIO_EMBED_DIM", "2048"))
BATCH_SIZE = int(os.environ.get("DIO_EMBED_BATCH", "128"))  # Voyage hard cap
TIMEOUT = float(os.environ.get("DIO_EMBED_TIMEOUT", "30"))
RETRIES = int(os.environ.get("DIO_EMBED_RETRIES", "3"))


class EmbedError(RuntimeError):
    pass


def _api_key() -> str:
    k = os.environ.get("VOYAGE_API_KEY", "").strip()
    if not k:
        raise EmbedError("VOYAGE_API_KEY env var is empty or missing")
    return k


def _post(texts: list[str], input_type: str) -> list[list[float]]:
    payload = {
        "model": MODEL_NAME,
        "input": texts,
        "input_type": input_type,
        "output_dimension": VECTOR_DIMENSIONS,
    }
    headers = {
        "Authorization": f"Bearer {_api_key()}",
        "Content-Type": "application/json",
    }
    last_err: Exception | None = None
    for attempt in range(RETRIES + 1):
        try:
            with httpx.Client(timeout=TIMEOUT) as c:
                r = c.post(VOYAGE_API_URL, json=payload, headers=headers)
            if r.status_code == 429 or r.status_code >= 500:
                raise httpx.HTTPStatusError(
                    f"transient {r.status_code}", request=r.request, response=r)
            if r.status_code >= 400:
                # 4xx other than 429 = payload bug, surface immediately.
                raise EmbedError(
                    f"voyage {r.status_code}: {r.text[:300]}")
            data = r.json()
            vecs = [d["embedding"] for d in data["data"]]
            if vecs and len(vecs[0]) != VECTOR_DIMENSIONS:
                raise EmbedError(
                    f"voyage returned dim {len(vecs[0])}, expected {VECTOR_DIMENSIONS}")
            return vecs
        except (httpx.HTTPStatusError, httpx.ConnectError,
                httpx.ReadTimeout, httpx.RemoteProtocolError) as e:
            last_err = e
            if attempt < RETRIES:
                wait = 0.5 * (2 ** attempt)
                logger.warning("voyage embed retry %d/%d after %s",
                               attempt + 1, RETRIES, type(e).__name__)
                time.sleep(wait)
                continue
            break
    raise EmbedError(f"voyage embed failed after {RETRIES} retries: {last_err}")


def embed_text(text: str, *, input_type: str = "document") -> list[float]:
    """Embed a single string. Pass input_type='query' for user search queries."""
    if not (text or "").strip():
        # Empty input — return a zero vector rather than error, to keep
        # the call sites that embed sparse metadata simple.
        return [0.0] * VECTOR_DIMENSIONS
    return _post([text], input_type)[0]


def embed_texts(texts: list[str], *,
                input_type: str = "document") -> list[list[float]]:
    """Batched embed. Auto-chunks to BATCH_SIZE so callers don't have to."""
    out: list[list[float]] = []
    cleaned = [t if (t or "").strip() else " " for t in texts]
    for i in range(0, len(cleaned), BATCH_SIZE):
        out.extend(_post(cleaned[i : i + BATCH_SIZE], input_type))
    return out


def get_model():  # noqa: D401 — kept for backwards compat with lifespan warmup
    """No-op for Voyage (no local model to load). Returns model name."""
    return MODEL_NAME


def embed_email(subject: str, from_addr: str | None,
                snippet: str | None) -> list[float]:
    parts = []
    if subject:
        parts.append(f"Subject: {subject}")
    if from_addr:
        parts.append(f"From: {from_addr}")
    if snippet:
        parts.append(snippet[:500])
    return embed_text(" | ".join(parts) if parts else "empty",
                      input_type="document")


def embed_calendar_event(title: str, location: str | None) -> list[float]:
    parts = [title]
    if location:
        parts.append(f"Location: {location}")
    return embed_text(" | ".join(parts), input_type="document")
