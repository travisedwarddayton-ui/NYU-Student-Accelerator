"""Syllabus Resource Pipeline — per-student LangGraph.

Topology:
    START → load_syllabi
              ↓  (Send fan-out, MAX_PARALLEL_SYLLABI concurrent)
            process_syllabus
              ↓  (results aggregated via Annotated reducer)
            emit_summary → END

`process_syllabus` is the unit of work:
  1. Qwen extracts references from the syllabus text
  2. URLs are deduped against Mongo (global), then fetched in parallel
  3. Fetched HTML/PDFs are chunked
  4. Books / videos / other become metadata-only chunks
  5. All chunks → Voyage embed batch
  6. Write `:SyllabusExternalResource` + `:LMSChunk` nodes to FalkorDB
  7. Update Mongo dedup tombstones

Why one big async node instead of fanning further?  LangGraph's Send
fan-out doesn't aggregate well past one level without extra reducer
plumbing.  Inside `process_syllabus` we already use `asyncio.Semaphore`
+ `asyncio.gather` for per-URL parallelism, which gives the same
concurrency benefit with simpler state.

Designed for 10k students:
  * `MAX_PARALLEL_SYLLABI` caps per-student fanout (default 4)
  * `MAX_PARALLEL_FETCHES` caps per-syllabus URL concurrency (default 10)
  * `MAX_URLS_PER_RUN` is a per-student safety budget (default 100)
  * Mongo dedup → same URL is fetched + embedded once globally
  * Per-row FalkorDB writes are intentional (UNWIND struggles with
    nested arrays + embeddings); writes are cheap-ish vs the LLM/fetch
    cost they accompany.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import operator
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, TypedDict

from langgraph.constants import Send
from langgraph.graph import END, START, StateGraph

from app.graph.embedder import embed_texts
from app.neo4j_driver import get_student_graph

from .dedup import get_existing, record_resource
from .extract import extract_references_from_syllabus
from .schemas import ExtractedReference

logger = logging.getLogger(__name__)


MAX_PARALLEL_SYLLABI = int(os.environ.get("SRP_MAX_SYLLABI", "4"))
MAX_PARALLEL_FETCHES = int(os.environ.get("SRP_MAX_FETCHES", "10"))
MAX_URLS_PER_RUN = int(os.environ.get("SRP_MAX_URLS_PER_RUN", "100"))
MAX_CHARS_PER_CHUNK = int(os.environ.get("SRP_CHUNK_CHARS", "1500"))


class PipelineState(TypedDict, total=False):
    student_email: str
    run_id: str
    syllabi: list[dict]
    syllabus_results: Annotated[list[dict], operator.add]
    completed_syllabi: int
    total_urls_fetched: int
    total_urls_cached: int
    total_chunks_written: int


# ── Nodes ──────────────────────────────────────────────────────────────


async def load_syllabi(state: PipelineState) -> dict:
    """Pull every syllabus-flagged LMSResource + its concatenated chunk text."""
    email = state["student_email"]
    graph = get_student_graph(email)
    rows = graph.query(
        "MATCH (r:LMSResource {student_email: $email}) "
        "WHERE coalesce(r.material_kind, r.kind) = 'syllabus' "
        "OPTIONAL MATCH (r)-[:HAS_CHUNK]->(c:LMSChunk) "
        "WITH r, collect(c.text) AS chunk_texts "
        "RETURN coalesce(r.resource_id, r.id) AS rid, "
        "       coalesce(r.title, '') AS title, "
        "       reduce(s='', t IN chunk_texts | s + ' ' + coalesce(t, '')) AS text",
        {"email": email},
    ).result_set
    syllabi = [
        {"resource_id": r[0], "title": r[1] or "", "text": (r[2] or "").strip()}
        for r in rows
        if r[0] and len((r[2] or "").strip()) >= 100
    ]
    logger.info("[srp:%s] found %d syllabi", email, len(syllabi))
    return {"syllabi": syllabi, "run_id": str(uuid.uuid4())}


def dispatch_syllabi(state: PipelineState):
    """Fan out — one Send per syllabus, bounded by MAX_PARALLEL_SYLLABI."""
    syllabi = state.get("syllabi", [])
    if not syllabi:
        return [Send("emit_summary", {})]
    return [
        Send("process_syllabus", {
            "student_email": state["student_email"],
            "run_id": state["run_id"],
            "syllabus": s,
        })
        for s in syllabi
    ]


async def process_syllabus(send_state: dict) -> dict:
    """Extract → fetch → embed → write for one syllabus."""
    email = send_state["student_email"]
    syl = send_state["syllabus"]
    rid = syl["resource_id"]
    title = syl["title"][:50]

    # 1. LLM ref extraction
    try:
        refs = await extract_references_from_syllabus(syl["text"])
    except Exception as e:
        logger.exception("[srp:%s] extract failed for %s: %s", email, rid[:30], e)
        return {"syllabus_results": [{
            "syllabus_resource_id": rid, "title": title,
            "refs_extracted": 0, "urls_fetched": 0, "urls_cached": 0,
            "chunks_written": 0, "errors": [f"extract: {e!r}"],
        }]}

    url_refs = [r for r in refs if r.kind == "url" and r.url]
    meta_refs = [r for r in refs if not (r.kind == "url" and r.url)]

    # Budget guard — clip URLs above the per-run cap
    if len(url_refs) > MAX_URLS_PER_RUN:
        logger.warning("[srp:%s] clipping %d→%d urls for %s",
                       email, len(url_refs), MAX_URLS_PER_RUN, rid[:30])
        url_refs = url_refs[:MAX_URLS_PER_RUN]

    logger.info("[srp:%s] %s: refs=%d (url=%d, meta=%d)",
                email, rid[:30], len(refs), len(url_refs), len(meta_refs))

    # 2. Fetch URLs (dedup against Mongo, parallel-bounded for the rest)
    fetched = await _fetch_urls_with_dedup(url_refs)

    # 3. Build chunks
    extracted_chunks = _build_extracted_chunks(fetched)
    meta_chunks = _build_meta_chunks(meta_refs)
    all_for_embed = extracted_chunks + meta_chunks

    # 4. Embed everything in one go (Voyage handles batching internally)
    if all_for_embed:
        try:
            vecs = await asyncio.to_thread(
                embed_texts, [c["text"] for c in all_for_embed],
                input_type="document",
            )
            for c, v in zip(all_for_embed, vecs):
                c["embedding"] = v
        except Exception as e:
            logger.exception("[srp:%s] embed failed: %s", email, e)
            return {"syllabus_results": [{
                "syllabus_resource_id": rid, "title": title,
                "refs_extracted": len(refs),
                "urls_fetched": sum(1 for f in fetched if not f["from_cache"] and not f["fetched"].get("error")),
                "urls_cached": sum(1 for f in fetched if f["from_cache"]),
                "chunks_written": 0, "errors": [f"embed: {e!r}"],
            }]}

    # 5. Write to FalkorDB
    chunks_written = await asyncio.to_thread(
        _write_to_graph, email, rid, extracted_chunks, meta_chunks,
    )

    # 6. Update Mongo dedup for newly-fetched URLs
    for item in fetched:
        if item["from_cache"] or item["fetched"].get("error"):
            continue
        ref = item["ref"]
        f = item["fetched"]
        url_chunk_count = sum(
            1 for c in extracted_chunks if c["external_url"] == ref.url
        )
        try:
            await record_resource(
                ref.url, title=ref.title or ref.url,
                kind=ref.kind,
                content_hash=f.get("content_hash"),
                content_type=f.get("content_type"),
                char_count=len(f.get("text") or ""),
                chunks=url_chunk_count,
                source_student_email=email,
                source_syllabus_id=rid,
            )
        except Exception as e:
            logger.warning("[srp:%s] mongo dedup write failed: %s", email, e)

    urls_new = sum(1 for f in fetched
                   if not f["from_cache"] and not f["fetched"].get("error"))
    urls_cached = sum(1 for f in fetched if f["from_cache"])
    urls_failed = sum(1 for f in fetched if f["fetched"].get("error"))
    errors = [f["fetched"]["error"] for f in fetched
              if f["fetched"].get("error")][:5]

    return {"syllabus_results": [{
        "syllabus_resource_id": rid, "title": title,
        "refs_extracted": len(refs),
        "urls_fetched": urls_new,
        "urls_cached": urls_cached,
        "urls_failed": urls_failed,
        "meta_refs": len(meta_refs),
        "chunks_written": chunks_written,
        "errors": errors,
    }]}


async def emit_summary(state: PipelineState) -> dict:
    results = state.get("syllabus_results", [])
    total_new = sum(r.get("urls_fetched", 0) for r in results)
    total_cached = sum(r.get("urls_cached", 0) for r in results)
    total_failed = sum(r.get("urls_failed", 0) for r in results)
    total_chunks = sum(r.get("chunks_written", 0) for r in results)
    logger.info(
        "[srp:%s] DONE syllabi=%d urls_new=%d urls_cached=%d urls_failed=%d chunks=%d",
        state.get("student_email", "?"), len(results),
        total_new, total_cached, total_failed, total_chunks,
    )
    return {
        "completed_syllabi": len(results),
        "total_urls_fetched": total_new,
        "total_urls_cached": total_cached,
        "total_chunks_written": total_chunks,
    }


# ── Internal helpers ───────────────────────────────────────────────────


async def _fetch_urls_with_dedup(url_refs: list[ExtractedReference]) -> list[dict]:
    """For each URL ref: check Mongo dedup, fetch if new, return uniform dicts."""
    from .fetch import fetch_url_content
    sem = asyncio.Semaphore(MAX_PARALLEL_FETCHES)

    async def one(ref: ExtractedReference) -> dict:
        existing = await get_existing(ref.url)
        if existing:
            return {"ref": ref, "fetched": existing, "from_cache": True}
        async with sem:
            result = await fetch_url_content(ref.url)
        return {"ref": ref, "fetched": result, "from_cache": False}

    return await asyncio.gather(*[one(r) for r in url_refs])


def _build_extracted_chunks(fetched: list[dict]) -> list[dict]:
    """Chunk fetched URL bodies into ~1500-char pieces, tagged with source URL."""
    out: list[dict] = []
    for item in fetched:
        if item["from_cache"]:
            # Already chunked + embedded on a prior run — we only need to
            # link the existing :SyllabusExternalResource to the current
            # syllabus. The write step handles that idempotently via MERGE.
            continue
        f = item["fetched"]
        if f.get("error") or not f.get("text"):
            continue
        ref = item["ref"]
        for i, c in enumerate(_chunk_text(f["text"], MAX_CHARS_PER_CHUNK)):
            out.append({
                "external_url": ref.url,
                "external_title": ref.title or ref.url,
                "kind": ref.kind,
                "chunk_index": i,
                "text": c,
                "section": ref.section or "",
            })
    return out


def _build_meta_chunks(meta_refs: list[ExtractedReference]) -> list[dict]:
    """Books / videos / other → single metadata-only chunk per ref."""
    out: list[dict] = []
    for ref in meta_refs:
        meta_text = _meta_text(ref)
        if not meta_text:
            continue
        out.append({
            "external_url": ref.url or "",
            "external_title": ref.title or "(untitled)",
            "kind": ref.kind,
            "author": ref.author or "",
            "section": ref.section or "",
            "chunk_index": 0,
            "text": meta_text,
            "is_meta_only": True,
        })
    return out


def _chunk_text(text: str, max_chars: int) -> list[str]:
    text = text.strip()
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    cur = ""
    for para in text.split("\n\n"):
        if not para.strip():
            continue
        if len(cur) + len(para) + 2 <= max_chars:
            cur = cur + "\n\n" + para if cur else para
            continue
        if cur:
            chunks.append(cur)
            cur = ""
        if len(para) <= max_chars:
            cur = para
            continue
        # Long paragraph — sentence-split
        cur_buf = ""
        for sent in re.split(r"(?<=[.!?])\s+", para):
            if len(cur_buf) + len(sent) + 1 <= max_chars:
                cur_buf = cur_buf + " " + sent if cur_buf else sent
            else:
                if cur_buf:
                    chunks.append(cur_buf)
                cur_buf = sent
        if cur_buf:
            cur = cur_buf
    if cur:
        chunks.append(cur)
    return chunks


def _meta_text(ref: ExtractedReference) -> str:
    parts: list[str] = []
    label = {"book": "Book", "video": "Video"}.get(ref.kind, "Reference")
    parts.append(f"{label}: {ref.title or '(untitled)'}")
    if ref.author:
        parts.append(f"Author: {ref.author}")
    if ref.url:
        parts.append(f"URL: {ref.url}")
    if ref.section:
        parts.append(f"Section: {ref.section}")
    if ref.context:
        parts.append(f"Context: {ref.context}")
    return "\n".join(parts)


def _write_to_graph(
    student_email: str,
    syllabus_rid: str,
    extracted_chunks: list[dict],
    meta_chunks: list[dict],
) -> int:
    """Write :SyllabusExternalResource + :LMSChunk nodes idempotently."""
    graph = get_student_graph(student_email)
    written = 0
    now = datetime.now(timezone.utc).isoformat()

    # Group extracted chunks by source URL
    by_url: dict[str, list[dict]] = {}
    for c in extracted_chunks:
        by_url.setdefault(c["external_url"], []).append(c)

    for url, url_chunks in by_url.items():
        ext_id = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        title = url_chunks[0].get("external_title") or url
        kind = url_chunks[0].get("kind") or "url"
        try:
            graph.query(
                "MATCH (src:LMSResource) "
                "WHERE coalesce(src.resource_id, src.id) = $rid "
                "MERGE (ext:SyllabusExternalResource "
                "  {external_id: $ext_id, student_email: $email}) "
                "  ON CREATE SET ext.url = $url, ext.title = $title, "
                "    ext.kind = $kind, ext.created_at = $now "
                "MERGE (src)-[:REFERENCES]->(ext)",
                {"rid": syllabus_rid, "ext_id": ext_id, "email": student_email,
                 "url": url, "title": title, "kind": kind, "now": now},
            )
            for c in url_chunks:
                chunk_id = f"{ext_id}_chunk_{c['chunk_index']}"
                graph.query(
                    "MATCH (ext:SyllabusExternalResource "
                    "  {external_id: $ext_id, student_email: $email}) "
                    "MERGE (k:LMSChunk {id: $chunk_id, student_email: $email}) "
                    "  ON CREATE SET k.text = $text, k.embedding = $emb, "
                    "    k.embedding_model = 'voyage-3-large', "
                    "    k.source_kind = 'syllabus_external', "
                    "    k.external_id = $ext_id, k.created_at = $now "
                    "MERGE (ext)-[:HAS_CHUNK]->(k)",
                    {"ext_id": ext_id, "email": student_email,
                     "chunk_id": chunk_id, "text": c["text"],
                     "emb": c["embedding"], "now": now},
                )
                written += 1
        except Exception as e:
            logger.warning("[srp:%s] write failed for ext_resource %s: %s",
                           student_email, url[:50], e)

    # Meta-only refs (books / videos / other) — one node + one chunk each
    for r in meta_chunks:
        key_input = (r.get("external_url") or r["external_title"]).encode("utf-8")
        ext_id = hashlib.sha256(key_input).hexdigest()[:24]
        try:
            graph.query(
                "MATCH (src:LMSResource) "
                "WHERE coalesce(src.resource_id, src.id) = $rid "
                "MERGE (ext:SyllabusExternalResource "
                "  {external_id: $ext_id, student_email: $email}) "
                "  ON CREATE SET ext.url = $url, ext.title = $title, "
                "    ext.kind = $kind, ext.author = $author, "
                "    ext.created_at = $now "
                "MERGE (src)-[:REFERENCES]->(ext) "
                "WITH ext "
                "MERGE (k:LMSChunk {id: $chunk_id, student_email: $email}) "
                "  ON CREATE SET k.text = $text, k.embedding = $emb, "
                "    k.embedding_model = 'voyage-3-large', "
                "    k.source_kind = 'syllabus_external_meta', "
                "    k.external_id = $ext_id, k.created_at = $now "
                "MERGE (ext)-[:HAS_CHUNK]->(k)",
                {"rid": syllabus_rid, "ext_id": ext_id, "email": student_email,
                 "url": r.get("external_url") or "",
                 "title": r["external_title"], "kind": r["kind"],
                 "author": r.get("author") or "",
                 "chunk_id": f"{ext_id}_meta", "text": r["text"],
                 "emb": r["embedding"], "now": now},
            )
            written += 1
        except Exception as e:
            logger.warning("[srp:%s] write failed for meta %s: %s",
                           student_email, r["external_title"][:50], e)

    return written


# ── Compile ────────────────────────────────────────────────────────────


def build_pipeline():
    g = StateGraph(PipelineState)
    g.add_node("load_syllabi", load_syllabi)
    g.add_node("process_syllabus", process_syllabus)
    g.add_node("emit_summary", emit_summary)

    g.add_edge(START, "load_syllabi")
    g.add_conditional_edges(
        "load_syllabi", dispatch_syllabi,
        ["process_syllabus", "emit_summary"],
    )
    g.add_edge("process_syllabus", "emit_summary")
    g.add_edge("emit_summary", END)
    return g.compile()


_PIPELINE = None


def get_pipeline():
    global _PIPELINE
    if _PIPELINE is None:
        _PIPELINE = build_pipeline()
    return _PIPELINE


async def run_for_student(student_email: str) -> dict:
    """Single-entry convenience for ad-hoc invocations + the API endpoint."""
    pipeline = get_pipeline()
    return await pipeline.ainvoke(
        {"student_email": student_email},
        config={"recursion_limit": 200,
                "max_concurrency": MAX_PARALLEL_SYLLABI},
    )
