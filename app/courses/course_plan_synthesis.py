"""Engineered course brief — symmetric to today_plan + week_plan.

Reads the course's own data the course_intelligence_graph just loaded
(meetings, syllabus events, office hours, external resources, weak
grades, doors) and asks Qwen3-30B to write a course-specific plan.

Cached in Mongo by content hash so opening the same course twice in
a row is free; cache invalidates the moment any input drifts.

Output, attached as `engineered_course_plan` on the course payload:

  {
    "headline":       "<one sentence — what to focus on in this course>",
    "anchor":         "<2-3 sentences anchored in this course's data>",
    "next_actions":   ["concrete action 1", "2", "3"],
    "exam_prep":      "<one line if exams within 14 days, else empty>",
    "summary_md":     "<markdown rendering>"
  }
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, datetime, timezone

from app.qwen import chat_json, QwenError

logger = logging.getLogger(__name__)

_COLLECTION = "course_plan_cache"


SYSTEM = """/no_think
You are a study coach writing a course-specific plan for a college
student.  Read the course's data block (course title, recurring class
meetings, upcoming syllabus events, instructor office hours, required
books / external resources, weak grades in this course, top concepts
to focus on) and write a plan they can act on this term.

Output ONLY a JSON object:

{
  "headline":     "<one sentence — what matters in this course right now>",
  "anchor":       "<2-3 sentences anchored in the data above>",
  "next_actions": ["one concrete action", "another", "another"],
  "exam_prep":    "<one line if there's an exam in the next 14 days, "
                  "else empty string>",
  "summary_md":   "<markdown for the dashboard course-detail panel>"
}

Rules:
- Use the human course title, NOT raw enrollment codes like
  SP26_MPAVP-UE_1168_1_001.
- If there's a weak grade in this course, address it in anchor +
  at least one action.
- If a syllabus event of kind 'exam' is within 14 days, populate
  exam_prep with a one-liner referencing the date and topic.
- If the student has required books listed, mention the most
  relevant one in next_actions.
- If office hours are 'by appointment' only, suggest scheduling.
- If no upcoming work shows, write a "course in maintenance mode"
  variant suggesting concept depth-work.
