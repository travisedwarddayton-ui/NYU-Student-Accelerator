"""Brief-prose synthesis — the 1-2 sentence narrative that anchors the
today view's frame, formerly produced by hardcoded templates in
compose_brief.

Same architectural shape as today_plan_synthesis / week_plan_synthesis
/ course_plan_synthesis: Mongo cache keyed on content hash of the
inputs.  Same student same data → cached prose (free).  Any input
drift → hash changes → fresh synthesis automatically.

Output: a single string with optional <em>…</em> around the headline
concept name (rendered by the dashboard's safe-HTML pass).  Returns
None on Qwen error so the caller can fall back to a stub.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone

from app.qwen import chat_json, QwenError

logger = logging.getLogger(__name__)

_COLLECTION = "today_brief_cache"


SYSTEM = """/no_think
You are writing the 1-2 sentence opening line for a college student's
daily brief.  It must:

  · name the single most-important thing for today by their data
  · anchor that "why" in their actual signals — weak grade %, upcoming
    exam date, recent announcement — not generic motivation
  · use the human course title, never the raw enrollment code
  · feel different from yesterday's brief if any input has drifted
  · stay tight: 1 sentence ideal, 2 sentences max

You may wrap the headline concept name in <em>…</em> for emphasis.
No other HTML.

Output ONLY a JSON object:
  { "brief": "<the 1-2 sentence string>" }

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
        return (doc or {}).get("brief")
    except Exception as e:
        logger.debug("brief cache read failed: %s", e)
        return None


async def _save_cached(student_email: str, h: str, brief: str) -> None:
    from app.schema.tenant_keys import tenant_stamp
    try:
        await _coll().update_one(
            {"_id": f"{student_email}:{h}"},
            {"$set": {**(await tenant_stamp(student_email)),
                      "content_hash": h, "brief": brief,
                      "created_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
    except Exception as e:
        logger.debug("brief cache write failed: %s", e)


def _format_payload(*, today_iso: str,
                    headline_concept: dict | None,
                    fallback_reason: str | None,
                    active_term_prefixes: list[str],
                    schedule: list[dict],
                    upcoming: list[dict],
                    grade_signals: list[dict]) -> str:
    lines = [f"Today: {today_iso}",
             f"Active terms: {', '.join(active_term_prefixes) or '—'}"]
    if fallback_reason:
        lines.append(f"Edge case: {fallback_reason}")
    if headline_concept:
        hc = headline_concept
        ctitle = (hc.get("course_title") or "").strip()
        ccode = (hc.get("course_code") or "").strip()
        course_label = ctitle or ccode or "(course)"
        flags = []
        if hc.get("weak"):
            flags.append("WEAK (lost points before)")
        if hc.get("has_assessment"):
            flags.append("has-graded-assessment")
        if hc.get("score") is not None:
            flags.append(f"score={hc['score']}")
        lines.append(f"\nHeadline concept: {hc.get('name','?')} ({course_label})"
                     + (f" [{', '.join(flags)}]" if flags else ""))
    else:
        lines.append("\nNo headline concept indexed.")
    if schedule:
        lines.append("\nToday's schedule:")
        for s in schedule[:5]:
            lines.append(f"  · {s.get('course_code','?')} "
                         f"{s.get('start_time','')}-{s.get('end_time','')} "
                         f"· {s.get('room') or s.get('location') or ''}")
    if grade_signals:
        lines.append("\nGrade signals (weak):")
        for g in grade_signals[:4]:
            pct = g.get("pct")
            lines.append(f"  · {g.get('course_code','?')} · "
                         f"{(g.get('item') or '')[:50]} · "
                         f"{pct if pct is not None else '?'}%")
    if upcoming:
        lines.append("\nUpcoming work (next few days):")
        for u in upcoming[:5]:
            lines.append(f"  · {u.get('course_code','?')} · "
                         f"{u.get('due_date','')} · "
                         f"{(u.get('title') or '')[:60]}")
    return "\n".join(lines)


async def synthesize_brief_prose(
    *, student_email: str, today_iso: str,
    headline_concept: dict | None,
    fallback_reason: str | None,
    active_term_prefixes: list[str],
    schedule: list[dict],
    upcoming: list[dict],
    grade_signals: list[dict],
) -> str | None:
    """Return the synthesised brief prose, or None on error."""
    payload_dict = {
        "today_iso": today_iso,
        "headline_concept": headline_concept,
        "fallback_reason": fallback_reason,
        "active_term_prefixes": active_term_prefixes,
        "schedule": schedule,
        "upcoming": upcoming,
        "grade_signals": grade_signals,
    }
    h = _content_hash(payload_dict)
    cached = await _load_cached(student_email, h)
    if cached:
        return cached

    user_payload = _format_payload(
        today_iso=today_iso, headline_concept=headline_concept,
        fallback_reason=fallback_reason,
        active_term_prefixes=active_term_prefixes,
        schedule=schedule, upcoming=upcoming, grade_signals=grade_signals,
    )
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": user_payload},
    ]
    try:
        out = await chat_json(messages, max_tokens=500, temperature=0.4)
    except QwenError as e:
        logger.warning("brief prose qwen error: %s", e)
        return None
    if not isinstance(out, dict):
        return None
    brief = str(out.get("brief") or "").strip()[:600]
    if not brief:
        return None
    await _save_cached(student_email, h, brief)
    return brief
