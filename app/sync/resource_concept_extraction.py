"""Concept extraction from :LMSResource chunks — defect-recovery sweep.

The langgraph defect this addresses: ContentExtractor's chunk-write
step and its concept-extraction step are separate; if concept
extraction failed (Qwen unavailable, rate-limit, schema parse error),
chunks landed without concepts.  Audit found 4 courses for the
current student with chunks > 0 and concepts = 0 — including Vocal
Performance Chorale with 104 chunks and a 51-chunk Wasserman course.

This sweep scans every :LMSResource that has :HAS_CHUNK edges, asks
Qwen to extract topical concepts from the concatenated chunk text,
MERGEs :LMSConcept nodes onto the parent course, links the resource
via :MENTIONS, and projects each concept as :LMSChunk via
agent_projection.

Same shape and idempotency contract as announcement_concept_extraction
— Mongo tombstone keyed on (student_email, resource_id, chunks_hash)
so re-runs skip unchanged resources.  Hooked into post_auth_graph
after announcement_concept_extraction.

This is *recovery*, not the canonical path.  The right fix long-term
is to make ContentExtractor's concept step crash-fail and surface so
we don't end up with chunks-without-concepts state.  Tracked
separately.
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

_COLLECTION = "resource_concept_runs"
_MAX_INPUT_CHARS = 6000


SYSTEM = """/no_think
You are reading a course resource (assembled from its indexed chunks)
and extracting the topical concepts a student should connect it to.

Output ONLY a JSON object:
  {
    "concepts": [
      {
        "name": "<2-4 word noun phrase, Title-Cased>",
        "description": "<5-12 word phrase grounded in the resource>"
      }
    ]
  }

Rules:
- 1 to 6 concepts per resource.  Quality over quantity.
- Skip pure administrivia.  Only emit concepts that name SUBJECT
  MATTER, methods, named works, frameworks, or repertoire pieces.
