"""Concept extraction for the Populi (flat) course graph.

The Populi ingest (``populi/sync_all_graph.py``) builds a FLAT topology —
``(:LMSCourse)-[:HAS_RESOURCE]->(:LMSResource)-[:HAS_CHUNK]->(:LMSChunk)`` with no
module hierarchy — and historically did NOT stamp the ``student_email`` belt
property on those nodes, nor run any concept extraction. So the Coach, which
reads a canonical ``:Concept {student_email}`` layer, had nothing to read.

This node closes that gap on every sync, purely additively (nothing is rebuilt
or deleted):

  1. **Belt self-heal** — stamp ``student_email`` on Course/Resource/Chunk that
     lack it. The graph is already physically per-student isolated, so this only
     restores the documented "Student as root" belt-and-suspenders property that
     the concept writers + Coach queries filter on. Idempotent.
  2. **Per-resource concept extraction** — concatenate a resource's chunks, ask
     Qwen for topical concepts, and write the FULL chain the Coach reads via
     ``material_extractor._write_concepts`` (``:LMSConcept`` + ``:Concept`` +
     ``COVERS`` + ``CANONICALIZES_AS`` + ``MENTIONS``).
  3. **Idempotency** — Mongo tombstone keyed on (student_email, resource_id,
     chunks_hash) in the shared ``resource_concept_runs`` collection; an
     unchanged resource is skipped without re-hitting the LLM. A Qwen failure
     leaves the tombstone unset so the resource is retried on the next sync.

The selection path uses a whitelisted multi-type variable-length hop
(``HAS_MODULE|HAS_ITEM|HAS_RESOURCE``), so this same node also covers the
module-nested D2L/Canvas topology — one code path, both LMS shapes.
"""
from __future__ import annotations

import logging

from app.neo4j_driver import get_student_graph
from app.qwen import chat_json, QwenError
from app.sync.material_extractor import _write_concepts
# Reuse the coursework extractor's prompt + idempotency machinery verbatim so
# there is one contract, not a fork.
from app.sync.resource_concept_extraction import (
    SYSTEM,
    _MAX_INPUT_CHARS,
    _chunks_hash,
    _tombstone_get,
    _tombstone_set,
)

logger = logging.getLogger(__name__)


async def _heal_belt(graph, student_email: str) -> int:
    """Stamp the student_email belt on nodes the Populi ingest left without it.
    Additive + idempotent — restores the 'Student as root' invariant that every
    concept writer and Coach query filters on."""
    res = graph.query(
        "MATCH (n) "
        "WHERE (n:LMSCourse OR n:LMSResource OR n:LMSChunk) "
        "  AND n.student_email IS NULL "
        "SET n.student_email = $email "
        "RETURN count(n)",
        {"email": student_email},
    ).result_set
    return res[0][0] if res else 0


async def extract_populi_concepts(student_email: str) -> dict:
    """Build the concept layer for a Populi-ingested student graph.

    Safe to run on every sync: belt-heal is idempotent, and each resource is
    guarded by a content-hash tombstone. Returns a summary dict."""
    graph = get_student_graph(student_email)

    healed = await _heal_belt(graph, student_email)
    if healed:
        logger.info("[populi-concepts:%s] belt self-heal stamped student_email on %d nodes",
                    student_email, healed)

    rows = graph.query(
        "MATCH (c:LMSCourse {student_email: $email})"
        "  -[:HAS_MODULE|HAS_ITEM|HAS_RESOURCE*1..4]->"
        "  (r:LMSResource)-[:HAS_CHUNK]->(ch:LMSChunk) "
        # Canonical chunk order for the content hash: ch.idx. (Was ch.id — a
        # property that doesn't exist → undefined order → unstable hashes and
        # guaranteed misses against the institution replay cache.)
        "WITH c, r, ch ORDER BY ch.idx "
        "RETURN coalesce(r.lms_id, r.resource_id, r.id) AS rid, "
        "       c.lms_id AS cid, "
        "       coalesce(r.name, r.title, '') AS title, "
        "       collect(ch.text) AS texts",
        {"email": student_email},
    ).result_set

    # Institution replay cache: extraction runs ONCE per (institution,
    # content_hash) — a second student with identical content replays the
    # cached concepts through the same writer, zero LLM calls (§4e).
    from app.grounding.corpus_dedup import concept_cache_get, concept_cache_set
    from app.grounding.institution import resolve_institution_id
    inst = await resolve_institution_id(student_email)

    processed = 0
    skipped = 0
    replayed = 0
    failed = 0
    total_concepts = 0

    for rid, cid, title, texts in rows:
        if not rid or not cid:
            continue
        body = "\n\n".join(t for t in (texts or []) if t)
        body = body[:_MAX_INPUT_CHARS].strip()
        if len(body) < 200:                       # front matter / stub — nothing to extract
            continue

        ch_hash = _chunks_hash(texts)
        tomb = await _tombstone_get(student_email, rid)
        if tomb and tomb.get("chunks_hash") == ch_hash:
            skipped += 1
            continue

        cached = await concept_cache_get(inst, ch_hash)
        if cached is not None:
            try:
                if cached:
                    _write_concepts(
                        course_lms_id=cid, material_id=rid,
                        student_email=student_email, summary=title,
                        concepts=cached, prerequisites=[],
                        learning_objectives=[], material_kind="resource",
                    )
                await _tombstone_set(student_email, rid, ch_hash, len(cached))
                replayed += 1
                total_concepts += len(cached)
                continue
            except Exception as e:
                logger.warning("[populi-concepts:%s] cache replay failed for %s: %s"
                               " — falling through to extraction",
                               student_email, rid, e)

        try:
            data = await chat_json(
                [{"role": "system", "content": SYSTEM},
                 {"role": "user", "content": f"Resource title: {title}\n\nIndexed content:\n{body}"}],
                max_tokens=800, temperature=0.2,
            )
        except QwenError as e:
            # leave the tombstone unset → retried next sync (no permanent gap)
            logger.warning("[populi-concepts:%s] qwen error for %s: %s", student_email, rid, e)
            failed += 1
            continue

        raw = (data or {}).get("concepts", []) if isinstance(data, dict) else []
        concepts = [
            {"name": (c.get("name") or "").strip()[:80],
             "description": (c.get("description") or "").strip()[:200]}
            for c in raw[:6] if (c.get("name") or "").strip()
        ]
        if concepts:
            try:
                _write_concepts(
                    course_lms_id=cid, material_id=rid, student_email=student_email,
                    summary=title, concepts=concepts, prerequisites=[],
                    learning_objectives=[], material_kind="resource",
                )
            except Exception as e:
                logger.warning("[populi-concepts:%s] concept write failed for %s: %s",
                               student_email, rid, e)
                failed += 1
                continue

        await _tombstone_set(student_email, rid, ch_hash, len(concepts))
        await concept_cache_set(inst, ch_hash, concepts)
        processed += 1
        total_concepts += len(concepts)

    result = {
        "belt_healed": healed,
        "processed": processed,
        "skipped_unchanged": skipped,
        "replayed_from_cache": replayed,
        "failed": failed,
        "concepts_written": total_concepts,
    }
    logger.info("[populi-concepts:%s] %s", student_email, result)
    return result
