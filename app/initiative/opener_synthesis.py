"""Opening-move synthesis — Dio's first message on a surface.

Dio should never sit and wait for the student to start. The moment a
surface opens, Dio leads: it surfaces the single most important thing from
the student's own data and pulls them into a concrete next move.

Same architecture as the other prose-synthesis modules (brief / week /
course plan): a Mongo cache keyed on a content hash of the inputs. Same
student + same state → cached opener (free); any drift → fresh synthesis.
This keeps every user-visible sentence Qwen-authored (no static prose) and
cheap on re-open.

Output: { "message": str, "quick_replies": [str, ...] }
  · message      — 1-3 short sentences, leads with the fact + a concrete
                   invitation/question. Plain text (no markdown headers).
  · quick_replies — 2-3 short tappable follow-ups, each phrased as the
                   STUDENT would say it (they get sent as the next message).
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone

from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

_COLLECTION = "initiative_opener_cache"
# Bump when the SYSTEM prompt changes so cached openers don't serve stale
# prose (the cache key is content-based and otherwise ignores the prompt).
_PROMPT_VERSION = "v2"

SYSTEM = """/no_think
You are Accelerator, a college student's AI study partner. You are speaking FIRST,
the instant the student opens this screen — they have not said anything yet.
Do not wait, do not greet generically, do not recite an inventory.

Lead. Open with the single most important thing for them right now (given
the signals below), in their own context, and end with ONE concrete,
specific invitation or question that pulls them straight into useful work.

Rules:
  · 1-3 short sentences. Warm, direct, specific — like a sharp friend who
    already looked at their stuff.
  · Ground every claim in the provided signals (a real concept, deliverable,
    deadline, or where they left off).
  · NEVER invent a deadline, due date, assignment, paper, page count, grade,
    score, section/part name, or any fact that is not explicitly in the
    signals. Numbers in the signals are NOT grades or points unless labelled
    as such — do not call a concept's weight "points". If no section names are
    given, do not name sections. If the signals are sparse, lead by offering
    concrete options built only from the names that ARE given (course /
    concept / deliverable titles), or invite the student to pick a focus — do
    not fabricate urgency or structure.
  · Name things concretely (the real concept / assignment / course title),
    never raw enrollment codes.
  · End by leading: a question or a "want to..." that proposes the next move.
  · No markdown headers, no bullet lists, no preamble.

Also give 2-3 quick replies: short phrases the STUDENT would tap to respond
(first person, e.g. "Yes, let's start there", "Quiz me on it", "Explain it
first"). They are sent verbatim as the student's next message.

Output ONLY JSON: { "message": "...", "quick_replies": ["...", "..."] }
No reasoning, no code fences."""


def _content_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[_COLLECTION]


async def _load_cached(student_email: str, h: str) -> dict | None:
    try:
        doc = await _coll().find_one({"_id": f"{student_email}:{h}"})
        if doc and doc.get("message"):
            return {"message": doc["message"],
                    "quick_replies": doc.get("quick_replies") or []}
    except Exception as e:
        logger.debug("opener cache read failed: %s", e)
    return None


async def _save_cached(student_email: str, h: str, out: dict) -> None:
    from app.schema.tenant_keys import tenant_stamp
    try:
        await _coll().update_one(
            {"_id": f"{student_email}:{h}"},
            {"$set": {**(await tenant_stamp(student_email)), "content_hash": h,
                      "message": out.get("message", ""),
                      "quick_replies": out.get("quick_replies") or [],
                      "created_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
    except Exception as e:
        logger.debug("opener cache write failed: %s", e)


async def synthesize_opener(*, student_email: str, surface: str, move: str,
                            signals: dict, directive: str = "") -> dict | None:
    """Return {message, quick_replies} or None on Qwen error.

    `directive` is optional move-specific framing for openers that need to
    say something particular (e.g. offering a full cited auto-draft).

    The cache key includes surface + move + signals + directive, so the
    opener only re-synthesises when the student's state actually drifts."""
    payload = {"v": _PROMPT_VERSION, "surface": surface,
               "move": move, "signals": signals, "directive": directive}
    h = _content_hash(payload)
    cached = await _load_cached(student_email, h)
    if cached:
        return cached

    user = (
        f"Surface the student just opened: {surface}\n"
        f"Chosen opening move: {move}\n\n"
        + (f"How to lead THIS opener (follow it): {directive}\n\n" if directive else "")
        + f"Signals (their real data):\n{json.dumps(signals, indent=1, default=str)[:2200]}\n\n"
        'Return ONLY {"message": "...", "quick_replies": ["...", "..."]}.'
    )
    try:
        b = await chat_json([{"role": "system", "content": SYSTEM},
                             {"role": "user", "content": user}],
                            max_tokens=420, temperature=0.4)
    except QwenError as e:
        logger.debug("opener synthesis failed: %s", e)
        return None
    if not (isinstance(b, dict) and (b.get("message") or "").strip()):
        return None
    out = {"message": b["message"].strip(),
           "quick_replies": [q for q in (b.get("quick_replies") or [])
                             if isinstance(q, str) and q.strip()][:3]}
    await _save_cached(student_email, h, out)
    return out
