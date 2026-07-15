"""Engineered weekly plan synthesis (G10).

Takes the bucketed per-week data the rest of reports_graph produces and
asks Qwen3-30B to write an actionable plan: priority items, per-day
prep, one explicit "highest-leverage move."

Synthesised only for the CURRENT week + upcoming weeks with content
(past weeks are history; no plan needed).  Cached in Mongo by content
hash so re-renders are free as long as the underlying data hasn't
changed — students refresh /api/reports a lot; we don't want to fire
Qwen on every page load.

Output shape, attached to each week dict as `engineered_plan`:

  {
    "headline": "Spend Mon-Tue on Song Analysis exam prep",
    "priority_items": ["Read Wesbrooks Ch 5-6", ...],
    "per_day": {"mon": "Review concepts X,Y", "wed": "..."},
    "highest_leverage": "Closing the Song Analysis gap is worth ~5% on the final",
    "summary_md": "<markdown rendering of all of the above>"
  }
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone

from app.qwen import chat_json, QwenError

logger = logging.getLogger(__name__)

_COLLECTION = "week_plan_cache"


SYSTEM = """/no_think
You are a study coach writing a one-week engineered plan for a college
student.  Read the week's structured data (class meetings, deadlines,
exams, recent grades, weak concepts) and write a plan they can act on
this week.

Output ONLY a JSON object:

{
  "headline":          "<one sentence — what's the focus this week?>",
  "priority_items":    ["3-5 concrete actions, ordered by leverage"],
  "per_day": {
    "mon": "<one line: what to do Monday>",
    "tue": "<one line>",
    "wed": "<one line>",
    "thu": "<one line>",
    "fri": "<one line>",
    "sat_sun": "<one line>"
  },
  "highest_leverage": "<one sentence — the single most valuable move>",
  "summary_md":       "<2-4 paragraph markdown the dashboard renders>"
}

Rules:
- Anchor every item to concrete data: course code, exam date, weak grade %.
- If there's a low grade (<75%), surface it in priority_items.
- If a deadline is within 3 days, it dominates priority_items.
- If there's a break/no-class day in the week, acknowledge it (don't
  schedule class prep on a break day).
- If the week has NO content (between terms, finished term), set
  headline to "Term complete — nothing scheduled this week" and use
  one-line stubs for the rest.
