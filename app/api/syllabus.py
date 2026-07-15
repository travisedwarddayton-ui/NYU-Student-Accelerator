"""Syllabus agent API.

Powers the dedicated "Syllabus" tab in the dashboard:
  - GET  /syllabus/list                    : one card per course's syllabus(es)
  - GET  /syllabus/{resource_id}/file      : (alias) stream the file bytes
  - POST /syllabus/{resource_id}/chat      : RAG-grounded chat against the
                                             syllabus's own chunks

Mirrors the assignment-chat RAG pattern in app/api/lms.py but scoped to a
single :LMSResource (the syllabus document).  No sibling-material fan-out
— a syllabus is the source of truth for that one course, so we keep
retrieval focused on its own chunks.
"""

from __future__ import annotations

import os
import logging
logger = logging.getLogger(__name__)
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

router = APIRouter()


def _student_email(request: Request) -> str:
    return get_session_email(request)


@router.get("/syllabus/list")
async def syllabus_list(request: Request):
    """Return one card per syllabus document the student has, grouped by
course.  Includes extraction status so the UI can grey out cards that
have no chunks yet."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    graph = get_student_graph(email)
    # Path: (course)-[:HAS_MODULE*]->(:LMSModule)-[:HAS_ITEM]->(:LMSResource).
    # The CourseAgent writer hangs resources off modules via HAS_ITEM,
    # NOT HAS_RESOURCE — the previous query matched nothing for every
    # student.  Detection: title contains 'syllabus' OR kind /
    # material_kind is 'syllabus' (set by SyllabusDetector — see
    # app/sync/syllabus_detector_graph.py).
    result = graph.query(
        """
        MATCH (c:LMSCourse {student_email: $email})
        OPTIONAL MATCH (c)-[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r:LMSResource)
        WITH c, r
        WHERE r IS NOT NULL
          AND (toLower(coalesce(r.title, '')) CONTAINS 'syllabus'
               OR toLower(coalesce(r.kind, '')) = 'syllabus'
               OR toLower(coalesce(r.material_kind, '')) = 'syllabus')
        OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
        RETURN c.lms_id AS course_lms_id, c.title AS course_title,
               c.code AS course_code, c.color AS course_color,
               coalesce(r.resource_id, r.id) AS resource_id,
               r.title AS resource_title,
               r.summary AS summary,
               coalesce(r.resource_type, r.type) AS file_type,
               coalesce(r.material_kind, r.kind) AS kind, r.url AS url,
               count(ch) AS chunk_count,
               coalesce(r.detection_method, '') AS detection_method,
               coalesce(r.detection_confidence, 0) AS detection_confidence
        ORDER BY c.title, r.title
        """,
        {"email": email},
    )

    cards = []
    for row in result.result_set:
        chunks = int(row[10] or 0)
        cards.append({
            "resource_id": row[4],
            "title": row[5] or "Syllabus",
            "summary": row[6] or "",
            "file_type": row[7] or "",
            "kind": row[8] or "syllabus",
            "url": row[9] or "",
            "chunk_count": chunks,
            "has_text": chunks > 0,
            "detection_method": row[11] or "",
            "detection_confidence": float(row[12] or 0),
            "course": {
                "lms_id": row[0],
                "title": row[1],
                "code": row[2] or "",
                "color": row[3] or "#175CFF",
            },
        })

    # Also surface courses that have NO syllabus on file so the student
    # knows what's missing.  These are rendered as faint "no syllabus
    # detected" cards.
    result = graph.query(
        """
        MATCH (c:LMSCourse {student_email: $email})
        RETURN c.lms_id AS lms_id, c.title AS title,
               c.code AS code, c.color AS color
        ORDER BY c.title
        """,
        {"email": email},
    )
    have = {c["course"]["lms_id"] for c in cards}
    for row in result.result_set:
        if row[0] in have:
            continue
        cards.append({
            "resource_id": None,
            "title": "(no syllabus detected)",
            "summary": "",
            "file_type": "",
            "kind": "missing",
            "url": "",
            "chunk_count": 0,
            "has_text": False,
            "course": {
                "lms_id": row[0],
                "title": row[1],
                "code": row[2] or "",
                "color": row[3] or "#9CA3AF",
            },
        })

    return {"ok": True, "cards": cards}


# ---------------------------------------------------------------------------
# Reassembled-text endpoint — renders the extracted document inline so the
# student doesn't get bounced to the university SSO every click.
# ---------------------------------------------------------------------------

def _join_chunks_dedupe_overlap(chunks: list[str], overlap: int = 150) -> str:
    """Reassemble chunks while stripping the sliding-window overlap that
