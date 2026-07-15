"""HHEM-2.1-open faithfulness gate — a ~110M cross-encoder that scores how well an
answer is supported by its retrieved context (1.0 = fully grounded, 0.0 = hallucinated).

Why this exists: the deep-research pass found that judging faithfulness is NOT
size-bound — a tiny specialised model matches GPT-4o-class detectors — even though
*generating* faithfulness is. So we layer this cheap, independent check on top of the
Coach's LLM self-judge to catch grounded-hallucinations the generator misses.

Runs on CPU (~84ms/call, forced off the GPU which the generation model fills), loads
once, and is FAIL-OPEN: any error returns None so the existing LLM judge stays the
sole gate. It only ever makes the gate *stricter*, never blocks on its own failure.
"""
from __future__ import annotations

import asyncio
import logging

from app.config import settings

logger = logging.getLogger(__name__)

_MODEL = None
_LOCK = asyncio.Lock()
_LOAD_FAILED = False


def _load_sync():
    from transformers import AutoModelForSequenceClassification
    m = AutoModelForSequenceClassification.from_pretrained(
        settings.hhem_model, trust_remote_code=True)
    m.eval()
    try:
        m.to("cpu")               # never touch the GPU (the generation model owns it)
    except Exception:
        pass
    return m


async def _ensure():
    global _MODEL, _LOAD_FAILED
    if _MODEL is not None or _LOAD_FAILED:
        return _MODEL
    async with _LOCK:
        if _MODEL is None and not _LOAD_FAILED:
            try:
                _MODEL = await asyncio.to_thread(_load_sync)
                logger.info("[hhem] faithfulness gate loaded (CPU, %s)", settings.hhem_model)
            except Exception as e:
                _LOAD_FAILED = True
                logger.warning("[hhem] load failed — gate disabled (fail-open): %s", e)
    return _MODEL


# HHEM-2.1's effective premise window is 512 tokens (~2000 chars). Feeding a
# 15k-char context truncates to garbage and scores ~0.03 for ANSWERS THAT ARE
# FAITHFUL — every long coach answer was being downgraded. Correct usage is
# pairwise: split the context into windows and the answer into sentences; a
# sentence is supported if ANY window entails it; the answer's score is the
# mean of its sentences' best scores.
_WIN = 1800          # chars per premise window (≈450 tokens, safe margin)
_OVERLAP = 300


def _windows(context: str) -> list[str]:
    out, i = [], 0
    while i < len(context):
        out.append(context[i:i + _WIN])
        i += _WIN - _OVERLAP
    return out[:24]   # cost ceiling: 24 windows × sentences


def _score_windowed(model, context: str, answer: str) -> float:
    import re as _re
    wins = _windows(context)
    sents = [x.strip() for x in _re.split(r"(?<=[.!?])\s+", answer) if len(x.strip()) > 25]
    if not wins or not sents:
        return _score_sync(model, context, answer)
    def _overlap(win: str, sent: str) -> int:
        sw = set(w for w in sent.lower().split() if len(w) > 3)
        lw = win.lower()
        return sum(1 for w in sw if w in lw)

    per_sent = []
    for sent in sents[:12]:
        # cheap lexical prefilter: entail only against the 6 most relevant
        # windows — 4× fewer pairs, same verdicts (a supporting premise
        # shares vocabulary with the sentence it supports)
        ranked = sorted(wins, key=lambda w: _overlap(w, sent), reverse=True)[:6]
        scores = model.predict([(w, sent) for w in ranked])
        per_sent.append(float(max(scores)))
    return float(sum(per_sent) / len(per_sent))


def _score_sync(model, context: str, answer: str) -> float:
    import torch
    with torch.no_grad():
        scores = model.predict([(context, answer)])
    return float(scores[0])


async def score_faithfulness(context: str, answer: str) -> float | None:
    """Consistency of ``answer`` given ``context`` in [0,1], or None if the gate is
    disabled / not applicable / errored (fail-open — caller keeps the LLM verdict)."""
    if not settings.hhem_gate_enabled:
        logger.info("[hhem] skip: gate disabled")
        return None
    context = (context or "").strip()
    answer = (answer or "").strip()
    if len(answer) < 20 or not context:        # too little to judge meaningfully
        logger.info("[hhem] skip: too little to judge (ans=%d ctx=%d)", len(answer), len(context))
        return None
    model = await _ensure()
    if model is None:
        logger.info("[hhem] skip: model unavailable (load_failed=%s)", _LOAD_FAILED)
        return None
    try:
        return await asyncio.to_thread(_score_windowed, model, context[:24000], answer[:4000])
    except Exception as e:
        logger.warning("[hhem] scoring failed (fail-open): %s", e)
        return None
