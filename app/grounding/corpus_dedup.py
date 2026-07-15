"""institution_corpus_langgraph — shared-corpus dedup + the gated choke point.
================================================================================

Implements the approved institution-level data model
(``docs/engineering/institution_level_data_model.md``): reading material is
stored/embedded/concept-extracted ONCE per (institution, content_hash) in a
``corpus_<institution_id>`` graph; each student's own graph carries only the
``ENTITLED_TO`` allow-list overlay. Isolation is the entitlement gate, not
physical duplication.

Fail-closed rule (HARD): dedup engages only when the institution resolves with
certainty — ``resolve_institution_id`` degenerates to the student's own email
(→ a private ``corpus_<email>``), so an unresolved tenant behaves exactly like
today. We never guess a tenant.

Pieces:

  retrieve_for_student(email, query)     THE single gated read path (§5).
      I1  allow-list read ONLY from the caller's own student graph
      I2  corpus query ALWAYS carries ``WHERE m.content_hash IN $entitled``;
          empty allow-list ⇒ [] — never "all"
      I3  a student reaches only corpus_<their institution>
      I4  corpus nodes carry NO student identity

  publish_material / corpus_chunk_copy / concept-cache
      the ingest-side bleed-stop helpers: on a content-hash hit the pipeline
      COPIES cached vectors + concepts instead of re-running GPU/LLM work.

  institution_corpus_langgraph  (resolve → hash → promote → entitle → audit)
      idempotent backfill/promotion for an existing student: stamps
      content_hash on embedded resources, promotes unique material into the
      corpus graph (embeddings copied, zero GPU), harvests already-extracted
      concepts into the replay cache, writes the ENTITLED_TO overlay, then
      audits reachability via retrieve_for_student. NEVER deletes the
      per-student copies (§8: originals outlive their replacements until
      proven reachable; retirement is a later, separate step).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, StateGraph

from app.neo4j_driver import get_corpus_graph, get_student_graph
from app.grounding.institution import resolve_institution_id
from app.sync.resource_concept_extraction import _chunks_hash

logger = logging.getLogger(__name__)

_CONCEPT_CACHE = "corpus_concept_cache"   # _id = "<institution_id>:<content_hash>"


# ---------------------------------------------------------------------------
# Corpus store (Tier 2) — content-addressed, no student identity (I4)
# ---------------------------------------------------------------------------

def ensure_corpus_indexes(cg) -> None:
    """Idempotent boot/ingest-time ensure (lesson of the FT-index rollback:
    index creation must be re-assertable, never a one-off live command)."""
    for q in (
        "CREATE INDEX FOR (m:Material) ON (m.content_hash)",
        "CREATE INDEX FOR (c:Chunk) ON (c.content_hash)",
        "CREATE VECTOR INDEX FOR (c:Chunk) ON (c.embedding) "
        "OPTIONS {dimension: 4096, similarityFunction: 'cosine'}",
    ):
        try:
            cg.query(q)
        except Exception as e:
            if "already" not in str(e).lower():
                logger.debug("[corpus] index ensure: %s", e)


def corpus_material_chunks(institution_id: str, content_hash: str) -> list[dict]:
    """The cached chunks (idx, text, embedding) for a material, or []."""
    if not institution_id or not content_hash:
        return []
    cg = get_corpus_graph(institution_id)
    try:
        rows = cg.query(
            "MATCH (m:Material {content_hash:$h})-[:HAS_CHUNK]->(c:Chunk) "
            "RETURN c.ordinal, c.text, c.embedding ORDER BY c.ordinal",
            {"h": content_hash},
        ).result_set
    except Exception as e:
        logger.warning("[corpus] chunk read failed (%s): %s", institution_id, e)
        return []
    out = []
    for idx, text, vec in rows:
        if vec is None:
            return []          # partial/unembedded material — treat as miss
        out.append({"idx": int(idx), "text": text or "", "vec": list(vec)})
    return out


def publish_material(institution_id: str, content_hash: str, *,
                     title: str, kind: str,
                     chunks: list[dict], dim: int, model: str) -> bool:
    """MERGE one material into the institution corpus. ``chunks`` =
    [{idx, text, vec}]. Idempotent: an existing Material with the same
    chunk count is left untouched. Returns True if written."""
    if not institution_id or not content_hash or not chunks:
        return False
    cg = get_corpus_graph(institution_id)
    ensure_corpus_indexes(cg)
    existing = cg.query(
        "MATCH (m:Material {content_hash:$h}) "
        "OPTIONAL MATCH (m)-[:HAS_CHUNK]->(c:Chunk) RETURN count(c)",
        {"h": content_hash}).result_set
    if existing and int(existing[0][0]) >= len(chunks):
        return False
    now = datetime.now(timezone.utc).isoformat()
    cg.query(
        """
        MERGE (m:Material {content_hash:$h})
        ON CREATE SET m.title=$title, m.kind=$kind, m.institution_id=$inst,
                      m.ingested_at=$now
        SET m.chunk_count=$n, m.embed_dim=$dim, m.embed_model=$model
        WITH m
        UNWIND $chunks AS ch
        MERGE (m)-[:HAS_CHUNK]->(c:Chunk {content_hash:$h, ordinal:ch.idx})
        SET c.text=ch.text, c.embedding=vecf32(ch.vec)
        """,
        {"h": content_hash, "title": title or "", "kind": kind or "file",
         "inst": institution_id, "now": now, "n": len(chunks),
         "dim": dim, "model": model, "chunks": chunks})
    return True


def entitle(student_email: str, content_hash: str, *,
            course_lms_id: str = "", resource_id: str = "") -> None:
    """Write the ENTITLED_TO overlay edge in the student's OWN graph — the
    allow-list that IS the isolation boundary (Tier 1½)."""
    sg = get_student_graph(student_email)
    sg.query(
        """
        MERGE (s:Student {email:$email})
        MERGE (m:MaterialRef {content_hash:$h})
        ON CREATE SET m.student_email = $email
        MERGE (s)-[e:ENTITLED_TO]->(m)
        ON CREATE SET e.assigned_at = $now
        SET e.course_lms_id = CASE WHEN $course = '' THEN e.course_lms_id ELSE $course END,
            e.resource_id  = CASE WHEN $rid = '' THEN e.resource_id ELSE $rid END
        """,
        {"email": student_email, "h": content_hash, "now":
         datetime.now(timezone.utc).isoformat(),
         "course": course_lms_id or "", "rid": resource_id or ""})


# ---------------------------------------------------------------------------
# Concept replay cache — extraction runs once per (institution, content_hash)
# ---------------------------------------------------------------------------

def _cache_coll():
    from app.mongo_driver import get_db
    return get_db()[_CONCEPT_CACHE]


async def concept_cache_get(institution_id: str, content_hash: str) -> Optional[list[dict]]:
    if not institution_id or not content_hash:
        return None
    doc = await _cache_coll().find_one({"_id": f"{institution_id}:{content_hash}"})
    return doc.get("concepts") if doc else None


async def concept_cache_set(institution_id: str, content_hash: str,
                            concepts: list[dict]) -> None:
    if not institution_id or not content_hash:
        return
    await _cache_coll().replace_one(
        {"_id": f"{institution_id}:{content_hash}"},
        {"_id": f"{institution_id}:{content_hash}",
         "institution_id": institution_id, "content_hash": content_hash,
         "concepts": concepts,
         "cached_at": datetime.now(timezone.utc).isoformat()},
        upsert=True)


# ---------------------------------------------------------------------------
# THE choke point (§5) — every student-facing read of shared content
# ---------------------------------------------------------------------------

def _query_terms(query: str) -> list[str]:
    words = re.findall(r"[A-Za-zͰ-Ͽἀ-῿]{4,}", (query or "").lower())
    return list(dict.fromkeys(words))[:12]


async def retrieve_for_student(email: str, query: str, k: int = 12) -> list[dict]:
    """The single gated read path over shared corpus content (invariants
    I1-I4 in the module docstring). Lexical scoring — semantic KNN drops in
    when the embedder is resident, same contract."""
    if not email:
        return []
    # I1 — allow-list only from the caller's own graph.
    sg = get_student_graph(email)
    entitled = [r[0] for r in sg.query(
        "MATCH (:Student {email:$e})-[:ENTITLED_TO]->(m:MaterialRef) "
        "RETURN DISTINCT m.content_hash", {"e": email}).result_set if r and r[0]]
    if not entitled:
        return []                                    # I2 — fail-closed
    terms = _query_terms(query)
    if not terms:
        return []
    inst = await resolve_institution_id(email)       # I3 — their corpus only
    cg = get_corpus_graph(inst)
    try:
        rows = cg.query(
            """
            MATCH (m:Material)-[:HAS_CHUNK]->(c:Chunk)
            WHERE m.content_hash IN $hashes
              AND coalesce(c.quality,'') <> 'unreadable' 
            WITH m, c, size([t IN $terms WHERE toLower(c.text) CONTAINS t]) AS score
            WHERE score > 0
            RETURN c.text, m.content_hash, m.title, score
            ORDER BY score DESC LIMIT $k
            """,
            {"hashes": entitled, "terms": terms, "k": int(k)}).result_set
    except Exception as e:
        logger.warning("[corpus] retrieve failed for %s: %s", email, e)
        return []
    return [{"text": t, "content_hash": h, "title": ti, "score": s}
            for t, h, ti, s in rows]


# ---------------------------------------------------------------------------
# institution_corpus_langgraph — idempotent promote/backfill for one student
# ---------------------------------------------------------------------------

class CorpusState(TypedDict):
    student_email: str
    institution_id: str
    resources: list
    promoted: int
    already_shared: int
    concepts_cached: int
    entitled: int
    audit: dict
    error: Optional[str]


async def _resolve(state: CorpusState) -> dict:
    email = state["student_email"]
    inst = await resolve_institution_id(email)
    # Stamp the resolved tenant on the Student node + registry doc (P1 §4b) —
    # additive, idempotent.
    try:
        get_student_graph(email).query(
            "MERGE (s:Student {email:$e}) SET s.institution_id=$i",
            {"e": email, "i": inst})
        from app.mongo_driver import get_students_collection
        await get_students_collection().update_one(
            {"email": email}, {"$set": {"institution_id": inst}})
    except Exception as e:
        logger.warning("[corpus] institution stamp failed for %s: %s", email, e)
    logger.info("[corpus] %s → institution %s", email, inst)
    return {"institution_id": inst}


async def _hash_step(state: CorpusState) -> dict:
    """Stamp content_hash (sha256 of the ordered chunk texts — the dedup key,
    §4c) on every embedded resource."""
    email = state["student_email"]
    sg = get_student_graph(email)
    rows = sg.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse)
              -[:HAS_RESOURCE]->(r:LMSResource)-[:HAS_CHUNK]->(ch:LMSChunk)
        WHERE r.embed_status = 'done'
        WITH c, r, ch ORDER BY ch.idx
        RETURN r.lms_id, c.lms_id, coalesce(r.name,''), coalesce(r.kind,'file'),
               collect(ch.text)
        """, {"email": email}).result_set
    resources = []
    for rid, cid, name, kind, texts in rows:
        h = _chunks_hash(texts)
        sg.query(
            "MATCH (:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)"
            "-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$rid}) SET r.content_hash=$h",
            {"email": email, "rid": rid, "h": h})
        resources.append({"rid": str(rid), "cid": str(cid), "name": name,
                          "kind": kind, "content_hash": h,
                          "n_chunks": len(texts)})
    return {"resources": resources}