the material extractor adds between consecutive chunks."""
    if not chunks:
        return ""
    parts = [chunks[0]]
    for i in range(1, len(chunks)):
        prev = parts[-1]
        cur = chunks[i]
        # Find the largest suffix of prev that's also a prefix of cur,
        # capped at the configured overlap window.
        cap = min(overlap, len(prev), len(cur))
        match = 0
        for k in range(cap, 0, -1):
            if prev[-k:] == cur[:k]:
                match = k
                break
        parts.append(cur[match:])
    return "".join(parts)


@router.get("/syllabus/{resource_id}/text")
async def syllabus_text(resource_id: str, request: Request):
    """Reassembled text + metadata via the SyllabusReader LangGraph.

    Idempotent: keyed by (student_email, resource_id). Read-only against
    the student's graph. The procedural composer is parked at
    /api/syllabus/{rid}/text/_legacy for rollback.
    """
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    from app.syllabus.syllabus_reader_graph import run_syllabus_reader
    payload = await run_syllabus_reader(email, resource_id)
    if payload is None:
        raise HTTPException(404, "Syllabus not found")
    return payload


@router.get("/syllabus/{resource_id}/text/_legacy")
async def syllabus_text_legacy(resource_id: str, request: Request):
    """LEGACY procedural composer — kept ONLY as one-step rollback.
    Same response shape as /text. Don't call from the dashboard.

    Payload also includes render_mode = 'text' | 'pdf' | 'gdoc' | 'external'
    so the UI can decide between extracted-text and a /file iframe."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    graph = get_student_graph(email)
    # Lookup is by ID — try LMSResource (resource_id) first, then
    # LMSAssignment (lms_id). The two labels use different ID keys.
    result = graph.query(
        """
        MATCH (r:LMSResource {student_email: $email})
        WHERE coalesce(r.resource_id, r.id) = $rid
        OPTIONAL MATCH (c:LMSCourse {student_email: $email})
                      -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r)
        RETURN r.title AS title, r.summary AS summary,
               r.url AS url,
               coalesce(r.resource_type, r.type) AS file_type,
               coalesce(r.material_kind, r.kind) AS kind,
               c.title AS course_title, c.code AS course_code
        LIMIT 1
        """,
        {"email": email, "rid": resource_id},
    )
    meta = first_dict(result)
    if not meta:
        # Fall back to LMSAssignment (gb:* and numeric lms_ids).
        result = graph.query(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $rid})
            OPTIONAL MATCH (c:LMSCourse {student_email: $email})
                          -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(a)
            OPTIONAL MATCH (c2:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT]->(a)
            RETURN a.title AS title, a.summary AS summary,
                   a.html_url AS url,
                   'assignment' AS file_type,
                   'assignment' AS kind,
                   coalesce(c.title, c2.title) AS course_title,
                   coalesce(c.code, c2.code) AS course_code
            LIMIT 1
            """,
            {"email": email, "rid": resource_id},
        )
        meta = first_dict(result)
    if not meta:
        raise HTTPException(404, "Material not found")

    # Chunks live on LMSResource via HAS_CHUNK; assignments mostly don't
    # have chunks but we look anyway (some legacy data does).
    result = graph.query(
        """
        MATCH (r:LMSResource {student_email: $email})-[:HAS_CHUNK]->(ch:LMSChunk)
        WHERE coalesce(r.resource_id, r.id) = $rid
        RETURN ch.text AS text, ch.position AS pos
        ORDER BY ch.position ASC
        """,
        {"email": email, "rid": resource_id},
    )
    if not result.result_set:
        result = graph.query(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $rid})
                  -[:HAS_CHUNK]->(ch:LMSChunk)
            RETURN ch.text AS text, ch.position AS pos
            ORDER BY ch.position ASC
            """,
            {"email": email, "rid": resource_id},
        )
    chunk_texts = [(row[0] or "") for row in result.result_set]
    full_text = _join_chunks_dedupe_overlap(chunk_texts)

    url = meta.get("url") or ""
    file_type = (meta.get("file_type") or "").lower()
    url_lower = url.lower()
    # Semantic-layer rule (mirrors syllabus_reader_graph.assemble) — no
    # external iframes. Past versions used to mark gdoc/external; both
    # collapse to ingestion_pending now so the UI never points outside
    # Dio.
    if full_text:
        render_mode = "text"
    elif url_lower.endswith(".pdf") or file_type == "pdf":
        render_mode = "pdf"
    else:
        render_mode = "ingestion_pending"

    return {
        "ok": True,
        "title": meta.get("title"),
        "summary": meta.get("summary"),
        "course_title": meta.get("course_title"),
        "course_code": meta.get("course_code"),
        "file_type": meta.get("file_type"),
        "kind": meta.get("kind"),
        "render_mode": render_mode,
        "file_url": f"/api/syllabus/{resource_id}/file" if render_mode == "pdf" else None,
        "text": full_text,
        "chunk_count": len(chunk_texts),
        "char_count": len(full_text),
    }


