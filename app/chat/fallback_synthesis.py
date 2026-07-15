"""Chat fallback synthesis — replaces hardcoded "I don't have any of
your course materials..." strings across today / course / concept
chat endpoints with Qwen-synthesised, signal-aware prose.

Architectural shape mirrors today/brief_prose_synthesis: Mongo
content-hash cache keyed on the salient inputs, per-student, so the
same student + same signals + same surface + same question →
cached reply (free).  Any input drift → fresh synthesis.

Why this matters
────────────────
The static fallback strings violate feedback_dio_no_static_prose: every
user-visible sentence on dio must be synthesised, not template.  More
practically, they gave the same dead-end reply regardless of what the
student actually had: a student with 12 announcements but no readings
got the exact same "no materials" message as a student with literally
nothing.  This module replies in terms of the signals available — "I
can pull from your 12 announcements and 4 graded items, but I don't
have the underlying readings to ground a deep answer on X yet" —
keeping every empty-context reply honest and personalised.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any

from app.qwen import chat_json, QwenError

logger = logging.getLogger(__name__)

_COLLECTION = "chat_fallback_cache"


SYSTEM = """/no_think
You are Accelerator, a college study assistant.  The student just asked a
question on the indicated surface (today / course / concept), but
their semantic graph has NO directly-retrieved reading or lecture
passages for this question.  You DO have access to auxiliary signals
listed below — announcements, recent grades, upcoming assignments,
the concept or course name — and you should reply HONESTLY in terms
of what's actually there.

Goals for the reply:
  · Acknowledge the gap plainly — don't fake confidence.
  · Be specific about what you CAN draw from (use the actual counts /
    course title / concept name in the signals).
  · Offer 1-2 concrete redirections the student can ask you instead
    that you COULD answer from those signals.
  · If the gap is fixable by a re-sync (signals_all_zero=true), say
    so once at the end.  Don't say it otherwise.

FORMATTING (critical for readability):
  · 2-3 short paragraphs separated by a blank line (\\n\\n).  No
    paragraph longer than ~3 sentences.
  · No bullets unless explicitly enumerating 3+ items.
  · **bold** at most one phrase.

Output ONLY a JSON object:
  { "answer": "<the synthesized reply>" }

No reasoning, no preamble, no code fences."""


def _content_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[_COLLECTION]


async def _load_cached(student_email: str, h: str) -> str | None:
    try:
        doc = await _coll().find_one({"_id": f"{student_email}:{h}"})
        return (doc or {}).get("answer")
    except Exception as e:
        logger.debug("fallback cache read failed: %s", e)
        return None


async def _save_cached(student_email: str, h: str, answer: str) -> None:
    try:
        await _coll().update_one(
            {"_id": f"{student_email}:{h}"},
            {"$set": {"student_email": student_email,
                      "content_hash": h, "answer": answer,
                      "created_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
    except Exception as e:
        logger.debug("fallback cache write failed: %s", e)


def _bucket_question(q: str) -> str:
    """Coarse question-category so identical-shape questions share a
    cache entry even if the wording shifts slightly.  Cache key is
    bucket, not raw question — keeps hit rate reasonable across
    paraphrases like "what should I focus on" vs "what to prioritize"."""
    ql = (q or "").lower().strip()
    for needle, bucket in [
        (("focus", "prioritize", "priorit"), "prioritize"),
        (("explain", "what is", "what does", "tell me"), "explain"),
        (("due", "deadline", "when"), "deadline"),
        (("grade", "score", "point"), "grade"),
        (("study", "review", "practice"), "study"),
    ]:
        if any(n in ql for n in needle):
            return bucket
    return "other"


async def synthesize_fallback_answer(
    *,
    student_email: str,
    surface: str,                          # "today" | "course" | "concept"
    question: str,
    signals: dict[str, Any],
) -> str | None:
    """Return a synthesised, signal-aware empty-context reply, or None
    on Qwen error (caller handles graceful degradation).

    `signals` shape — only include keys that ARE present:
      {
        "announcements_count": int,
        "grades_count": int,
        "upcoming_count": int,
        "chunks_count": int,
        "course_title": str | None,        # for surface="course"|"concept"
        "course_code": str | None,
        "concept_name": str | None,        # for surface="concept"
        "all_zero": bool,                  # nudges re-sync mention
      }
    """
    bucket = _bucket_question(question)
    cache_payload = {
        "surface": surface,
        "question_bucket": bucket,
        "signals": signals,
    }
    h = _content_hash(cache_payload)
    cached = await _load_cached(student_email, h)
    if cached:
        return cached

    # Format the signals block deterministically so identical inputs
    # always produce the same Qwen prompt (and therefore deterministic
    # cache behaviour).
    sig_lines = [f"Surface: {surface}",
                 f"Student question: {question.strip()[:240]}",
                 f"Question category: {bucket}"]
    if signals.get("course_title") or signals.get("course_code"):
        sig_lines.append(
            f"Course: {signals.get('course_title') or '?'} "
            f"({signals.get('course_code') or '?'})")
    if signals.get("concept_name"):
        sig_lines.append(f"Concept: {signals['concept_name']}")
    sig_lines.append("Signals available (counts):")
    for k in ("chunks_count", "announcements_count",
              "grades_count", "upcoming_count"):
        if k in signals:
            sig_lines.append(f"  · {k} = {signals[k]}")
    sig_lines.append(
        f"signals_all_zero = "
        f"{'true' if signals.get('all_zero') else 'false'}")
    user_payload = "\n".join(sig_lines)

    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": user_payload},
    ]
    try:
        out = await chat_json(messages, max_tokens=600, temperature=0.4)
    except QwenError as e:
        logger.warning("fallback synthesis qwen error: %s", e)
        return None
    if not isinstance(out, dict):
        return None
    answer = str(out.get("answer") or "").strip()[:2000]
    if not answer:
        return None
    await _save_cached(student_email, h, answer)
    return answer
