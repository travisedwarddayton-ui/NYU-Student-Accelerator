"""Pydantic schemas for the syllabus resource extraction pipeline."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ExtractedReference(BaseModel):
    """One reference found in a syllabus's resource section."""

    kind: Literal["url", "book", "video", "other"] = "url"
    title: str | None = None
    url: str | None = None
    author: str | None = None
    section: str | None = Field(
        None, description="Section header where this was found",
    )
    context: str | None = Field(
        None, description="5-15 words from the syllabus around the ref",
    )


class ExtractedReferences(BaseModel):
    references: list[ExtractedReference] = Field(default_factory=list)