async def _promote(state: CorpusState) -> dict:
    """Copy each unique material's chunks + vectors into the corpus graph
    (zero GPU — vectors already exist) and harvest its already-extracted
    concepts into the replay cache."""
    email, inst = state["student_email"], state["institution_id"]
    sg = get_student_graph(email)
    promoted = already = cached = 0
    for r in state["resources"]:
        rows = sg.query(
            "MATCH (:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)"
            "-[:HAS_RESOURCE]->(x:LMSResource {lms_id:$rid})-[:HAS_CHUNK]->(k:LMSChunk) "
            "RETURN k.idx, k.text, k.embedding, x.embed_dim, x.embed_model "
            "ORDER BY k.idx",
            {"email": email, "rid": r["rid"]}).result_set
        chunks = [{"idx": int(i), "text": t or "", "vec": list(v)}
                  for i, t, v, _d, _m in rows if v is not None]
        if not chunks or len(chunks) < r["n_chunks"]:
            continue                       # unembedded/partial → not shareable
        dim = int(rows[0][3] or 4096)
        model = rows[0][4] or ""
        if publish_material(inst, r["content_hash"], title=r["name"],
                            kind=r["kind"], chunks=chunks, dim=dim, model=model):
            promoted += 1
        else:
            already += 1
        # Harvest concepts already extracted for this material → replay cache.
        if await concept_cache_get(inst, r["content_hash"]) is None:
            crows = sg.query(
                "MATCH (:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)"
                "-[:HAS_RESOURCE]->(x:LMSResource {lms_id:$rid})"
                "-[:MENTIONS]->(k:LMSConcept) "
                "RETURN DISTINCT k.name, coalesce(k.description,'')",
                {"email": email, "rid": r["rid"]}).result_set
            concepts = [{"name": n, "description": d} for n, d in crows if n]
            if concepts:
                await concept_cache_set(inst, r["content_hash"], concepts)
                cached += 1
    return {"promoted": promoted, "already_shared": already,
            "concepts_cached": cached}


