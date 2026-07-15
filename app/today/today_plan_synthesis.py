"""Engineered today plan — symmetric to week_plan_synthesis.

Reads the same student-specific signals the deterministic brief uses
(headline concept + grade trajectory + today's class meetings +
upcoming deadlines + announcements + active deadlines from ActionItem)
and asks Qwen3-30B to write a per-day plan grounded in those data
points.

Cached in Mongo by content hash so revisits today are free; cache
invalidates the moment any input changes (new grade lands, new
deadline pushed, new announcement, etc.) so the plan stays in lockstep
with the graph.

Output, attached to the brief as `engineered_today`:

  {
    "headline":        "<one sentence — what matters most today>",
    "why_this_today":  "<2-3 sentences anchored in the student's data>",
    "three_actions":   ["concrete action 1", "2", "3"],
    "prep_for_class":  "<one line per class meeting today, or null>",
    "summary_md":      "<markdown for dashboard render>"
  }
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone

from app.neo4j_driver import get_student_graph
from app.qwen import chat_json, QwenError

logger = logging.getLogger(__name__)

_COLLECTION = "today_plan_cache"


SYSTEM = """/no_think
You are a study coach writing a per-day plan for a college student
right now.  Read the data block (headline concept, today's class
meetings, deadlines hitting in the next 48 hours, recent weak grades,
recent strong grades, recent announcements) and write a plan they can
act on today.

Output ONLY a JSON object:

{
  "headline":        "<one sentence — what matters most today>",
  "why_this_today":  "<2-3 sentences anchored in the data above>",
  "three_actions":   ["one concrete action", "another", "another"],
  "prep_for_class":  "<one line per class meeting today, joined with ' · '; "
                     "empty string if no classes meet today>",
  "summary_md":      "<2-3 paragraph markdown for the dashboard>"
}

Rules:
- Anchor every claim to data: concept name, grade pct, course code,
  exam date, deadline date.
- If a deadline is within 24 hours, it dominates the headline.
- If there's a weak grade visible, address it explicitly in
  why_this_today and at least one action.
- If today is between terms (no upcoming/no schedule), say so plainly
  and suggest a recovery move (revisit weakest concept, reset for
  next term).
- Do NOT echo raw enrollment codes like SP26_MPAVP-UE_1168_1_001;
  use the human course title.
