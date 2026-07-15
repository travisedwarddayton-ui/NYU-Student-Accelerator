"""Pydantic schemas for the syllabus calendar extraction pipeline.

Two distinct output shapes per syllabus:

  * RecurringMeeting — class meeting pattern: weekday(s) + time + room.
    One row per (section, weekday-bundle) — e.g. "MWF 11:00-11:50".

  * SyllabusEvent — one-shot dated entry: date + kind + title.
    Kinds: lecture | reading_due | assignment_due | exam |
           performance | holiday | break | other.

The LLM emits both in the same pass. Year is inferred from the syllabus
header ("Spring 2026"); the term field captures that for downstream
disambiguation.
"""

from __future__ import annotations

import re
from datetime import date as _date
from typing import Literal

from pydantic import BaseModel, Field, field_validator


WEEKDAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
EVENT_KINDS = {
    "lecture", "reading_due", "assignment_due", "exam",
    "performance", "holiday", "break", "other",
}
MODALITIES = {"in_person", "online", "hybrid", "unknown"}


class RecurringMeeting(BaseModel):
    section: str | None = Field(
        None, description="Course section label, e.g. '001' or '1'")
    weekdays: list[str] = Field(
        default_factory=list,
        description="Lowercase 3-letter codes: mon, tue, wed, thu, fri, sat, sun")
    start_time: str | None = Field(
        None, description="24h HH:MM, e.g. '11:00'")
    end_time: str | None = Field(
        None, description="24h HH:MM")
    room: str | None = None
    instructor: str | None = None
    modality: Literal["in_person", "online", "hybrid", "unknown"] = "unknown"

    @field_validator("weekdays")
    @classmethod
    def _normalise_weekdays(cls, v: list[str]) -> list[str]:
        seen: list[str] = []
        for raw in v or []:
            w = (raw or "").strip().lower()[:3]
            if w in WEEKDAYS and w not in seen:
                seen.append(w)
        return seen

    @field_validator("start_time", "end_time")
    @classmethod
    def _normalise_time(cls, v: str | None) -> str | None:
        if not v:
            return None
        v = v.strip().lower().replace(" ", "")
        # Accept "11am", "11:00am", "11:00", "1:00PM" → normalise to HH:MM
        m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", v)
        if not m:
            return None
        h = int(m.group(1))
        mm = int(m.group(2) or 0)
        ap = m.group(3)
        if ap == "pm" and h < 12:
            h += 12
        if ap == "am" and h == 12:
            h = 0
        return f"{h:02d}:{mm:02d}"


class SyllabusEvent(BaseModel):
    date: str = Field(..., description="ISO-8601 date: YYYY-MM-DD")
    kind: Literal[
        "lecture", "reading_due", "assignment_due", "exam",
        "performance", "holiday", "break", "other",
    ] = "other"
    title: str
    section: str | None = None
    source_section: str | None = Field(
        None, description="Syllabus section header where this row was found")

    @field_validator("date")
    @classmethod
    def _validate_iso_date(cls, v: str) -> str:
        v = v.strip()
        # Strict — pipeline trusts the LLM to emit YYYY-MM-DD; anything
        # else is bad input. Raise so the bad row gets dropped.
        try:
            _date.fromisoformat(v)
        except ValueError as e:
            raise ValueError(f"invalid date: {v!r}") from e
        return v


class OfficeHours(BaseModel):
    """Instructor office hours from a syllabus — recurring weekly pattern
    plus location.  Notes captures 'by appointment', 'drop-in', etc."""

    instructor: str | None = None
    weekdays: list[str] = Field(default_factory=list)
    start_time: str | None = None
    end_time: str | None = None
    location: str | None = None
    notes: str | None = None

    @field_validator("weekdays")
    @classmethod
    def _normalise_weekdays(cls, v: list[str]) -> list[str]:
        seen: list[str] = []
        for raw in v or []:
            w = (raw or "").strip().lower()[:3]
            if w in WEEKDAYS and w not in seen:
                seen.append(w)
        return seen

    @field_validator("start_time", "end_time")
    @classmethod
    def _normalise_time(cls, v: str | None) -> str | None:
        if not v:
            return None
        v = v.strip().lower().replace(" ", "")
        m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", v)
        if not m:
            return None
        h = int(m.group(1))
        mm = int(m.group(2) or 0)
        ap = m.group(3)
        if ap == "pm" and h < 12:
            h += 12
        if ap == "am" and h == 12:
            h = 0
        return f"{h:02d}:{mm:02d}"


class ExtractedCalendar(BaseModel):
    """One syllabus's full calendar payload as emitted by the LLM."""

    course_code: str | None = None
    course_title: str | None = None
    term: str | None = Field(
        None, description="Free-text term label, e.g. 'Spring 2026'")
    year: int | None = None
    recurring_meetings: list[RecurringMeeting] = Field(default_factory=list)
    events: list[SyllabusEvent] = Field(default_factory=list)
    office_hours: list[OfficeHours] = Field(default_factory=list)
