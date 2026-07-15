"""Client for the host GPU swap-on-demand service (:8098).

Single 4090 → the chat LLM and the 4096-d embedder can't co-reside, so we
swap the card between them on demand. This asks the host service to make the
GPU resident in a given mode before we use it. A swap blocks ~40-90s (the
host stops the resident model, serves the requested one, waits until ready);
idempotent when already in that mode.

Fail-open-to-degraded, never fabricate: if the service is unreachable,
``ensure_mode`` returns ``{ok:False}`` and callers fall back (keyword
retrieval / honest 'model unavailable') rather than pretending.
"""
from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

SWAP_URL = os.environ.get("GPU_SWAP_URL", "http://host.docker.internal:8098")
SWAP_TIMEOUT = float(os.environ.get("GPU_SWAP_TIMEOUT", "240"))


async def ensure_mode(mode: str) -> dict:
    """Ensure the GPU is serving ``mode`` ('embed' | 'chat'). Returns
    ``{ok, ready, swapped, ...}``; ``{ok:False}`` if the service is down."""
    try:
        async with httpx.AsyncClient(timeout=SWAP_TIMEOUT) as c:
            r = await c.post(f"{SWAP_URL}/ensure", json={"mode": mode})
            data = r.json()
            if data.get("swapped"):
                logger.info("[gpu-swap] swapped card to %s (ready=%s)", mode, data.get("ready"))
            return data
    except Exception as e:
        logger.warning("[gpu-swap] ensure(%s) failed: %s", mode, e)
        return {"ok": False, "mode": mode, "ready": False, "error": str(e)[:150]}


async def resident() -> str:
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            return (await c.get(f"{SWAP_URL}/status")).json().get("resident", "unknown")
    except Exception:
        return "unknown"
