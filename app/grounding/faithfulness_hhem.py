"""HHEM-2.1-open faithfulness gate — a ~110M cross-encoder that scores how well an
answer is supported by its retrieved context (1.0 = fully grounded, 0.0 = hallucinated).

Why this exists: the deep-research pass found that judging faithfulness is NOT
size-bound — a tiny specialised model matches GPT-4o-class detectors — even though
*generating* faithfulness is. So we layer this cheap, independent check on top of the
Coach's LLM self-judge to catch grounded-hallucinations the generator misses.

Scoring is delegated to the shared `hhem-gate` GPU service (HHEM_URL, default
http://hhem-gate:8012) — one CUDA resident for all apps on the box, because the
card can't fit a per-process copy beside vLLM, and CPU torch inference is banned
outright (HARD RULE: the windowed scorer's dozens of forward passes per answer
saturated every host core when it ran in-process on CPU). The windowing logic
lives here; the service just scores (premise, hypothesis) pairs.

FAIL-OPEN: the service being down or erroring returns None so the existing LLM
judge stays the sole gate. It only ever makes the gate *stricter*, never blocks
on its own failure. After a failure the gate stays quiet for a cooldown instead
of hammering a dead service on every answer.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import urllib.request

from app.config import settings

logger = logging.getLogger(__name__)

_HHEM_URL = os.environ.get("HHEM_URL", "http://hhem-gate:8012")
_TIMEOUT_S = 20
_FAIL_COOLDOWN_S = 60
_last_failure = 0.0


def _score_pairs(pairs: list[tuple[str, str]]) -> list[float]:
    """POST pairs to the shared scorer; raises on any transport/service error."""
    req = urllib.request.Request(
        _HHEM_URL.rstrip("/") + "/score",
        data=json.dumps({"pairs": pairs}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
        return [float(s) for s in json.loads(resp.read())["scores"]]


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


def _score_windowed(context: str, answer: str) -> float:
    import re as _re
    wins = _windows(context)
    sents = [x.strip() for x in _re.split(r"(?<=[.!?])\s+", answer) if len(x.strip()) > 25]
    if not wins or not sents:
        return _score_pairs([(context, answer)])[0]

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
        scores = _score_pairs([(w, sent) for w in ranked])
        per_sent.append(max(scores))
    return float(sum(per_sent) / len(per_sent))


async def score_faithfulness(context: str, answer: str) -> float | None:
    """Consistency of ``answer`` given ``context`` in [0,1], or None if the gate is
    disabled / not applicable / errored (fail-open — caller keeps the LLM verdict)."""
    global _last_failure
    if not settings.hhem_gate_enabled:
        logger.info("[hhem] skip: gate disabled")
        return None
    context = (context or "").strip()
    answer = (answer or "").strip()
    if len(answer) < 20 or not context:        # too little to judge meaningfully
        logger.info("[hhem] skip: too little to judge (ans=%d ctx=%d)", len(answer), len(context))
        return None
    if time.monotonic() - _last_failure < _FAIL_COOLDOWN_S:
        logger.info("[hhem] skip: scorer in failure cooldown")
        return None
    try:
        return await asyncio.to_thread(_score_windowed, context[:24000], answer[:4000])
    except Exception as e:
        _last_failure = time.monotonic()
        logger.warning("[hhem] scoring failed (fail-open, %ds cooldown): %s",
                       _FAIL_COOLDOWN_S, e)
        return None