- No reasoning, no preamble, no code fences."""


def _content_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[_COLLECTION]


async def _load_cached(student_email: str, lms_id: str,
                       content_hash: str) -> dict | None:
    try:
        doc = await _coll().find_one(
            {"_id": f"{student_email}:{lms_id}:{content_hash}"})
        return doc.get("plan") if doc else None
    except Exception as e:
        logger.debug("course_plan cache read failed: %s", e)
        return None


async def _save_cached(student_email: str, lms_id: str,
                       content_hash: str, plan: dict) -> None:
    try:
        await _coll().update_one(
            {"_id": f"{student_email}:{lms_id}:{content_hash}"},
            {"$set": {"student_email": student_email,
                      "lms_id": lms_id,
                      "content_hash": content_hash, "plan": plan,
                      "created_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
    except Exception as e:
        logger.debug("course_plan cache write failed: %s", e)


def _format_payload(state: dict) -> str:
    """Render the course state into a compact Qwen-readable block."""
    course = state.get("course") or {}
    title = (course.get("title") or "").strip()
    code = (course.get("code") or "").strip()
    instructor = (course.get("instructor") or "").strip()
    term = (course.get("term") or "").strip()

    lines: list[str] = [
        f"Course: {title or code or '(untitled)'}",
    ]
    if code and code != title:
        lines.append(f"Code (internal): {code}")
    if instructor:
        lines.append(f"Instructor: {instructor}")
    if term:
        lines.append(f"Term: {term}")

    meetings = state.get("class_meetings") or []
    if meetings:
        lines.append("\nClass meetings:")
        for m in meetings[:4]:
            days = "+".join(m.get("weekdays") or [])
            time_label = (f"{m.get('start_time','')}-{m.get('end_time','')}"
                          if m.get("start_time") else "")
            extras = " · ".join(p for p in [
                m.get("room"), m.get("instructor"),
                f"Sec {m['section']}" if m.get("section") else None,
            ] if p)
            lines.append(f"  · {days} {time_label}{(' · ' + extras) if extras else ''}")

    office_hours = state.get("office_hours") or []
    if office_hours:
        lines.append("\nOffice hours:")
        for oh in office_hours[:4]:
            days = "+".join(oh.get("weekdays") or [])
            time_label = (f"{oh.get('start_time','')}-{oh.get('end_time','')}"
                          if oh.get("start_time") else "")
            who = oh.get("instructor") or ""
            where = oh.get("location") or ""
            notes = oh.get("notes") or ""
            parts = [who, days, time_label, where, notes]
            lines.append(f"  · {' · '.join(p for p in parts if p)}")

    events = state.get("syllabus_events") or []
    if events:
        today_iso = date.today().isoformat()
        upcoming = [e for e in events if (e.get("date") or "") >= today_iso]
        if upcoming:
            lines.append("\nUpcoming syllabus events (next ones first):")
            for e in upcoming[:8]:
                lines.append(f"  · {e.get('date')} · {e.get('kind')} · "
                             f"{(e.get('title') or '')[:80]}")
        recent = [e for e in events if (e.get("date") or "") < today_iso][-3:]
        if recent:
            lines.append("\nRecent past events (for context):")
            for e in recent:
                lines.append(f"  · {e.get('date')} · {e.get('kind')} · "
                             f"{(e.get('title') or '')[:80]}")

    external = state.get("external_resources") or []
    if external:
        lines.append("\nRequired / referenced materials from syllabus:")
        for r in external[:8]:
            kind = r.get("kind") or "other"
            line = f"  · [{kind}] {(r.get('title') or '')[:80]}"
            if r.get("author"):
                line += f" — {r['author']}"
            lines.append(line)

    weak = state.get("weak_grades") or []
    if weak:
        lines.append("\nWeak grades in this course:")
        for g in weak[:5]:
            pct = g.get("pct")
            lines.append(
                f"  · {(g.get('item') or '')[:60]} · "
                f"{pct if pct is not None else '?'}%"
            )

    intel = state.get("intelligence") or {}
    doors = intel.get("doors") or []
    if doors:
        lines.append("\nTop concepts to focus on (data-picked):")
        for d in doors[:4]:
            tags = []
            if d.get("weak"):
                tags.append("WEAK")
            if d.get("has_assessment"):
                tags.append("HAS-ASSESSMENT")
            tag_label = f" [{','.join(tags)}]" if tags else ""
            lines.append(f"  · {d.get('name', '?')}{tag_label}")

    return "\n".join(lines)


async def synthesize_course_plan(student_email: str,
                                 state: dict) -> dict | None:
    """Returns the plan dict, or None on LLM error."""
    course = state.get("course") or {}
    lms_id = state.get("lms_id") or course.get("lms_id") or ""

    payload_dict = {
        "course": {
            "title": course.get("title"),
            "code": course.get("code"),
            "term": course.get("term"),
            "instructor": course.get("instructor"),
        },
        "class_meetings": state.get("class_meetings") or [],
        "syllabus_events": state.get("syllabus_events") or [],
        "office_hours": state.get("office_hours") or [],
        "external_resources": state.get("external_resources") or [],
        "weak_grades": state.get("weak_grades") or [],
        "doors": [d.get("name") for d in
                  (state.get("intelligence") or {}).get("doors") or []],
    }
    chash = _content_hash(payload_dict)
    cached = await _load_cached(student_email, lms_id, chash)
    if cached:
        return cached

    if not any([payload_dict["class_meetings"],
                payload_dict["syllabus_events"],
                payload_dict["office_hours"],
                payload_dict["weak_grades"],
                payload_dict["doors"]]):
        # Nothing to synthesise off — skip the LLM call and return
        # a stub so the UI doesn't render an empty card.
        return None

    user_payload = _format_payload(state)
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": user_payload},
    ]
    try:
        plan = await chat_json(messages, max_tokens=1400, temperature=0.3)
    except QwenError as e:
        logger.warning("course_plan qwen error: %s", e)
        return None
    if not isinstance(plan, dict):
        return None
    plan = {
        "headline": str(plan.get("headline") or "")[:280],
        "anchor": str(plan.get("anchor") or "")[:600],
        "next_actions": [str(x)[:200]
                         for x in (plan.get("next_actions") or [])[:5]],
        "exam_prep": str(plan.get("exam_prep") or "")[:300],
        "summary_md": str(plan.get("summary_md") or "")[:2400],
    }
    await _save_cached(student_email, lms_id, chash, plan)
    return plan