- No reasoning, no preamble, no code fences."""


def _content_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[_COLLECTION]


async def _load_cached(student_email: str, content_hash: str) -> dict | None:
    try:
        doc = await _coll().find_one(
            {"_id": f"{student_email}:{content_hash}"})
        return doc.get("plan") if doc else None
    except Exception as e:
        logger.debug("today_plan cache read failed: %s", e)
        return None


async def _save_cached(student_email: str, content_hash: str,
                       plan: dict) -> None:
    from app.schema.tenant_keys import tenant_stamp
    try:
        await _coll().update_one(
            {"_id": f"{student_email}:{content_hash}"},
            {"$set": {**(await tenant_stamp(student_email)),
                      "content_hash": content_hash, "plan": plan,
                      "created_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
    except Exception as e:
        logger.debug("today_plan cache write failed: %s", e)


def _gather_extra_signals(student_email: str, today_iso: str) -> dict:
    """Pull the few things compose_brief doesn't already surface —
    today's syllabus events, action items / deadlines in the next 48h,
    most recent strong grades, most recent announcements."""
    graph = get_student_graph(student_email)
    out: dict = {}

    # Today's date-stamped events from SyllabusEvent
    try:
        rows = graph.query(
            "MATCH (e:SyllabusEvent {student_email: $email}) "
            "WHERE e.date = $today "
            "RETURN coalesce(e.course_code, '') AS code, "
            "       coalesce(e.kind, 'event') AS kind, "
            "       coalesce(e.title, '') AS title",
            {"email": student_email, "today": today_iso},
        ).result_set
        out["today_events"] = [
            {"course_code": r[0], "kind": r[1], "title": r[2]}
            for r in rows
        ]
    except Exception as e:
        logger.debug("today_plan today_events: %s", e)
        out["today_events"] = []

    # Anything due in [today, today+2)
    try:
        today_dt = datetime.fromisoformat(today_iso).date()
        plus2 = (today_dt + timedelta(days=2)).isoformat()
        rows = graph.query(
            "MATCH (e:SyllabusEvent {student_email: $email}) "
            "WHERE e.date >= $today AND e.date < $plus2 "
            "  AND e.kind IN ['exam','reading_due','assignment_due'] "
            "RETURN coalesce(e.course_code, '') AS code, "
            "       e.date AS date, e.kind AS kind, "
            "       coalesce(e.title, '') AS title "
            "ORDER BY e.date",
            {"email": student_email, "today": today_iso, "plus2": plus2},
        ).result_set
        out["due_next_48h"] = [
            {"course_code": r[0], "date": str(r[1]) if r[1] else "",
             "kind": r[2], "title": r[3]}
            for r in rows
        ]
    except Exception as e:
        logger.debug("today_plan due_next_48h: %s", e)
        out["due_next_48h"] = []

    # Recent strong grades (last 3 with pct >= 90)
    try:
        rows = graph.query(
            "MATCH (c:LMSCourse {student_email: $email})"
            "  -[:HAS_GRADE]->(g:LMSGrade) "
            "WHERE g.points_earned IS NOT NULL "
            "  AND g.points_possible IS NOT NULL "
            "  AND g.points_possible > 0 "
            "  AND (100.0 * g.points_earned / g.points_possible) >= 90.0 "
            "RETURN coalesce(c.code, '') AS code, "
            "       coalesce(g.item_name, '') AS item, "
            "       toFloat(g.points_earned) AS earned, "
            "       toFloat(g.points_possible) AS possible "
            "ORDER BY g.last_crawled_at DESC LIMIT 3",
            {"email": student_email},
        ).result_set
        out["recent_strong"] = [
            {"course_code": r[0], "item": r[1],
             "pct": round(100.0 * r[2] / r[3], 1) if r[3] else None}
            for r in rows
        ]
    except Exception as e:
        logger.debug("today_plan recent_strong: %s", e)
        out["recent_strong"] = []

    # Recent announcements (last 72h)
    try:
        cutoff_dt = (datetime.fromisoformat(today_iso).replace(
            tzinfo=timezone.utc) - timedelta(hours=72)).isoformat()
        rows = graph.query(
            "MATCH (c:LMSCourse {student_email: $email})"
            "  -[:HAS_ANNOUNCEMENT]->(a:LMSAnnouncement) "
            "WHERE a.posted_at >= $cutoff "
            "RETURN coalesce(c.code, '') AS code, "
            "       coalesce(a.title, '') AS title, "
            "       a.posted_at AS posted_at "
            "ORDER BY a.posted_at DESC LIMIT 5",
            {"email": student_email, "cutoff": cutoff_dt},
        ).result_set
        out["recent_announcements"] = [
            {"course_code": r[0], "title": r[1],
             "posted_at": str(r[2]) if r[2] else ""}
            for r in rows
        ]
    except Exception as e:
        logger.debug("today_plan recent_announcements: %s", e)
        out["recent_announcements"] = []

    return out


def _build_user_payload(brief: dict, extras: dict) -> str:
    """Render the inputs into a compact Qwen-readable block."""
    lines: list[str] = [
        f"Today: {brief.get('date')}",
        f"Active terms: {', '.join(brief.get('active_term_prefixes') or []) or '—'}",
    ]
    hc = brief.get("headline_concept") or {}
    if hc:
        lines.append(
            f"\nHeadline concept (data-picked): {hc.get('name','?')} "
            f"(course: {hc.get('course_title') or hc.get('course_code') or '?'}, "
            f"weak={hc.get('weak', False)}, "
            f"has_assessment={hc.get('has_assessment', False)})"
        )
    sched = brief.get("schedule") or []
    if sched:
        lines.append("\nClass meetings today:")
        for s in sched[:6]:
            lines.append(f"  · {s.get('course_code','?')} "
                         f"{s.get('start_time','')}-{s.get('end_time','')} "
                         f"· {s.get('room') or s.get('location') or ''}")
    else:
        lines.append("\nNo class meetings today.")
    extras_today = extras.get("today_events") or []
    if extras_today:
        lines.append("\nDate-stamped syllabus events for today:")
        for e in extras_today:
            lines.append(f"  · {e.get('course_code','?')} · {e.get('kind')} · {e.get('title','')[:80]}")
    due = extras.get("due_next_48h") or []
    if due:
        lines.append("\nDeadlines in next 48 hours:")
        for d in due:
            lines.append(f"  · {d.get('course_code','?')} · "
                         f"{d.get('date')} · {d.get('kind')} · {d.get('title','')[:80]}")
    grade_signals = brief.get("grade_signals") or []
    if grade_signals:
        lines.append("\nGrade signals (weak):")
        for g in grade_signals[:5]:
            pct = g.get("pct")
            lines.append(f"  · {g.get('course_code','?')} · "
                         f"{g.get('item','')[:60]} · "
                         f"{pct if pct is not None else '?'}%")
    strong = extras.get("recent_strong") or []
    if strong:
        lines.append("\nRecent strong grades:")
        for g in strong:
            lines.append(f"  · {g.get('course_code','?')} · "
                         f"{g.get('item','')[:50]} · {g.get('pct')}%")
    upcoming = brief.get("upcoming") or []
    if upcoming:
        lines.append("\nUpcoming work (next few days):")
        for u in upcoming[:6]:
            lines.append(f"  · {u.get('course_code','?')} · "
                         f"{u.get('due_date','')} · {u.get('title','')[:80]}")
    ann = extras.get("recent_announcements") or []
    if ann:
        lines.append("\nAnnouncements in last 72h:")
        for a in ann:
            lines.append(f"  · {a.get('course_code','?')} · {a.get('title','')[:80]}")
    return "\n".join(lines)


async def synthesize_today_plan(
    student_email: str, brief: dict,
) -> dict | None:
    """Compute the engineered today plan from the brief + a few extra
    signals.  Returns the plan dict on success, None on LLM error so
    the deterministic brief still ships."""
    today_iso = brief.get("date") or datetime.now(timezone.utc).date().isoformat()
    extras = _gather_extra_signals(student_email, today_iso)
    payload_dict = {
        "today": today_iso,
        "headline_concept_name": (brief.get("headline_concept") or {}).get("name"),
        "schedule": brief.get("schedule") or [],
        "grade_signals": brief.get("grade_signals") or [],
        "upcoming": brief.get("upcoming") or [],
        "extras": extras,
    }
    chash = _content_hash(payload_dict)
    cached = await _load_cached(student_email, chash)
    if cached:
        return cached

    user_payload = _build_user_payload(brief, extras)
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": user_payload},
    ]
    try:
        plan = await chat_json(messages, max_tokens=1400, temperature=0.3)
    except QwenError as e:
        logger.warning("today_plan qwen error: %s", e)
        return None
    if not isinstance(plan, dict):
        return None
    plan = {
        "headline": str(plan.get("headline") or "")[:280],
        "why_this_today": str(plan.get("why_this_today") or "")[:600],
        "three_actions": [str(x)[:200]
                          for x in (plan.get("three_actions") or [])[:4]],
        "prep_for_class": str(plan.get("prep_for_class") or "")[:400],
        "summary_md": str(plan.get("summary_md") or "")[:2400],
    }
    await _save_cached(student_email, chash, plan)
    return plan