@router.get("/syllabus/{resource_id}/file")
async def syllabus_file(resource_id: str, request: Request):
    """Stream the raw syllabus file bytes (PDF, DOCX, etc.) authenticated
    via the student's PortalSession cookies, so the browser can render
    the original document inline (PDF.js / native PDF viewer) instead of
    bouncing through university SSO.

    Reuses the /lms/material/{id}/file plumbing — cookie selection,
    Brightspace/Canvas URL rewriting, /tmp byte cache, PDF magic-byte
    sniff — by importing the same helpers."""
    from fastapi.responses import Response
    import hashlib
    import os
    from app.sync.material_extractor import (
        _canvas_rewrite_url, _resource_host, _cookies_for,
    )

    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    graph = get_student_graph(email)
    row = first_dict(graph.query(
        """
        MATCH (r:LMSResource {student_email: $e})
        WHERE coalesce(r.resource_id, r.id) = $rid
        RETURN r.url AS url, r.title AS title,
               coalesce(r.resource_type, r.type) AS rtype,
               r.mime_type AS mime
        LIMIT 1
        """,
        {"e": email, "rid": resource_id},
    ))
    if not row:
        row = first_dict(graph.query(
            """
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $rid})
            RETURN a.html_url AS url, a.title AS title,
                   'assignment' AS rtype, NULL AS mime
            LIMIT 1
            """,
            {"e": email, "rid": resource_id},
        ))
    if not row or not row.get("url"):
        raise HTTPException(404, "Material not found or has no URL")

    url = row["url"]
    # Defensive: some Brightspace links are mis-stitched as
    # https://brightspace.nyu.eduhttps://docs.google.com/... — peel the
    # inner URL back out so we don't 502.
    if "https://" in url[8:]:
        url = "https://" + url.split("https://", 2)[-1]

    cache_key = hashlib.sha1(url.encode()).hexdigest()[:16]
    cache_path = f"/tmp/syllabus-files/{cache_key}"
    cache_meta = f"{cache_path}.ct"
    os.makedirs("/tmp/syllabus-files", exist_ok=True)

    if os.path.exists(cache_path) and os.path.exists(cache_meta):
        with open(cache_path, "rb") as f:
            body = f.read()
        with open(cache_meta) as f:
            content_type = f.read().strip()
    else:
        cookies = _cookies_for(email, _resource_host(url))
        download_url = _canvas_rewrite_url(url)
        try:
            async with httpx.AsyncClient(
                cookies=cookies, follow_redirects=True, timeout=60,
                headers={"User-Agent": "Mozilla/5.0 Dio/syllabus-proxy",
                         "Accept": "*/*"},
            ) as client:
                r = await client.get(download_url)
                r.raise_for_status()
                body = r.content
                content_type = (r.headers.get("content-type") or "application/octet-stream").split(";")[0].strip()
        except httpx.HTTPError as e:
            raise HTTPException(502, f"Could not fetch from LMS: {e}")
        with open(cache_path, "wb") as f:
            f.write(body)
        with open(cache_meta, "w") as f:
            f.write(content_type)

    # Magic-byte sniff — LMSes regularly lie in content-type for PDFs.
    if body[:4] == b"%PDF":
        content_type = "application/pdf"

    # Defense against the "session expired → LMS redirects to SSO →
    # endpoint returns the SSO login HTML in the body" pattern. If we
    # asked for a syllabus PDF but got HTML back, that's not a viewable
    # file — it's authentication failure. Refuse rather than serve the
    # login page inside our iframe (which would visually look like the
    # student left Dio). The frontend's renderIngestionPending kicks in
    # on this 502, prompting a re-sync / re-auth instead.
    head = (body[:512] or b"").lstrip().lower()
    looks_html = (
        content_type.startswith("text/html")
        or head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
    )
    if looks_html and not body[:4] == b"%PDF":
        # Bust the cache — we don't want to keep serving the SSO page.
        try:
            os.remove(cache_path); os.remove(cache_meta)
        except Exception:
            pass
        raise HTTPException(
            502,
            "LMS session expired or this resource isn't a viewable file. "
            "Re-authenticate and re-sync to ingest a usable copy.",
        )

    safe_name = (row.get("title") or "syllabus").replace('"', "")
    headers = {
        "Content-Disposition": f'inline; filename="{safe_name}"',
        "Cache-Control": "private, max-age=3600",
        # Belt-and-braces against any iframe-busting redirect logic the
        # original PDF might try via Content-Security-Policy.
        "X-Frame-Options": "SAMEORIGIN",
    }
    return Response(content=body, media_type=content_type, headers=headers)


