"""Patristic grounding + faithfulness gate for the Study Coach.

The Coach is the flagship formation surface, so it must honour two rules the
older ``app/api/coach.py`` endpoints predated:

  * **HARD RULE** — ``patristic_data`` grounds ALL LLM-generated content
    ([[project_apostles_patristic_data]]). Every Coach answer is generated with
    the shared Fathers corpus folded into context via ``patristic_overlay`` and
    may cite it (contextualising, never primary — never fabricated).
  * **The patristic-lens contract** (``docs/engineering/patristic_lens_graph_nodes.md``):
    N9 faithfulness, N12 real abstention, N14 citation. When nothing grounds a
    question the Coach *abstains* instead of "explaining from first principles";
    after generation an LLM-judge verifies the answer's claims are supported by
    the retrieved context, and unsupported answers are downgraded — never
    committed as-is.

This module is deliberately transport-thin (assemble context / judge / label);
the retrieval + generation still live in the endpoint so this can later be
lifted into the 16-node lens LangGraph without a rewrite.
"""
from __future__ import annotations

import logging

from app.patristics.context import patristic_overlay
from app.qwen import chat_json, QwenError

logger = logging.getLogger(__name__)

PATRISTIC_K = 4


async def patristic_grounding(question: str, k: int = PATRISTIC_K) -> tuple[str, list[dict]]:
    """Return ``(context_block, passages)`` from the shared Fathers corpus for a
    Coach question. Additive + fails-open (empty block) — enforces the HARD RULE
    that the corpus is always in context, while the abstention decision (below)
    is made on the *combined* grounding, not this alone."""
    return await patristic_overlay(question, k=k)


def patristic_citations(passages: list[dict]) -> list[dict]:
    """Turn overlay passages into Coach citation dicts (same envelope the UI
    already renders for student-material citations, tagged source='patristic')."""
    from app.homework.paper_grounding import cite_label
    out: list[dict] = []
    for p in passages:
        out.append({
            "chunk_id": p.get("ref") or "",
            "material_title": cite_label(p),
            "source": "patristic",
            "score": round(float(p.get("score") or 0.0), 4),
            "preview": (p.get("text") or "")[:200],
        })
    return out


async def judge_faithfulness(answer: str, context_block: str) -> dict:
    """N9 faithfulness gate — an LLM-judge (NOT embedding-consistency, which
    reverses across backbones — see [[project-apostles-patristic-taxonomy]]).

    Returns ``{'verdict': 'faithful'|'unfaithful'|'unverified', 'unsupported':
    [str], 'reason': str}``:
      * ``faithful``   — every claim is supported by the context.
      * ``unfaithful`` — at least one claim is unsupported/contradicted (listed).
      * ``unverified`` — the judge itself failed (malformed/outage). We do NOT
        silently pass this off as faithful: the caller surfaces it honestly.
    """
    ans = (answer or "").strip()
    if not ans:
        return {"verdict": "unfaithful", "unsupported": [], "reason": "empty answer"}

    system = (
        "You are a strict faithfulness judge for a theology study coach. You are "
        "given CONTEXT (course materials + patristic passages) and an ANSWER. "
        "Decide whether EVERY substantive claim in the ANSWER is supported by the "
        "CONTEXT. A claim is unsupported if the context neither states nor "
        "clearly entails it — do not credit outside knowledge. General framing/"
        "encouragement is fine; doctrinal, historical, and factual claims must be "
        "grounded. Output ONLY strict JSON, no prose, no fences: "
        '{"faithful": true|false, "unsupported": ["<short quote or paraphrase>", ...]}'
    )
    user = (
        f"CONTEXT:\n---\n{context_block or '(no context was retrieved)'}\n---\n\n"
        f"ANSWER:\n---\n{ans}\n---\n\n"
        'Return ONLY: {"faithful": ..., "unsupported": [...]}'
    )
    try:
        v = await chat_json(
            [{"role": "system", "content": system},
             {"role": "user", "content": user}],
            max_tokens=500, temperature=0.0,
        )
    except QwenError as e:
        logger.warning("[coach faithfulness] judge unavailable: %s", e)
        return {"verdict": "unverified", "unsupported": [], "reason": f"judge unavailable: {e}"}

    if not isinstance(v, dict) or "faithful" not in v:
        logger.warning("[coach faithfulness] malformed judge output: %r", v)
        return {"verdict": "unverified", "unsupported": [], "reason": "malformed judge output"}

    unsupported = [str(x).strip() for x in (v.get("unsupported") or []) if str(x).strip()][:8]
    faithful = bool(v.get("faithful")) and not unsupported
    return {
        "verdict": "faithful" if faithful else "unfaithful",
        "unsupported": [] if faithful else unsupported,
        "reason": "",
    }
