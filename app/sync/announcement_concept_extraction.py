"""Concept extraction from :LMSAnnouncement bodies.

For courses where the agent service captured only announcements (no
syllabus, no modules, no resources), the existing :LMSConcept layer
stays empty because ContentExtractor only runs on :LMSResource bodies.
The course-detail view then reports "no concepts indexed yet" and
the engineered course plan has nothing to anchor against — even when
the announcements themselves carry rich topical content.

This sweep closes that gap: per :LMSAnnouncement with body text, Qwen
extracts a small list of topical concepts (topic name + 5-12 word
why) and we MERGE :LMSConcept nodes onto the parent :LMSCourse.  Each
concept is then projected as a :LMSChunk via agent_projection so
semantic retrieval picks it up uniformly with materials-derived
concepts.

Idempotent via Mongo tombstone keyed on
  (student_email, announcement_lms_id, body_hash)
so re-runs skip unchanged announcements at zero LLM cost.

Hooked into post_auth_graph after discussion_deadlines.

Cost: ~5-15 announcements per course on average, ~3 s per Qwen call.
Most return 1-3 concepts each.  Per-student wall time: ~30-90 s.
For 10k students this is ~100-250 hours of GPU time as a background
sweep — acceptable for the value (every course gets at least
*something* indexed).
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timezone

from app.graph.agent_projection import ProjectionRecord, project_batch
from app.neo4j_driver import get_student_graph
from app.qwen import chat_json, QwenError

logger = logging.getLogger(__name__)

_COLLECTION = "announcement_concept_runs"
_MAX_INPUT_CHARS = 4000


SYSTEM = """/no_think
You are reading a single course announcement and extracting the
topical concepts a student should connect it to.

Output ONLY a JSON object:
  {
    "concepts": [
      {
        "name": "<2-4 word noun phrase, Title-Cased>",
        "description": "<5-12 word phrase grounded in the announcement>"
      }
    ]
  }

