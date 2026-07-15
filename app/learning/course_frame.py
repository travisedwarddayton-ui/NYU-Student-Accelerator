"""Per-course tutoring frame — the persona/stance/deliverables that give a
course's tutor its specific, engaged character.

The adaptive tutor felt great for Introduction to Song Analysis because it
had a rich, opinionated, subject-specific frame, while every other course
fell back to a bland generic one. This module gives EVERY course a frame of
that calibre, derived from the course's own data (subject, its real
concepts, its actual deliverables) — Qwen-synthesised once and cached on a
content hash, so all course agents share the same engaged stance without a
hand-written frame per course.

A few courses keep hand-tuned frames (they're already dialled in); the rest
are generated from data instead of defaulting to generic prose.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone

from app.neo4j_driver import get_student_graph
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

_COLLECTION = "course_frame_cache"
_PROMPT_VERSION = "v4"  # v4: second-person persona, no "students"

# No hardcoded per-course frames — every course's frame is synthesised from
# its own data (see frame_for_course).  _DEFAULT_FRAME is only the
# synthesis-failure fallback.
_DEFAULT_FRAME = {
    "persona": (
        "a course tutor who teaches strictly from this course's own materials. "
        "You explain at the right level, check understanding, and connect ideas "
        "to what the student is graded on."
    ),
    "deliverables": ["the upcoming graded work"],
    "stance": (
        "Ground every claim in the course material, name what the student "
        "doesn't yet have solid, and always end with one forward step."
    ),
}


def _content_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[_COLLECTION]


async def _load_cached(course_lms_id: str, h: str) -> dict | None:
    try:
        doc = await _coll().find_one({"_id": f"{course_lms_id}:{h}"})
        if doc and doc.get("frame"):
            return doc["frame"]
    except Exception as e:
        logger.debug("course frame cache read failed: %s", e)
    return None


async def _save_cached(course_lms_id: str, h: str, frame: dict) -> None:
    try:
        await _coll().update_one(
            {"_id": f"{course_lms_id}:{h}"},
            {"$set": {"course_lms_id": course_lms_id, "content_hash": h,
                      "frame": frame, "created_at": datetime.now(timezone.utc)}},
            upsert=True)
    except Exception as e:
        logger.debug("course frame cache write failed: %s", e)


def _gather_course_signals(email: str, course_lms_id: str,
                           course_title: str) -> dict:
    g = get_student_graph(email)
    sig: dict = {"title": course_title}
    try:
        rows = g.query(
            "MATCH (c:LMSCourse {lms_id:$cid})-[:COVERS]->(k:LMSConcept) "
            "RETURN k.name AS n ORDER BY coalesce(k.mention_count,1) DESC LIMIT 18",
            {"cid": course_lms_id}).result_set or []
        sig["concepts"] = [n for (n,) in rows if n]
    except Exception:
        sig["concepts"] = []
    try:
        rows = g.query(
            "MATCH (c:LMSCourse {lms_id:$cid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment) "
            "RETURN DISTINCT a.title AS t LIMIT 14", {"cid": course_lms_id}).result_set or []
        # dedupe near-identical titles, keep order
        seen, dl = set(), []
        for (t,) in rows:
            key = (t or "").strip().lower()
            if t and key not in seen:
                seen.add(key); dl.append(t)
        sig["assignments"] = dl[:10]
    except Exception:
        sig["assignments"] = []
    # A few excerpts of the actual material so the frame captures what the
    # course really sounds like (its lens), not just concept labels.
    try:
        from app.homework.retrieval import course_excerpts
        sig["excerpts"] = course_excerpts(email=email, course_lms_id=course_lms_id, k=5)
    except Exception:
        sig["excerpts"] = []
    return sig


_SYNTH_SYSTEM = """/no_think
You write the tutoring "frame" for ONE specific college course — the stance a
good tutor for THIS subject would take. Make it specific and opinionated to
the subject, not generic. Ground it in the concepts and assignments given.

Output ONLY JSON:
{
  "persona": "1-2 sentences describing the STUDENT'S TUTOR for this subject,
              written in the SECOND PERSON: 'You are a … who guides YOU through
              …'. Refer to the learner only as 'you'/'your' — the word
              'students' (or 'the student'/'learners') must NOT appear. Channel
              the course's rigor and lens, but the tutor is NOT the professor:
              never write 'you are Professor X' or name the instructors as the
              speaker. Concrete to the discipline, not 'a helpful tutor'.",
  "stance":  "1-2 sentences: the core teaching philosophy for THIS subject —
              what to always push the student toward. Opinionated.",
  "deliverables": ["2-4 of the course's REAL graded things, taken from the
              assignment titles given (cleaned up, human phrasing)"]
}
No reasoning, no code fences."""


async def _synthesize_frame(course_title: str, signals: dict) -> dict | None:
    excerpts = signals.get("excerpts") or []
    excerpt_block = ("\nExcerpts from the actual course material (the real lens "
                     "/ voice of this course):\n" + "\n".join(f"- {e}" for e in excerpts)
                     if excerpts else "")
    user = (
        f"Course: {course_title}\n"
        f"Key concepts it covers: {', '.join(signals.get('concepts') or []) or '(none indexed)'}\n"
        f"Its assignments: {', '.join(signals.get('assignments') or []) or '(none)'}\n"
        f"{excerpt_block}\n\n"
        "Write the frame, grounded in what the material above actually shows "
        "this course is about. Return ONLY the JSON."
    )
    try:
        b = await chat_json([{"role": "system", "content": _SYNTH_SYSTEM},
                             {"role": "user", "content": user}],
                            max_tokens=420, temperature=0.4)
    except QwenError as e:
        logger.debug("frame synthesis failed: %s", e)
        return None
    if not isinstance(b, dict) or not (b.get("persona") and b.get("stance")):
        return None
    dl = [d for d in (b.get("deliverables") or []) if isinstance(d, str) and d.strip()]
    return {"persona": b["persona"].strip(), "stance": b["stance"].strip(),
            "deliverables": dl[:4] or _DEFAULT_FRAME["deliverables"]}


async def frame_for_course(email: str, course_lms_id: str,
                           course_title: str) -> dict:
    """The tutoring frame for a course. Hand-tuned where we have one, else a
    data-derived frame synthesised from the course's concepts + assignments
    (cached on a content hash). Always returns a usable frame."""
    if not course_lms_id:
        return _DEFAULT_FRAME
    signals = _gather_course_signals(email, course_lms_id, course_title)
    h = _content_hash({"v": _PROMPT_VERSION, "sig": signals})
    cached = await _load_cached(course_lms_id, h)
    if cached:
        return cached
    frame = await _synthesize_frame(course_title, signals)
    if not frame:
        return _DEFAULT_FRAME
    await _save_cached(course_lms_id, h, frame)
    return frame