- No reasoning, no preamble, no code fences. JSON only."""


def _week_content_hash(week: dict, weak_grades: list[dict]) -> str:
    """Stable hash over the inputs the plan depends on.  Any change
    (new deadline, new grade, etc.) invalidates the cached plan."""
    blob = {
        "week_start": week.get("iso_start") or week.get("week_start_iso"),
        "week_end": week.get("iso_end") or week.get("week_end_iso"),
        "courses": [
            {
                "code": c.get("code"),
                "meetings": sorted(
                    (m.get("weekdays", []), m.get("start_time"),
                     m.get("end_time"), m.get("room"))
                    for m in (c.get("meetings") or [])
                ),
                "deadlines": sorted(
                    (d.get("date"), d.get("kind"), d.get("title"))
                    for d in (c.get("deadlines") or [])
                ),
                "grades": sorted(
                    (g.get("date"), g.get("item"), g.get("pct"))
                    for g in (c.get("grades") or [])
                ),
            }
            for c in (week.get("courses") or [])
        ],
        "weak": [(g.get("course_code"), g.get("item"), g.get("pct"))
                 for g in (weak_grades or [])],
    }
    return hashlib.sha256(
        json.dumps(blob, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


async def _load_cached(student_email: str, week_hash: str) -> dict | None:
    try:
        from app.mongo_driver import get_db
        doc = await get_db()[_COLLECTION].find_one(
            {"_id": f"{student_email}:{week_hash}"})
        return doc.get("plan") if doc else None
    except Exception as e:
        logger.debug("week_plan cache read failed: %s", e)
        return None


async def _save_cached(student_email: str, week_hash: str,
                       plan: dict) -> None:
    from app.schema.tenant_keys import tenant_stamp
    try:
        from app.mongo_driver import get_db
        await get_db()[_COLLECTION].update_one(
            {"_id": f"{student_email}:{week_hash}"},
            {"$set": {**(await tenant_stamp(student_email)),
                      "week_hash": week_hash, "plan": plan,
                      "created_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
    except Exception as e:
        logger.debug("week_plan cache write failed: %s", e)


def _user_payload(week: dict, weak_grades: list[dict]) -> str:
    """Render the week into a compact text block Qwen reads."""
    lines: list[str] = [
        f"Week: {week.get('iso_start')} – {week.get('iso_end')}",
        f"Index: week {week.get('week_index')} of the term",
    ]
    if week.get("is_current"):
        lines.append("This IS the current week.")
    has_any = False
    for c in week.get("courses") or []:
        # Prefer the human course title; show the raw enrollment code in
        # parens only if title is missing. The LLM otherwise echoes the
        # SP26_MPAVP-UE_1168_1_001-style code into its headline, which
        # is impenetrable to the student.
        title = (c.get("title") or "").strip()
        code = (c.get("code") or "").strip()
        if title and code and code != title:
            label = title
        else:
            label = title or code or "(course)"
        meetings = c.get("meetings") or []
        deadlines = c.get("deadlines") or []
        grades = c.get("grades") or []
        announcements = c.get("announcements") or []
        if not (meetings or deadlines or grades or announcements):
            continue
        has_any = True
        lines.append(f"\n[{label}]")
        for m in meetings[:3]:
            days = "+".join((m.get("weekdays") or []))
            lines.append(
                f"  meeting: {days} {m.get('start_time','')}-{m.get('end_time','')} "
                f"· {m.get('room','')}"
            )
        for d in deadlines[:10]:
            lines.append(f"  deadline ({d.get('kind')}): "
                         f"{d.get('date')} · {d.get('title','')}")
        for g in grades[:6]:
            pct = g.get("pct")
            pct_label = f"{pct}%" if pct is not None else "n/a"
            lines.append(f"  grade: {g.get('date')} · {g.get('item','')} "
                         f"· {pct_label}{' (WEAK)' if g.get('weak') else ''}")
        for a in announcements[:5]:
            lines.append(f"  announcement: {a.get('date')} · {a.get('title','')}")
    if not has_any:
        lines.append("\n(no scheduled work this week — term may be complete "
                     "or between terms)")
    if weak_grades:
        lines.append("\nRecent weak grades (across all courses, recent term):")
        for g in weak_grades[:8]:
            lines.append(f"  · {g.get('course_code','?')} · "
                         f"{g.get('item','?')} · {g.get('pct','?')}%")
    return "\n".join(lines)


async def synthesize_week_plan(
    student_email: str, week: dict, weak_grades: list[dict],
) -> dict | None:
    """Returns a plan dict, or None on LLM error."""
    week_hash = _week_content_hash(week, weak_grades)
    cached = await _load_cached(student_email, week_hash)
    if cached:
        return cached

    payload = _user_payload(week, weak_grades)
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": payload},
    ]
    try:
        plan = await chat_json(messages, max_tokens=1500, temperature=0.3)
    except QwenError as e:
        logger.warning("week_plan qwen error: %s", e)
        return None
    if not isinstance(plan, dict):
        return None
    # Plan shape guard — keep the fields we promise to the UI.
    plan = {
        "headline": str(plan.get("headline") or "")[:280],
        "priority_items": [str(x)[:240] for x in
                           (plan.get("priority_items") or [])[:6]],
        "per_day": {
            k: str(plan.get("per_day", {}).get(k) or "")[:240]
            for k in ("mon", "tue", "wed", "thu", "fri", "sat_sun")
        },
        "highest_leverage": str(plan.get("highest_leverage") or "")[:280],
        "summary_md": str(plan.get("summary_md") or "")[:4000],
    }
    await _save_cached(student_email, week_hash, plan)
    return plan
