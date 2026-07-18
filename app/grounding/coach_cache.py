"""Coach Q/A cache + thumbs feedback.

Generation (2 LLM calls: draft + faithfulness judge) is the expensive part of a
Coach answer. When the SAME question is asked again under the SAME grounding, we
can return the stored answer instead of regenerating — much cheaper on the single
4090.

Cache key (sha256) folds in everything the answer depends on, so a hit is a true
equivalent, never a leak:
    email  |  sorted(active source keys)  |  normalised question

- ``email`` scopes to the student → a cached answer grounded in one student's own
  coursework can never surface for another (isolation preserved).
- the source signature means unchecking the Orthodox Fathers yields a different
  key, so you never get a stale answer that cited a now-disabled source.
- only GROUNDED + FAITHFUL, non-abstained answers are stored; a 👎 marks the entry
  so the next ask regenerates instead of serving the disliked answer.

Follow-ups (non-empty history) are never cached — the answer depends on the prior
turns, not the question alone. Feedback is logged to ``coach_feedback`` for signal.
"""
from __future__ import annotations

import hashlib
import logging
import re

logger = logging.getLogger(__name__)

_CACHE = "coach_qa_cache"
_FEEDBACK = "coach_feedback"


def _db():
    from app.mongo_driver import get_db
    return get_db()


def normalise(q: str) -> str:
    return re.sub(r"\s+", " ", (q or "").strip().lower())


def make_key(email: str, source_keys: list[str], question: str) -> str:
    # v2: intent routing landed — planning-shaped questions used to be cached
    # with chunk-grounded answers; the namespace bump retires those entries.
    sig = f"v2|{email}|{','.join(sorted(source_keys))}|{normalise(question)}"
    return hashlib.sha256(sig.encode("utf-8")).hexdigest()


async def get(key: str) -> dict | None:
    try:
        return await _db()[_CACHE].find_one({"_id": key})
    except Exception as e:
        logger.warning("[coach cache] get failed: %s", e)
        return None


async def put(key: str, email: str, question: str,
              source_keys: list[str], payload: dict) -> None:
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    try:
        from app.schema.tenant_keys import tenant_stamp
        await _db()[_CACHE].update_one(
            {"_id": key},
            {"$set": {"email": email, **(await tenant_stamp(email)),
                      "question": question,
                      "sources": sorted(source_keys), "payload": payload,
                      "faithfulness": payload.get("faithfulness"),
                      "updated_at": now, "rating": None},
             "$setOnInsert": {"created_at": now},
             "$inc": {"stores": 1}},
            upsert=True)
    except Exception as e:
        logger.warning("[coach cache] put failed: %s", e)


async def bump_hit(key: str) -> None:
    from datetime import datetime, timezone
    try:
        await _db()[_CACHE].update_one(
            {"_id": key},
            {"$inc": {"hits": 1}, "$set": {"last_hit_at": datetime.now(timezone.utc)}})
    except Exception as e:
        logger.warning("[coach cache] bump_hit failed: %s", e)


async def record_feedback(qa_id: str, rating: str, email: str) -> None:
    """Rating ∈ {'up','down'}. Marks the cache entry (a 'down' forces the next
    ask to regenerate) and appends an immutable feedback event for analytics."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    try:
        if qa_id:
            await _db()[_CACHE].update_one(
                {"_id": qa_id}, {"$set": {"rating": rating, "rating_at": now}})
        from app.schema.tenant_keys import tenant_stamp
        await _db()[_FEEDBACK].insert_one(
            {"qa_id": qa_id, "email": email, **(await tenant_stamp(email)),
             "rating": rating, "at": now})
    except Exception as e:
        logger.warning("[coach cache] record_feedback failed: %s", e)
