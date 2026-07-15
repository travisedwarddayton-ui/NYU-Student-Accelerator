"""Syllabus PDF parser — extracts structured data from downloaded PDFs.

Uses pdfplumber for text extraction, then Claude for structured parsing.
Output: course topics, weekly schedule, assignments, grading, textbooks.
"""

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Optional

import httpx
import pdfplumber
from pydantic import BaseModel

logger = logging.getLogger(__name__)

# Local-only LLM. The shim defaults (set in docker-compose) point at
# vllm-coder serving qwen3-coder-30b on the host's :8000.
LOCAL_LLM_URL = os.environ.get("QWEN_URL", "http://172.17.0.1:8000/v1")
LOCAL_LLM_MODEL = os.environ.get("QWEN_MODEL", "qwen3-coder-30b")
# Kept only as a kill-switch — if a future caller hard-codes Anthropic we
# fall through to the text-only basic_extraction below.
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

DATA_DIR = Path("/tmp/dio-nyu-syllabi/pdfs")
DATA_DIR.mkdir(parents=True, exist_ok=True)


# --- Pydantic models for parsed syllabus ---

class WeeklyTopic(BaseModel):
    week: int
    topic: str
    readings: Optional[str] = None

class Assignment(BaseModel):
    name: str
    type: str  # "homework" | "project" | "exam" | "paper" | "presentation" | "quiz"
    weight: Optional[float] = None  # percentage of grade
    due_date: Optional[str] = None

class ParsedSyllabus(BaseModel):
    course_code: str
    course_title: str
    instructor: Optional[str] = None
    term: Optional[str] = None
    description: Optional[str] = None
    learning_objectives: list[str] = []
    weekly_topics: list[WeeklyTopic] = []
    assignments: list[Assignment] = []
    grading_breakdown: dict[str, float] = {}  # {"Midterm": 25.0, "Final": 35.0}
    textbooks: list[str] = []
    prerequisites: list[str] = []
    office_hours: Optional[str] = None
    topics_covered: list[str] = []  # flat list for DAG building


def extract_text_from_pdf(pdf_path: str) -> str:
    """Extract all text from a PDF using pdfplumber."""
    text = ""
    try:
        with pdfplumber.open(pdf_path) as pdf:
            for page in pdf.pages:
                page_text = page.extract_text()
                if page_text:
                    text += page_text + "\n\n"
    except Exception as e:
        logger.error(f"PDF extraction failed for {pdf_path}: {e}")
    return text


async def parse_syllabus_pdf(pdf_path: str, course_code: str = "") -> Optional[ParsedSyllabus]:
    """Parse a syllabus PDF into structured data using pdfplumber + Claude."""
    text = extract_text_from_pdf(pdf_path)
    if not text or len(text) < 100:
        logger.warning(f"PDF too short or empty: {pdf_path}")
        return None

    # Truncate to ~8K chars (most syllabi are 3-15 pages)
    text_truncated = text[:8000]

    prompt = f"""Parse this university syllabus and extract structured data. Return ONLY valid JSON.

{text_truncated}

Return this JSON structure:
{{
  "course_code": "{course_code or 'extracted from text'}",
  "course_title": "...",
  "instructor": "...",
  "term": "Fall 2025 etc",
  "description": "1-2 sentence course description",
  "learning_objectives": ["objective1", "objective2"],
  "weekly_topics": [{{"week": 1, "topic": "Introduction to...", "readings": "Ch 1-2"}}],
  "assignments": [{{"name": "Midterm", "type": "exam", "weight": 25.0, "due_date": "Week 8"}}],
  "grading_breakdown": {{"Midterm": 25.0, "Final": 35.0, "Homework": 20.0, "Participation": 20.0}},
  "textbooks": ["Author - Title (Year)"],
  "prerequisites": ["CSCI-UA 101"],
  "office_hours": "Tue/Thu 2-3pm, Room 402",
  "topics_covered": ["data structures", "algorithms", "complexity analysis"]
}}

The topics_covered field should be a flat list of all distinct topics/concepts taught in the course.
If information is not found, use null or empty arrays. Never make up data."""

    # Local-only call: OpenAI-compatible /chat/completions on vllm-coder.
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                f"{LOCAL_LLM_URL.rstrip('/')}/chat/completions",
                json={
                    "model": LOCAL_LLM_MODEL,
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": 4096,
                    "temperature": 0.1,
                    # Qwen 3.x thinking traces would leak into the JSON output.
                    "chat_template_kwargs": {"enable_thinking": False},
                },
            )
            resp.raise_for_status()
            data = resp.json()

        text_resp = (data["choices"][0]["message"]["content"] or "").strip()
        if text_resp.startswith("```"):
            text_resp = text_resp.split("```")[1]
            if text_resp.startswith("json"):
                text_resp = text_resp[4:]

        raw = json.loads(text_resp)
        return ParsedSyllabus(**raw)

    except Exception as e:
        logger.error(f"local-LLM syllabus parsing failed: {e}")
        return _basic_extraction(text_truncated, course_code)


def _basic_extraction(text: str, course_code: str) -> ParsedSyllabus:
    """Fallback: regex-based extraction when Claude is unavailable."""
    # Try to find course title
    title_match = re.search(r'(?:course|class)\s*(?:title|name)\s*[:：]\s*(.+)', text, re.I)
    title = title_match.group(1).strip() if title_match else ""

    # Find instructor
    instructor_match = re.search(r'(?:instructor|professor|teacher)\s*[:：]\s*(.+)', text, re.I)
    instructor = instructor_match.group(1).strip() if instructor_match else None

    # Find prerequisite course codes
    prereqs = re.findall(r'[A-Z]{2,6}-[A-Z]{2,4}\s*\d{3,4}', text)

    return ParsedSyllabus(
        course_code=course_code,
        course_title=title,
        instructor=instructor,
        prerequisites=list(set(prereqs)),
    )


def write_syllabus_to_neo4j(syllabus: ParsedSyllabus, pdf_path: str) -> None:
    """Stubbed during the Neo4j → FalkorDB migration.

    The original implementation wrote Course/Topic/Textbook nodes to a single
    global Neo4j graph. Under per-student FalkorDB isolation, this function
    needs a `student_email` parameter and a redesign of the schema (each
    student owns their own copy of LMSCourse-related nodes, with no shared
    Course/Topic catalog). It has no current callers, so the migration leaves
    it stubbed rather than guess at the new shape.
    """
    raise NotImplementedError(
        "write_syllabus_to_neo4j is disabled pending a per-student redesign. "
        "Add a `student_email: str` parameter and use `get_student_graph(email)`."
    )
