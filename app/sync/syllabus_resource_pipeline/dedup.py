"""Global URL-level dedup via MongoDB.

The same URL referenced by hundreds of syllabi across the cohort gets
fetched + embedded ONCE. Subsequent syllabi that reference it just link
to the existing extracted resource. This is the lever that makes the
pipeline tractable at 10k students.

Collection shape (`syllabus_external_resources`):
  _id           : sha256(url)
  url           : str
  title         : str
  kind          : "url" | "book" | "video" | "other"
  content_hash  : str  — sha256 of extracted text, lets us detect drift
  content_type  : str  — application/pdf, text/html, etc.
  char_count    : int
  chunks        : int
  first_seen_at, first_seen_student, first_seen_syllabus
  last_fetched_at
  reference_count : int — how many syllabi reference this URL
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

COLLECTION = "syllabus_external_resources"


def url_key(url: str) -> str:
    return hashlib.sha256((url or "").strip().lower().encode("utf-8")).hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[COLLECTION]


async def get_existing(url: str) -> dict | None:
    return await _coll().find_one({"_id": url_key(url)})


async def record_resource(
    url: str, *, title: str, kind: str,
    content_hash: str | None, content_type: str | None,
    char_count: int, chunks: int,
    source_student_email: str, source_syllabus_id: str,
) -> None:
    coll = _coll()
    key = url_key(url)
    now = datetime.now(timezone.utc)
    await coll.update_one(
        {"_id": key},
        {
            "$set": {
                "url": url, "title": title, "kind": kind,
                "content_hash": content_hash, "content_type": content_type,
                "char_count": char_count, "chunks": chunks,
                "last_fetched_at": now,
            },
            "$inc": {"reference_count": 1},
            "$setOnInsert": {
                "first_seen_at": now,
                "first_seen_student": source_student_email,
                "first_seen_syllabus": source_syllabus_id,
            },
        },
        upsert=True,
    )


async def ensure_indexes() -> None:
    coll = _coll()
    await coll.create_index("url", unique=False)
    await coll.create_index("last_fetched_at")