Rules:
- 0 to 4 concepts per announcement.  Quality over quantity.
- Skip pure administrivia (room changes, due-date reminders, "see you
  in class").  Only emit concepts that name SUBJECT MATTER, methods,
  or named works/people/frameworks.
- Names are short topical labels ("Imperfection Practice",
  "Steinhardt Vocal Method", "Schenkerian Analysis") not full
  sentences.
- description is a brief grounding phrase from the announcement,
  not a definition.
- If the announcement is purely administrative, return {"concepts": []}.
- No reasoning, no preamble, no code fences."""


def _name_key(name: str) -> str:
    """Same shape as ContentExtractor: lowercase, non-alphanum → '-'."""
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s or "untitled"


def _body_hash(body: str) -> str:
    return hashlib.sha256((body or "").encode("utf-8")).hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[_COLLECTION]


async def _tombstone_get(student_email: str, ann_lms_id: str) -> dict | None:
    return await _coll().find_one(
        {"_id": f"{student_email}:{ann_lms_id}"})


async def _tombstone_set(student_email: str, ann_lms_id: str,
                         body_hash_value: str, concepts_n: int) -> None:
    await _coll().update_one(
        {"_id": f"{student_email}:{ann_lms_id}"},
        {"$set": {
            "student_email": student_email,
            "announcement_lms_id": ann_lms_id,
            "body_hash": body_hash_value,
            "concepts_extracted": concepts_n,
            "extracted_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )


async def extract_announcement_concepts(
    student_email: str,
    course_lms_id: str | None = None,
) -> dict:
    """Sweep every :LMSAnnouncement for the student, extract concepts,
    MERGE :LMSConcept onto the course, project as :LMSChunk.

    When course_lms_id is set, the sweep is scoped to a single course —
    used by course_sync_graph so a course-scoped re-sync doesn't iterate
    every announcement for the student."""
    graph = get_student_graph(student_email)
    cypher = (
        "MATCH (c:LMSCourse {student_email: $email})"
        "  -[:HAS_ANNOUNCEMENT]->(a:LMSAnnouncement) "
    )
    params: dict = {"email": student_email}
    if course_lms_id:
        cypher += "WHERE c.lms_id = $cid "
        params["cid"] = course_lms_id
    cypher += (
        "RETURN a.lms_id, "
        "       coalesce(c.lms_id, '') AS course_lms_id, "
        "       coalesce(c.code, '') AS course_code, "
        "       coalesce(a.title, '') AS title, "
        "       coalesce(a.body, '') AS body"
    )
    rows = graph.query(cypher, params).result_set

    processed = 0
    skipped = 0
    total_concepts = 0
    project_records: list[ProjectionRecord] = []
    seen_concept_keys: set[tuple[str, str]] = set()  # (course_lms_id, name_key)

    for r in rows:
        ann_lms_id, course_lms_id, course_code, title, body = r
        if not ann_lms_id or not course_lms_id:
            continue
        body = (body or "").strip()[:_MAX_INPUT_CHARS]
        if len(body) < 80:
            continue

        bh = _body_hash(body)
        tomb = await _tombstone_get(student_email, ann_lms_id)
        if tomb and tomb.get("body_hash") == bh:
            skipped += 1
            continue

        processed += 1
        try:
            data = await chat_json(
                [{"role": "system", "content": SYSTEM},
                 {"role": "user", "content":
                  f"Announcement title: {title}\n\nBody:\n{body}"}],
                max_tokens=600, temperature=0.2,
            )
        except QwenError as e:
            logger.warning("[ann-concepts] qwen error for %s: %s",
                           ann_lms_id, e)
            continue

        raw_concepts = (data or {}).get("concepts", []) if isinstance(data, dict) else []
        kept_for_announcement: list[tuple[str, str]] = []
        now = datetime.now(timezone.utc).isoformat()

        for ent in raw_concepts[:4]:
            name = (ent.get("name") or "").strip()[:80]
            description = (ent.get("description") or "").strip()[:200]
            if not name:
                continue
            nkey = _name_key(name)
            try:
                graph.query(
                    "MATCH (c:LMSCourse "
                    "  {lms_id: $cid, student_email: $email}) "
                    "MATCH (a:LMSAnnouncement "
                    "  {lms_id: $aid, student_email: $email}) "
                    "MERGE (k:LMSConcept "
                    "  {name_key: $nkey, course_lms_id: $cid, "
                    "   student_email: $email}) "
                    "  ON CREATE SET k.name = $name, "
                    "    k.description = $description, "
                    "    k.created_at = $now, k.mention_count = 1, "
                    "    k.last_seen_at = $now, "
                    "    k.source_origin = 'announcement' "
                    "  ON MATCH SET k.mention_count = "
                    "    coalesce(k.mention_count, 0) + 1, "
                    "    k.last_seen_at = $now "
                    "MERGE (a)-[:MENTIONS]->(k) "
                    "MERGE (c)-[:HAS_CONCEPT]->(k)",
                    {"cid": course_lms_id, "aid": ann_lms_id,
                     "email": student_email, "nkey": nkey, "name": name,
                     "description": description, "now": now},
                )
                kept_for_announcement.append((nkey, name))
                if (course_lms_id, nkey) not in seen_concept_keys:
                    seen_concept_keys.add((course_lms_id, nkey))
                    project_records.append(ProjectionRecord(
                        source_kind="lms_concept_from_announcement",
                        source_node_label="LMSConcept",
                        source_node_key_prop="name_key",
                        source_node_id=nkey,
                        text=(f"Concept · {course_code or course_lms_id} · "
                              f"{name}"
                              + (f" — {description}" if description else "")),
                    ))
                total_concepts += 1
            except Exception as e:
                logger.warning("[ann-concepts] concept write failed: %s", e)

        await _tombstone_set(student_email, ann_lms_id, bh,
                             len(kept_for_announcement))

    projected = 0
    if project_records:
        try:
            projected = await project_batch(
                graph, student_email=student_email,
                records=project_records,
            )
        except Exception as e:
            logger.warning("[ann-concepts] projection batch failed: %s", e)

    logger.info("[ann-concepts:%s] processed=%d skipped=%d concepts=%d projected=%d",
                student_email, processed, skipped, total_concepts, projected)
    return {
        "processed": processed,
        "skipped_unchanged": skipped,
        "concepts_written": total_concepts,
        "projected": projected,
    }