# ---------------------------------------------------------------------------
# RAG chat over a single syllabus
# ---------------------------------------------------------------------------

class SyllabusChatRequest(BaseModel):
    question: str
    history: list[dict] | None = None
    top_k: int = 6


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


JINA_URL = os.environ.get("JINA_URL", "http://172.17.0.1:8089/v1")
JINA_MODEL = os.environ.get("JINA_MODEL", "jina-embeddings-v2-base-code")


async def _embed_question(text: str) -> list[float]:
    """Embed the user's question with the SAME model used to embed the
    chunks at write time, so cosine scoring is meaningful.

    ContentExtractor in material_extractor.py emits chunks via local
    MiniLM-L6-v2 (384-dim) — Jina (768-dim) is configured but the
    service isn't running on this box so it falls back to local for
    every chunk. The legacy `_embed_question` here was hitting Jina,
    producing a 768-dim query vector that mis-matched every 384-dim
    chunk → cosine returned 0 → top-k was effectively random.

    Direct local call (no HTTP round-trip) — embedder is process-local
    and lru_cached, so this is also faster than the previous shape."""
    from app.graph.embedder import embed_text as _local_embed
    # input_type='query' applies Voyage's query-side normalisation —
    # ~3-5 NDCG points over using 'document' for both sides.
    return _local_embed(text, input_type="query")


async def _on_the_fly_pdf_text(
    *, student_email: str, resource_id: str, url: str
) -> str:
    """When no :LMSChunk exists for this syllabus yet (ContentExtractor
    hasn't run / is still in flight), fetch the original PDF using the
    student's PortalSession cookies and run pypdf locally so chat has
    REAL syllabus text instead of just the title.

    Cheap: byte cache shared with /api/syllabus/{id}/file means each
    document is fetched at most once per container lifetime."""
    import hashlib
    import os
    from app.sync.material_extractor import (
        _canvas_rewrite_url, _resource_host, _cookies_for, _bytes_to_text,
    )

    cache_key = hashlib.sha1(url.encode()).hexdigest()[:16]
    cache_path = f"/tmp/syllabus-files/{cache_key}"
    cache_meta = f"{cache_path}.ct"
    os.makedirs("/tmp/syllabus-files", exist_ok=True)

    if os.path.exists(cache_path) and os.path.exists(cache_meta):
        with open(cache_path, "rb") as f:
            body = f.read()
        with open(cache_meta) as f:
            content_type = f.read().strip()
    else:
        cookies = _cookies_for(student_email, _resource_host(url))
        download_url = _canvas_rewrite_url(url)
        async with httpx.AsyncClient(
            cookies=cookies, follow_redirects=True, timeout=60,
            headers={"User-Agent": "Mozilla/5.0 Dio/syllabus-chat",
                     "Accept": "*/*"},
        ) as client:
            r = await client.get(download_url)
            r.raise_for_status()
            body = r.content
            content_type = (r.headers.get("content-type") or "application/octet-stream").split(";")[0].strip()
        with open(cache_path, "wb") as f:
            f.write(body)
        with open(cache_meta, "w") as f:
            f.write(content_type)

    if body[:4] == b"%PDF":
        content_type = "application/pdf"
    return _bytes_to_text(body, content_type, url)