- Names are short topical labels ("Schenkerian Analysis", "Bass
  Pedagogy", "SATB Choral Texture") not full sentences.
- description grounds the concept in this resource.
- No reasoning, no preamble, no code fences."""


def _name_key(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return s or "untitled"


def _chunks_hash(texts: list[str]) -> str:
    h = hashlib.sha256()
    for t in texts:
        h.update((t or "").encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


def _coll():
    from app.mongo_driver import get_db
    return get_db()[_COLLECTION]


async def _tombstone_get(student_email: str, resource_id: str) -> dict | None:
    return await _coll().find_one(
        {"_id": f"{student_email}:{resource_id}"})


async def _tombstone_set(student_email: str, resource_id: str,
                         chunks_hash_value: str, concepts_n: int) -> None:
    from app.schema.tenant_keys import tenant_stamp
    await _coll().update_one(
        {"_id": f"{student_email}:{resource_id}"},
        {"$set": {
            **(await tenant_stamp(student_email)),
            "resource_id": resource_id,
            "chunks_hash": chunks_hash_value,
            "concepts_extracted": concepts_n,
            "extracted_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )


async def extract_resource_concepts(
    student_email: str,
    course_lms_id: str | None = None,
) -> dict:
    """For each resource with chunks but no derived concepts (or
    drifted chunks), extract concepts via Qwen and write them.

    When course_lms_id is set, scope the sweep to one course — same
    idempotency contract, just narrower query."""
    graph = get_student_graph(student_email)

    cypher = (
        "MATCH (c:LMSCourse {student_email: $email})"
        "  -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->"
        "  (r:LMSResource {student_email: $email})"
        "  -[:HAS_CHUNK]->(ch:LMSChunk) "
    )
    params: dict = {"email": student_email}
    if course_lms_id:
        cypher += "WHERE c.lms_id = $cid "
        params["cid"] = course_lms_id
    cypher += (
        "WITH c, r, ch ORDER BY ch.id "
        "RETURN coalesce(r.resource_id, r.id) AS rid, "
        "       coalesce(c.lms_id, '') AS cid, "
        "       coalesce(c.code, '') AS code, "
        "       coalesce(r.title, '') AS title, "
        "       collect(ch.text) AS chunk_texts"
    )
    rows = graph.query(cypher, params).result_set

    processed = 0
    skipped = 0
    total_concepts = 0
    project_records: list[ProjectionRecord] = []
    seen_concept_keys: set[tuple[str, str]] = set()  # (cid, name_key)

    for r in rows:
        rid, cid, course_code, title, chunk_texts = r
        if not rid or not cid:
            continue
        # Skip resources that are projection chunks themselves; only
        # operate on real content chunks.
        body = "\n\n".join(t for t in (chunk_texts or []) if t)
        body = body[:_MAX_INPUT_CHARS].strip()
        if len(body) < 200:
            continue

        ch_hash = _chunks_hash(chunk_texts)
        tomb = await _tombstone_get(student_email, rid)
        if tomb and tomb.get("chunks_hash") == ch_hash:
            skipped += 1
            continue

        processed += 1
        try:
            data = await chat_json(
                [{"role": "system", "content": SYSTEM},
                 {"role": "user", "content":
                  f"Resource title: {title}\n\nIndexed content:\n{body}"}],
                max_tokens=800, temperature=0.2,
            )
        except QwenError as e:
            logger.warning("[res-concepts] qwen error for %s: %s", rid, e)
            continue

        raw_concepts = (data or {}).get("concepts", []) if isinstance(data, dict) else []
        kept = 0
        now = datetime.now(timezone.utc).isoformat()
        for ent in raw_concepts[:6]:
            name = (ent.get("name") or "").strip()[:80]
            description = (ent.get("description") or "").strip()[:200]
            if not name:
                continue
            nkey = _name_key(name)
            try:
                graph.query(
                    "MATCH (c:LMSCourse "
                    "  {lms_id: $cid, student_email: $email}) "
                    "MATCH (r:LMSResource) WHERE coalesce(r.resource_id, r.id) = $rid "
                    "  AND r.student_email = $email "
                    "MERGE (k:LMSConcept "
                    "  {name_key: $nkey, course_lms_id: $cid, "
                    "   student_email: $email}) "
                    "  ON CREATE SET k.name = $name, "
                    "    k.description = $description, "
                    "    k.created_at = $now, k.mention_count = 1, "
                    "    k.last_seen_at = $now, "
                    "    k.source_origin = 'resource' "
                    "  ON MATCH SET k.mention_count = "
                    "    coalesce(k.mention_count, 0) + 1, "
                    "    k.last_seen_at = $now "
                    "MERGE (r)-[:MENTIONS]->(k) "
                    "MERGE (c)-[:HAS_CONCEPT]->(k)",
                    {"cid": cid, "rid": rid, "email": student_email,
                     "nkey": nkey, "name": name,
                     "description": description, "now": now},
                )
                kept += 1
                total_concepts += 1
                if (cid, nkey) not in seen_concept_keys:
                    seen_concept_keys.add((cid, nkey))
                    project_records.append(ProjectionRecord(
                        source_kind="lms_concept_from_resource",
                        source_node_label="LMSConcept",
                        source_node_key_prop="name_key",
                        source_node_id=nkey,
                        text=(f"Concept · {course_code or cid} · "
                              f"{name}"
                              + (f" — {description}" if description else "")),
                    ))
            except Exception as e:
                logger.warning("[res-concepts] concept write failed: %s", e)

        await _tombstone_set(student_email, rid, ch_hash, kept)

    projected = 0
    if project_records:
        try:
            projected = await project_batch(
                graph, student_email=student_email,
                records=project_records,
            )
        except Exception as e:
            logger.warning("[res-concepts] projection batch failed: %s", e)

    logger.info(
        "[res-concepts:%s] processed=%d skipped=%d concepts=%d projected=%d",
        student_email, processed, skipped, total_concepts, projected)
    return {
        "processed": processed,
        "skipped_unchanged": skipped,
        "concepts_written": total_concepts,
        "projected": projected,
    }