async def _entitle_step(state: CorpusState) -> dict:
    email = state["student_email"]
    n = 0
    for r in state["resources"]:
        entitle(email, r["content_hash"], course_lms_id=r["cid"],
                resource_id=r["rid"])
        n += 1
    return {"entitled": n}


async def _audit(state: CorpusState) -> dict:
    """Post-conditions, fail-closed reporting:
      A1 every embedded resource has a corpus Material with full chunk count
      A2 every hash is on the student's allow-list
      A3 retrieve_for_student actually reaches promoted content
      A4 corpus carries no student identity
    Originals are NEVER deleted here (§8)."""
    email, inst = state["student_email"], state["institution_id"]
    sg = get_student_graph(email)
    cg = get_corpus_graph(inst)
    violations = []
    for r in state["resources"]:
        got = cg.query(
            "MATCH (m:Material {content_hash:$h})-[:HAS_CHUNK]->(c:Chunk) "
            "RETURN count(c)", {"h": r["content_hash"]}).result_set
        if not got or int(got[0][0]) < r["n_chunks"]:
            violations.append({"check": "A1", "rid": r["rid"],
                               "have": int(got[0][0]) if got else 0,
                               "want": r["n_chunks"]})
    allow = {row[0] for row in sg.query(
        "MATCH (:Student {email:$e})-[:ENTITLED_TO]->(m:MaterialRef) "
        "RETURN m.content_hash", {"e": email}).result_set}
    for r in state["resources"]:
        if r["content_hash"] not in allow:
            violations.append({"check": "A2", "rid": r["rid"]})
    probe = []
    if state["resources"]:
        # Probe with words from a real chunk so a healthy system must hit.
        sample = cg.query(
            "MATCH (m:Material {content_hash:$h})-[:HAS_CHUNK]->(c:Chunk) "
            "RETURN c.text LIMIT 1",
            {"h": state["resources"][0]["content_hash"]}).result_set
        if sample and sample[0][0]:
            probe = await retrieve_for_student(email, sample[0][0][:200], k=3)
            if not probe:
                violations.append({"check": "A3",
                                   "detail": "probe query returned []"})
    leak = cg.query(
        "MATCH (n) WHERE n.student_email IS NOT NULL RETURN count(n)"
    ).result_set
    if leak and int(leak[0][0]) > 0:
        violations.append({"check": "A4", "nodes": int(leak[0][0])})
    audit = {"status": "violation" if violations else "ok",
             "violations": violations,
             "resources": len(state["resources"]),
             "probe_hits": len(probe)}
    if violations:
        logger.warning("[corpus] AUDIT VIOLATION %s: %s", email, violations)
    return {"audit": audit}


