"""Patristic contextualisation — the shared-corpus overlay for ALL generation.

HARD RULE (Travis, 2026-07-07): ``patristic_data`` shall ALWAYS be included in
all LLM-generated content as contextualised data. This module is the single
choke point that enforces it: every generation path calls
``patristic_overlay(query)`` and folds the returned block into its prompt, so
the Fathers are present in the model's context whether the surface is the paper
writer, doc-chat, insights, or anything added later.

It is *contextualising* data, not the primary source: passages are labelled and
carry their exact citation, so the model may draw on and cite them, but never
fabricate them. Always-available (keyword); upgrades to 4096-d semantic ranking
automatically whenever the 8B embedder is resident.
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)


def patristics_enabled() -> bool:
    """Secular deployments (e.g. NYU) set PATRISTICS_ENABLED=0 to switch off the
    Church-Fathers overlay entirely, so the assistant stays agnostic to the
    material. Defaults on to preserve the confessional (Apostles) behaviour."""
    return os.environ.get("PATRISTICS_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")

# Section header the model sees — makes clear these are shared reference sources
# to weave in and cite, distinct from (and never overriding) the primary material.
HEADER = (
    "SHARED PATRISTICS CONTEXT (the Church Fathers — always available to enrich "
    "and connect the material; cite any you use with the exact label shown, and "
    "NEVER invent a Father, work, or quotation):"
)


async def patristic_passages(query: str, k: int = 4) -> list[dict]:
    """Top patristic passages for a query. Semantic when the embedder is
    resident, else keyword — same shape either way. Never raises: on any failure
    it returns [] so generation still proceeds (the overlay is additive)."""
    try:
        from app.patristics.schema import semantic_search
        return await semantic_search(query, k=k)
    except Exception as e:
        logger.warning("[patristic overlay] retrieval failed: %s", e)
        return []


def format_block(passages: list[dict]) -> str:
    """Render passages as a labelled, citation-carrying context block."""
    if not passages:
        return ""
    from app.homework.paper_grounding import cite_label
    lines = [HEADER]
    for p in passages:
        lines.append(f"\n(cite in text as: {cite_label(p)})\n{(p.get('text') or '').strip()}")
    return "\n".join(lines)


async def patristic_overlay(query: str, k: int = 4) -> tuple[str, list[dict]]:
    """Return ``(context_block, passages)`` for a generation prompt. The block
    is '' when nothing relevant is found (e.g. corpus empty) — callers append it
    unconditionally; an empty string is a harmless no-op."""
    if not patristics_enabled():
        return "", []
    passages = await patristic_passages(query, k=k)
    return format_block(passages), passages
