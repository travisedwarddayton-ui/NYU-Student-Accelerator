"""Mongo-backed dedup tombstones for the syllabus calendar pipeline.

Keyed on (student_email, syllabus_resource_id, content_hash) so a
re-run skips syllabi whose text hasn't changed since the last
extraction.  The content_hash captures source-text drift: if the
syllabus was edited (or re-chunked with a better PDF parser) the
hash changes and the pipeline re-extracts.

Collection shape (`syllabus_calendar_runs`):
  _id          : sha256(student_email + ':' + syllabus_resource_id)
  content_hash : sha256(concatenated syllabus chunk text)
  meetings     : int
  events       : int
  course_code  : str | None
  term         : str | None
  extracted_at : datetime
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

COLLECTION = "syllabus_calendar_runs"


def run_key(student_email: str, syllabus_resource_id: str) -> str:
    raw = f"{student_email}:{syllabus_resource_id}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def content_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[COLLECTION]


async def get_tombstone(student_email: str,
                        syllabus_resource_id: str) -> dict | None:
    return await _coll().find_one({"_id": run_key(student_email, syllabus_resource_id)})


async def record_tombstone(
    *, student_email: str, syllabus_resource_id: str,
    content_hash_value: str, meetings: int, events: int,
    course_code: str | None, term: str | None,
) -> None:
    coll = _coll()
    await coll.update_one(
        {"_id": run_key(student_email, syllabus_resource_id)},
        {
            "$set": {
                "student_email": student_email,
                "syllabus_resource_id": syllabus_resource_id,
                "content_hash": content_hash_value,
                "meetings": meetings,
                "events": events,
                "course_code": course_code,
                "term": term,
                "extracted_at": datetime.now(timezone.utc),
            },
        },
        upsert=True,
    )


async def ensure_indexes() -> None:
    coll = _coll()
    await coll.create_index("student_email")
    await coll.create_index("syllabus_resource_id")
    await coll.create_index("extracted_at")