def build_graph():
    g = StateGraph(CorpusState)
    g.add_node("resolve", _resolve)
    g.add_node("hash_step", _hash_step)
    g.add_node("promote", _promote)
    g.add_node("entitle_step", _entitle_step)
    g.add_node("audit_step", _audit)
    g.set_entry_point("resolve")
    g.add_edge("resolve", "hash_step")
    g.add_edge("hash_step", "promote")
    g.add_edge("promote", "entitle_step")
    g.add_edge("entitle_step", "audit_step")
    g.add_edge("audit_step", END)
    return g.compile()


async def promote_student_corpus(student_email: str) -> dict:
    """Run the promotion graph for one student. Idempotent; zero GPU."""
    final = await build_graph().ainvoke({
        "student_email": student_email, "institution_id": "",
        "resources": [], "promoted": 0, "already_shared": 0,
        "concepts_cached": 0, "entitled": 0, "audit": {}, "error": None})
    return {
        "status": final.get("audit", {}).get("status", "unknown"),
        "institution_id": final.get("institution_id"),
        "resources": len(final.get("resources") or []),
        "promoted": final.get("promoted", 0),
        "already_shared": final.get("already_shared", 0),
        "concepts_cached": final.get("concepts_cached", 0),
        "entitled": final.get("entitled", 0),
        "audit": final.get("audit", {}),
    }