@router.post("/syllabus/{resource_id}/chat")
async def syllabus_chat(resource_id: str, body: SyllabusChatRequest, request: Request):
    """RAG over a specific syllabus document.

    Two retrieval paths:
      1. Indexed :LMSChunk → vector search via Jina + Qwen answer (best,
         used when ContentExtractor has already processed this resource).
      2. On-the-fly: pull the cached PDF/DOCX bytes, run pypdf locally,
         pass the head of the document straight to Qwen (used until the
         extractor has populated chunks).

    The user-visible behaviour is identical — both paths talk to the
    same local Qwen via app.qwen.chat_json.  Difference is only that
    path #1 gives precise citations + a slimmer prompt; path #2 is the
    fallback that prevents the chat from being a dead end."""
    from app.qwen import chat_json as qwen_chat_json, QwenError

    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    question = (body.question or "").strip()
    if not question:
        raise HTTPException(400, "Empty question")

    graph = get_student_graph(email)
    # Lookup same as /text — try LMSResource first, fall back to LMSAssignment.
    result = graph.query(
        """
        MATCH (r:LMSResource {student_email: $email})
        WHERE coalesce(r.resource_id, r.id) = $rid
        OPTIONAL MATCH (c:LMSCourse {student_email: $email})
                      -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r)
        RETURN r.title AS title, r.summary AS summary,
               r.url AS url,
               coalesce(r.resource_type, r.type) AS file_type,
               coalesce(r.material_kind, r.kind) AS kind,
               c.title AS course_title, c.code AS course_code
        LIMIT 1
        """,
        {"email": email, "rid": resource_id},
    )
    meta = first_dict(result)
    if not meta:
        result = graph.query(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $rid})
            OPTIONAL MATCH (c:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT]->(a)
            RETURN a.title AS title, a.summary AS summary,
                   a.html_url AS url,
                   'assignment' AS file_type,
                   'assignment' AS kind,
                   c.title AS course_title, c.code AS course_code
            LIMIT 1
            """,
            {"email": email, "rid": resource_id},
        )
        meta = first_dict(result)
    if not meta:
        raise HTTPException(404, "Material not found")

    chunk_rows = graph.query(
        """
        MATCH (r:LMSResource {student_email: $email})-[:HAS_CHUNK]->(ch:LMSChunk)
        WHERE coalesce(r.resource_id, r.id) = $rid
        RETURN ch.id AS id, ch.text AS text, ch.embedding AS embedding
        """,
        {"email": email, "rid": resource_id},
    )
    if not chunk_rows.result_set:
        chunk_rows = graph.query(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $rid})
                  -[:HAS_CHUNK]->(ch:LMSChunk)
            RETURN ch.id AS id, ch.text AS text, ch.embedding AS embedding
            """,
            {"email": email, "rid": resource_id},
        )

    citations: list[dict] = []
    retrieval_mode: str
    if chunk_rows.result_set:
        retrieval_mode = "chunks+rerank"
        # Conversation-aware retrieval: when history exists, compose the
        # embedded string from prior topic + question so follow-ups like
        # "why" / "tell me more" hit the right neighbourhood of the
        # syllabus instead of generic word vectors.  Same shape as the
        # today / course / concept fix.
        from app.chat.retrieval_query import compose_retrieval_query
        retrieval_str = compose_retrieval_query(question, body.history)
        try:
            qvec = await _embed_question(retrieval_str)
        except (httpx.HTTPError, KeyError) as e:
            raise HTTPException(503, f"Embed service unavailable: {e}")
        # Stage 1 — cosine pool the top 50 candidates (cheap, ~1800 chunks
        # max so this is bounded). The reranker decides the final order.
        scored = [
            {**dict(zip(["id", "text", "embedding"], row)),
             "score": _cosine(qvec, row[2] or [])}
            for row in chunk_rows.result_set
        ]
        scored.sort(key=lambda x: x["score"], reverse=True)
        pool = scored[:50]
        # Stage 2 — cross-encoder rerank, take final top_k. Embedding-first
        # architecture: this is what lets a small LLM read the right
        # chunks instead of a big LLM compensating for noisy retrieval.
        from app.graph import reranker
        top = reranker.rerank(question, pool, text_key="text",
                              top_k=int(body.top_k))
        # Debug trace — shows which chunks won cosine and reranker so we
        # can diagnose retrieval misses. Tag with the resource_id so we
        # can grep by syllabus.
        try:
            cos_top = [(c["id"][-15:], round(c["score"], 4),
                        (c["text"] or "")[:100].replace("\n", " "))
                       for c in pool[:5]]
            rr_top = [(c["id"][-15:], round(c.get("rerank_score", 0), 4),
                       round(c.get("score", 0), 4),
                       (c["text"] or "")[:100].replace("\n", " "))
                      for c in top]
            logger.info("[syllabus-chat] rid=%s q=%r cos_top5=%s rr_top=%s",
                        resource_id[:30], question[:60], cos_top, rr_top)
        except Exception:
            pass
        citations = [
            {
                "chunk_id": c["id"],
                "score": round(c.get("rerank_score", c["score"]), 4),
                "preview": (c["text"] or "")[:200],
            }
            for c in top
        ]
        context_blocks = "\n\n".join(
            f"[Chunk {i+1}]\n{c['text']}" for i, c in enumerate(top)
        )
    else:
        # On-the-fly path — pull the PDF / DOCX bytes and parse locally.
        url = meta.get("url") or ""
        # Un-mangle the malformed "https://brightspace.nyu.eduhttps://docs..." URLs.
        if "https://" in url[8:]:
            url = "https://" + url.split("https://", 2)[-1]
        full_text = ""
        if url:
            try:
                full_text = await _on_the_fly_pdf_text(
                    student_email=email, resource_id=resource_id, url=url,
                )
            except Exception as e:
                logger.warning("[syllabus-chat] on-the-fly parse failed for %s: %s",
                               resource_id, e)
        if full_text:
            retrieval_mode = "on_the_fly_pdf"
            # Cap at ~12k chars to keep Qwen prompt within window; head of the
            # PDF is where syllabus meta (textbooks, grading, contact, schedule)
            # lives. Far cheaper than an embed pass for a 1-shot question.
            context_blocks = f"[Full document (first chars)]\n{full_text[:12000]}"
        else:
            retrieval_mode = "summary_only"
            context_blocks = (
                f"[Summary] {meta.get('summary') or '(no extracted text yet — only the document title is known)'}"
            )

    system = (
        "/no_think\n"
        "You are a syllabus assistant helping a college student understand a "
        "specific course's syllabus.  Answer using ONLY the retrieved context "
        "below.\n\n"
        "RULES FOR LABELED FIELDS — read carefully:\n"
        "When the syllabus labels a field (Email:, Phone:, Office:, "
        "Instructor:, Room:, Schedule:, etc.), surface the value VERBATIM "
        "as written in the document.  Do NOT apply external knowledge to "
        "validate, correct, or reject the value — even if a domain, format, "
        "or spelling looks unusual.  The syllabus is the source of truth, "
        "not your priors.  If you suspect the text was mangled by PDF "
        "extraction (missing letters, broken spacing), surface it verbatim "
        "AND flag the suspected corruption so the student can verify.  "
        "Never silently drop a labeled field.\n\n"
        "For other content (books, grading, attendance, deadlines, policy), "
        "quote or paraphrase the syllabus directly.  If the context doesn't "
        "cover the question, say so plainly.\n\n"
        "Output ONLY a JSON object with key \"answer\" (string).  No reasoning, "
        "no preamble, no code fences."
    )
    user_payload = (
        f"Course: {meta.get('course_title') or '?'} ({meta.get('course_code') or ''})\n"
        f"Document: {meta.get('title') or '(untitled)'}\n\n"
        f"Retrieved context:\n---\n{context_blocks}\n---\n\n"
        f"Student question: {question}\n\n"
        f"Respond with ONLY a JSON object: {{\"answer\": \"...\"}}"
    )
    messages: list[dict] = [{"role": "system", "content": system}]
    for h in (body.history or [])[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_payload})

    try:
        bundle = await qwen_chat_json(messages, max_tokens=1200, temperature=0.3)
    except QwenError as e:
        raise HTTPException(503, f"LLM error: {e}")

    answer = (bundle or {}).get("answer") if isinstance(bundle, dict) else None
    if not answer:
        answer = ("I couldn't form an answer from the syllabus content.  "
                  "Try asking about a specific section: grading, attendance, "
                  "books, deadlines, instructor policy, or a topic schedule.")

    return {
        "ok": True,
        "answer": answer,
        "citations": citations,
        "retrieval_mode": retrieval_mode,
        "course": {"title": meta.get("course_title"), "code": meta.get("course_code")},
        "syllabus_title": meta.get("title"),
    }
