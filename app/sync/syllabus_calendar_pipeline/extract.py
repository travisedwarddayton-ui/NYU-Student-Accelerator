"""LLM extraction of a syllabus's calendar — recurring meetings + dated events.

Single Qwen3-30B call per syllabus.  Prompt forces structured JSON with
both shapes (recurring + one-shot) so the pipeline can normalise once
and write both kinds.  Date inference is the LLM's job: it sees the
term header ("Spring 2026") and resolves "2/4" → "2026-02-04".

We trade a small amount of LLM hallucination risk for the ability to
handle arbitrary syllabus layouts.  Schema validation in
`schemas.ExtractedCalendar` drops malformed rows; the rest are
written verbatim.
"""

from __future__ import annotations

import logging

from app.qwen import chat_json, QwenError

from .schemas import ExtractedCalendar

logger = logging.getLogger(__name__)


SYSTEM = """/no_think
You are extracting the calendar from a course syllabus.

Output THREE distinct structures:

1. recurring_meetings — repeating class meetings. One entry per
   (section, weekday-bundle). Example: "Mon and Wed 11:00AM-12:15PM,
   Room 779" → one entry with weekdays=["mon","wed"], start_time="11:00",
   end_time="12:15", room="Room 779".

2. events — one-shot dated entries: lectures with a topic, reading
   deadlines, assignment due dates, exams, performances, holidays,
   breaks. Resolve every date to ISO format (YYYY-MM-DD). Use the
   syllabus term header (e.g. "Spring 2026") to infer the year.

3. office_hours — recurring instructor office hours.  Look for sections
   labeled "Office Hours" / "Office hrs" / "Availability".  One entry
   per (instructor, weekday-bundle).  "By appointment" / "drop-in" /
   "Zoom only" → put in the notes field with empty weekdays.

Output ONLY a JSON object with this shape:

{
  "course_code":  "MPAVP-UE 1121"   | null,
  "course_title": "Intro to Song Analysis" | null,
  "term":         "Spring 2026"     | null,
  "year":         2026               | null,
  "recurring_meetings": [
    {
      "section":     "1" | null,
      "weekdays":    ["mon", "wed"],
      "start_time":  "11:00",
      "end_time":    "12:15",
      "room":        "Education Bldg, Room 779" | null,
      "instructor":  "Marcia Lesser" | null,
      "modality":    "in_person" | "online" | "hybrid" | "unknown"
    }
  ],
  "events": [
    {
      "date":   "2026-02-04",
      "kind":   "lecture" | "reading_due" | "assignment_due" |
                "exam" | "performance" | "holiday" | "break" | "other",
      "title":  "Sing d, e, f — Section 1 with Lesser",
      "section": "1" | null,
      "source_section": "Weekly Schedule" | null
    }
  ],
  "office_hours": [
    {
      "instructor": "Marcia Lesser" | null,
      "weekdays":   ["tue"] | [],
      "start_time": "14:00" | null,
      "end_time":   "15:30" | null,
      "location":   "Pless Hall 235" | "Zoom" | null,
      "notes":      "by appointment" | "drop-in" | null
    }
  ]
}

Rules:
- Every event MUST have a resolvable ISO date.  If you can't pin a year,
  drop the event.
- "Turn in answers to Dramatic Circumstances Ch. 5 & 6" attached to a
  class date → kind="reading_due", date=that class date, title=the
  reading prompt.
- "Spring Break 3/16-20" → ONE event per affected weekday OR a single
  kind="break" event with title="Spring Break" and date=first day.
  Prefer the single-event form.
- Recurring meetings come from the meta header
  ("Mon and Wed 11:00AM-12:15PM") OR from a weekly schedule grid where
  the pattern is obvious. Don't double-emit: if the grid is the only
  source, still extract the recurring pattern once.
- Skip course administrivia, late policies, attendance rules.
- Return {"recurring_meetings": [], "events": []} if no calendar is
  present.
- No reasoning, no preamble, no code fences. JSON only."""


# Budget math: 8192-token vllm context window.
# System prompt ≈ 1300 tokens. Output budget ≈ 2400 tokens. That leaves
# ~4500 tokens for the syllabus body. At ~3 chars/token average, ~14k
# chars of input fits with margin. Most syllabi are 8-15k chars; the
# rare 25k+ syllabus gets its tail trimmed but the head (which holds
# the term header + meeting times + first half of the schedule) lands.
_MAX_INPUT_CHARS = 14000


async def extract_calendar_from_syllabus(text: str) -> ExtractedCalendar:
    """Returns the structured calendar, or an empty one if extraction fails."""
    if not text or len(text.strip()) < 100:
        return ExtractedCalendar()

    payload = text[:_MAX_INPUT_CHARS]
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": f"Syllabus text:\n---\n{payload}\n---"},
    ]
    try:
        raw = await chat_json(messages, max_tokens=2400, temperature=0.1)
    except QwenError as e:
        logger.warning("extract_calendar qwen error: %s", e)
        return ExtractedCalendar()

    if not isinstance(raw, dict):
        return ExtractedCalendar()

    # Drop malformed events/meetings individually so one bad row doesn't
    # null out the whole syllabus.
    events_ok: list[dict] = []
    for ev in raw.get("events") or []:
        try:
            from .schemas import SyllabusEvent
            SyllabusEvent(**ev)
        except Exception as e:
            logger.debug("dropped malformed event: %s (%s)", ev, e)
            continue
        events_ok.append(ev)

    meetings_ok: list[dict] = []
    for m in raw.get("recurring_meetings") or []:
        try:
            from .schemas import RecurringMeeting
            RecurringMeeting(**m)
        except Exception as e:
            logger.debug("dropped malformed meeting: %s (%s)", m, e)
            continue
        meetings_ok.append(m)

    office_hours_ok: list[dict] = []
    for o in raw.get("office_hours") or []:
        try:
            from .schemas import OfficeHours
            OfficeHours(**o)
        except Exception as e:
            logger.debug("dropped malformed office_hours: %s (%s)", o, e)
            continue
        office_hours_ok.append(o)

    raw["events"] = events_ok
    raw["recurring_meetings"] = meetings_ok
    raw["office_hours"] = office_hours_ok

    try:
        return ExtractedCalendar(**raw)
    except Exception as e:
        logger.warning("calendar shape invalid: %s", e)
        return ExtractedCalendar()
