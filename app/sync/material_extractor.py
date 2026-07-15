"""Course-material extractor + semantic-understanding worker.

For every :LMSResource node (and any :LMSAssignment with a description) that
hasn't been processed yet:

  1. Fetch the URL using the student's PortalSession cookies.
  2. Parse the response based on Content-Type → plaintext.
  3. Chunk the plaintext (~1500 chars / ~50-char overlap).
  4. Embed each chunk via the existing /api/embed Jina pipeline → :LMSChunk.
  5. Run Qwen 3.6 27B for summary + concepts + prerequisites + objectives.
  6. Upsert :LMSConcept nodes (deduped per-course by lowercased name) and
     wire MENTIONS edges from the Material to each Concept, plus COVERS
     from the parent Course.
  7. Mark the material `processed_at` so subsequent runs are idempotent.

This is the heart of the platform's value prop — turning a raw resource
URL into a queryable, semantically-linked node in the student's knowledge
graph.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from io import BytesIO
from typing import Any

import httpx

from app.neo4j_driver import get_student_graph
from app.qwen import QwenError, understand_material

logger = logging.getLogger(__name__)

CHUNK_SIZE = 1500           # ~375 tokens at 4 chars/token
CHUNK_OVERLAP = 150
MAX_FETCH_BYTES = 8 * 1024 * 1024  # 8 MB hard cap per resource
# Pure Chrome UA — no "Dio/..." suffix. NYU's WAF (and other CDN bot
# filters) reject Mozilla strings that contain bot-y custom tokens with
# 403 Forbidden. Tested: 11 www.nyu.edu pages were 403-ing with the
# branded UA above and started returning HTML the moment this changed.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Some public-web hosts (NYU marketing pages, university portals) refuse
# servers that send the bare httpx fetch headers — they want a fuller
# browser shape. We pass these *in addition to* the User-Agent for any
# off-LMS host (LMS hosts read just UA + cookies, anything more confuses
# Brightspace's Canvas content API).
BROWSER_LIKE_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    # Intentionally NO Accept-Encoding — let httpx negotiate. Advertising
    # `br` (brotli) here makes some servers return brotli-encoded bytes
    # that httpx can't decompress without the optional brotli package,
    # producing binary garbage downstream.
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-User": "?1",
    "Sec-Fetch-Dest": "document",
}


# ---------------------------------------------------------------------------
# Cookie loading — reuse the captured PortalSession for the resource's host
# ---------------------------------------------------------------------------

def _cookies_for(student_email: str, host: str) -> dict[str, str]:
    """Return a name→value cookie dict keyed by the host most likely to serve
    the resource.  Falls back to any session for the student."""
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (ps:PortalSession {student_email: $email})
        WHERE ps.status = 'active'
          AND (ps.university_domain = $host OR $host ENDS WITH ps.university_domain)
        RETURN ps.cookies_json AS cookies LIMIT 1
        """, {"email": student_email, "host": host})
    if not result.result_set:
        result = graph.query("""
            MATCH (ps:PortalSession {student_email: $email})
            WHERE ps.status = 'active'
            RETURN ps.cookies_json AS cookies LIMIT 1
            """, {"email": student_email})
    if not result.result_set:
        return {}
    try:
        raw = json.loads(result.result_set[0][0])
    except (TypeError, json.JSONDecodeError):
        return {}
    out: dict[str, str] = {}
    if isinstance(raw, list):
        for c in raw:
            name, value = c.get("name"), c.get("value")
            if name and value:
                out[name] = value
    elif isinstance(raw, dict):
        out = {k: v for k, v in raw.items() if isinstance(v, str)}
    return out


# ---------------------------------------------------------------------------
# Fetching + parsing
# ---------------------------------------------------------------------------

def _canvas_rewrite_url(url: str) -> str:
    """Rewrite Canvas browser URLs to API equivalents that respond to plain
    cookie-auth GETs:

      /courses/<cid>/files/<fid>?wrap=1
        → same path with ?download=1&download_frd=1 (real file bytes)
      /courses/<cid>/assignments/<aid>
        → /api/v1/courses/<cid>/assignments/<aid>?include[]=submission
        (returns JSON with the description body)
      /courses/<cid>/pages/<slug>
        → /api/v1/courses/<cid>/pages/<slug> (JSON with body)
    """
    if "instructure.com" not in url:
        return url
    # Files
    if "/files/" in url:
        if "?" in url:
            base, _, _ = url.partition("?")
            return base + "?download=1&download_frd=1"
        return url + "?download=1&download_frd=1"
    # Assignments → API
    m = re.match(r"^(https?://[^/]+)/courses/(\d+)/assignments/(\d+)/?$", url)
    if m:
        host, cid, aid = m.groups()
        return f"{host}/api/v1/courses/{cid}/assignments/{aid}?include[]=description"
    # Pages → API
    m = re.match(r"^(https?://[^/]+)/courses/(\d+)/pages/([^/?#]+)", url)
    if m:
        host, cid, slug = m.groups()
        return f"{host}/api/v1/courses/{cid}/pages/{slug}"
    return url


def _encode_lms_url(url: str) -> str:
    """URL-encode special chars in the LMS file path that fetchers
    routinely misinterpret. Most-cited offender: `#` in filenames
    (e.g. "/content/enforced/…/#Vocal Health.pdf") — httpx parses
    unencoded `#` as the URL fragment delimiter and only requests
    the part BEFORE it, getting back the directory listing instead
    of the file.

    Idempotent: a URL that already has `%23` is unchanged.

    Scope: only re-encodes the PATH portion. Query string and any
    pre-existing fragment are left alone (LMS file URLs don't use
    real fragments — the dashboard's #view=FitH PDF-viewer hint is
    added to a separate URL that doesn't pass through here).
    """
    from urllib.parse import urlsplit, urlunsplit, quote
    parts = urlsplit(url)
    # If urlsplit pulled `#X` off as fragment, restore it INTO the path.
    # LMS file URLs use `#` as a literal filename char, never as a real
    # SPA fragment. Quote-encode it as part of the path.
    path = parts.path
    if parts.fragment:
        path = path + "#" + parts.fragment
    # Re-encode the path. safe='/' keeps slashes, '%' avoids double-
    # encoding any %XX sequences already present.
    safe_path = quote(path, safe='/%')
    return urlunsplit((parts.scheme, parts.netloc, safe_path, parts.query, ''))


def _is_lms_host(host: str) -> bool:
    """LMS hosts read just UA + cookies. Off-LMS public-web hosts (NYU
    marketing pages, university portals, third-party academic sites)
    need a fuller browser header set to bypass bot filters."""
    h = (host or "").lower()
    return bool(
        "brightspace" in h or "canvas" in h or "blackboard" in h or "d2l." in h
        or "instructure.com" in h
    )


async def _fetch_google_workspace_if_applicable(url: str, student_email: str) -> tuple[bytes, str] | None:
    """If `url` points at a Google Doc/Sheet/Slides/Drive resource we know
    how to ingest, fetch it via the Google Workspace APIs using the
    student's stored access_token. Returns None if this isn't a Google
    URL OR the student has no Google OAuth token (the caller falls back
    to plain httpx — which will 401 for private docs and write the
    structured status).

    Sites + Forms raise inside fetch_google_workspace (no clean API yet)
    so they surface as fetch_failed with a specific reason instead of
    silently falling through to httpx + getting a generic 401.
    """
    from app.sync.google_workspace import is_google_workspace_url, fetch_google_workspace
    if not is_google_workspace_url(url):
        return None
    # Look up the student's google access_token. _ensure_fresh_token
    # handles refresh if the access_token is expired.
    try:
        from app.store import get_student_by_email
        from app.sync.run import _ensure_fresh_token
        student = get_student_by_email(student_email)
        if not student or not student.get("access_token"):
            return None  # no Google OAuth → caller's httpx will 401
        if (student.get("provider") or "").lower() != "google":
            return None  # OAuth exists but not for Google
        token = await _ensure_fresh_token(student)
    except Exception as e:
        logger.debug("could not get google token for %s: %s", student_email, e)
        return None
    return await fetch_google_workspace(url, token)


async def _fetch(url: str, cookies: dict[str, str], student_email: str = "") -> tuple[bytes, str]:
    """Fetch the URL with the given cookies. Returns (body_bytes, content_type).

    If the URL is a Google Workspace resource AND the student has Google
    OAuth, route through the Drive/Docs/Sheets/Slides APIs instead of
    httpx (which would 401 on private docs). Caller passes student_email
    so we can look up the token."""
    if student_email:
        google_result = await _fetch_google_workspace_if_applicable(url, student_email)
        if google_result is not None:
            return google_result
    download_url = _encode_lms_url(_canvas_rewrite_url(url))
    host = _resource_host(download_url)
    is_lms = _is_lms_host(host)

    headers: dict[str, str] = {
        "User-Agent": USER_AGENT,
        # Canvas refuses HTML routes without a browser-shaped Accept header,
        # so default to */*; the API routes return application/json regardless.
        "Accept": "text/html,application/json,*/*",
    }
    if not is_lms:
        # Public-web hosts: NYU WAF, marketing CDNs, etc. need to think
        # we're a real Chrome session. Drop the */* Accept and use a
        # complete browser-shaped header set.
        headers.update(BROWSER_LIKE_HEADERS)

    async with httpx.AsyncClient(
        cookies=cookies if is_lms else {},
        follow_redirects=True,
        timeout=45.0,
        headers=headers,
    ) as client:
        r = await client.get(download_url)
        r.raise_for_status()
        ct = (r.headers.get("content-type") or "").split(";")[0].lower().strip()
        body = r.content[:MAX_FETCH_BYTES]
    return body, ct


def _canvas_json_to_text(body: bytes) -> str:
    """Canvas API returns JSON like {"description": "<p>...</p>", "name": "...",
    "body": "<p>...</p>", "message": "..."}.  Extract the rich-text field and
    strip HTML to plaintext."""
    try:
        data = json.loads(body)
    except (ValueError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    chunks: list[str] = []
    for key in ("description", "body", "message", "syllabus_body"):
        v = data.get(key)
        if isinstance(v, str) and v.strip():
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(v, "html.parser")
            chunks.append(soup.get_text("\n", strip=True))
    name = data.get("name") or data.get("title")
    if isinstance(name, str):
        chunks.insert(0, name)
    return "\n\n".join(chunks).strip()


def _parse_pdf(body: bytes) -> str:
    # An expired LMS session serves an HTML SSO wall (or a truncated/error
    # body) at a .pdf URL.  pypdf raises PdfStreamError on those, which used
    # to crash the whole per-resource pipeline.  Bail to "" so the caller's
    # auth-wall / no-content heuristic classifies it (retriably) instead.
    try:
        # footnote-aware first: keeps page-bottom citations from splicing
        # mid-sentence into the text (shared with the Populi embed pipeline)
        from app.populi.embed_materials import (extract_pdf_footnote_aware,
                                                resolve_footnotes_plain)
        fn_text = extract_pdf_footnote_aware(body)
        if fn_text:
            return resolve_footnotes_plain(fn_text)
    except Exception as e:
        logger.debug("footnote-aware pdf extract unavailable: %s", e)
    from pypdf import PdfReader
    from pypdf.errors import PdfError
    try:
        reader = PdfReader(BytesIO(body))
        parts: list[str] = []
        for page in reader.pages:
            try:
                parts.append(page.extract_text() or "")
            except Exception as e:
                logger.debug("pdf page extract error: %s", e)
        return "\n\n".join(p for p in parts if p)
    except (PdfError, OSError, ValueError) as e:
        logger.debug("pdf parse failed (not a real PDF? %d bytes): %s",
                     len(body), e)
        return ""


def _parse_docx(body: bytes) -> str:
    from docx import Document
    doc = Document(BytesIO(body))
    return "\n".join(p.text for p in doc.paragraphs if p.text)


def _parse_html(body: bytes) -> str:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    return re.sub(r"\n{3,}", "\n\n", text)


def _bytes_to_text(body: bytes, content_type: str, url: str) -> str:
    ct = content_type or ""
    looks_pdf = "pdf" in ct or url.lower().endswith(".pdf")
    # Trust the bytes over the URL: a .pdf link that actually returns HTML
    # (the SSO login wall on an expired session) must be parsed as HTML so
    # the auth-wall heuristic can see the 'shibboleth' markers, not fed to
    # pypdf as a bogus PDF.
    if looks_pdf and body[:5] == b"%PDF-":
        return _parse_pdf(body)
    if looks_pdf and b"<html" in body[:512].lower():
        return _parse_html(body)
    if looks_pdf:
        return _parse_pdf(body)  # let the defensive parser try + bail safely
    if "wordprocessingml" in ct or url.lower().endswith(".docx"):
        return _parse_docx(body)
    # Canvas API JSON responses (assignment description, page body, etc.)
    if "application/json" in ct:
        text = _canvas_json_to_text(body)
        if text:
            return text
        # Generic JSON fallback — return raw text so Qwen can still see it.
        try:
            return body.decode("utf-8", errors="ignore")
        except Exception:
            return ""
    if "html" in ct or "<html" in body[:200].decode("utf-8", errors="ignore").lower():
        return _parse_html(body)
    if "text/" in ct:
        try:
            return body.decode("utf-8", errors="ignore")
        except Exception:
            return ""
    return ""


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------

def _chunk(text: str, *, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    text = text.strip()
    if not text:
        return []
    chunks: list[str] = []
    i = 0
    while i < len(text):
        chunks.append(text[i:i + size])
        i += size - overlap
    return chunks


# ---------------------------------------------------------------------------
# Embedding — call the workbench's Jina Code v2 embed server (768d).
# This is the same vector space used by `workbench-memory`, so chunks here
# can be queried alongside the FalkorDB memory graph if we ever bridge them.
# Falls back to the local 384d /api/embed if the Jina server is unreachable.
# ---------------------------------------------------------------------------

import os as _os
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props


async def _embed_batch(texts: list[str], fastapi_url: str) -> list[list[float]]:
    """Embed a batch of chunk texts via Voyage AI (voyage-3-large, 2048d).

    Direct call to app.graph.embedder — no HTTP round-trip through
    /api/embed, no dead-Jina probe. embed_texts is sync (httpx.Client),
    so we offload to a thread to keep the LangGraph event loop free.
    """
    if not texts:
        return []
    from app.graph.embedder import embed_texts
    return await asyncio.to_thread(embed_texts, texts, input_type="document")


# ---------------------------------------------------------------------------
# Graph writes
# ---------------------------------------------------------------------------

def _write_chunks(material_id: str, chunks: list[dict[str, Any]], *, student_email: str) -> None:
    """Write :LMSChunk nodes for one material into the student's isolated
    graph.  Previously this called get_student_graph(material_id) — which
    sanitised the resource_id into a graph name like
    student_d2l_503010_topic_12247308 and wrote chunks into a brand-new
    orphan graph the student's reads never touch. student_email is
    mandatory now."""
    if not chunks:
        return
    graph = get_student_graph(student_email)
    graph.query("""
        MATCH (m) WHERE (m.resource_id = $material_id OR m.lms_id = $material_id) AND (m:LMSResource OR m:LMSAssignment) WITH m LIMIT 1
        UNWIND $chunks AS c
        CREATE (k:LMSChunk {
            id: c.id, material_id: $material_id, position: c.position,
            text: c.text, embedding: c.embedding, created_at: $now
        })
        CREATE (m)-[:HAS_CHUNK]->(k)
        """, {"material_id": material_id, "chunks": chunks, "now": datetime.now(timezone.utc).isoformat()})


def _write_concepts(*, course_lms_id: str, material_id: str,
                    student_email: str, summary: str,
                    concepts: list[dict[str, Any]],
                    prerequisites: list[str],
                    learning_objectives: list[str],
                    material_kind: str) -> None:
    """Upsert :LMSConcept per (student_email, course_lms_id, lower(name)).
    Wires MENTIONS from the material and COVERS from the course."""
    graph = get_student_graph(student_email)
    # Stamp the material itself with its summary + kind for fast retrieval.
    result = graph.query("""
        MATCH (m) WHERE (m.resource_id = $material_id OR m.lms_id = $material_id) AND (m:LMSResource OR m:LMSAssignment) WITH m LIMIT 1
        SET m.summary = $summary,
            m.material_kind = $material_kind,
            m.prerequisites = $prerequisites,
            m.learning_objectives = $learning_objectives,
            m.processed_at = $now
        """, {"material_id": material_id, "summary": summary, "material_kind": material_kind, "prerequisites": prerequisites, "learning_objectives": learning_objectives, "now": datetime.now(timezone.utc).isoformat()})
    # Per-concept upsert + edges.  Course-scoped LMSConcept keeps the
    # graph tight, while a global :Concept node (keyed by lowercased
    # name) lets the Coach see when "Linear Regression" appears in
    # both Stats AND ML — cross-course reasoning.
    for c in concepts:
        name = (c.get("name") or "").strip()
        if not name:
            continue
        result = graph.query("""
            // Anchor: the material node (LMSResource or LMSAssignment) and
            // its course up front so they survive the WITH chain.
            MATCH (m)
            WHERE (m.resource_id = $material_id OR m.lms_id = $material_id)
              AND (m:LMSResource OR m:LMSAssignment)
            WITH m LIMIT 1
            MATCH (course:LMSCourse {student_email: $email, lms_id: $course_lms_id})
            // Per-course concept node (deduped by lower(name) within course).
            MERGE (k:LMSConcept {
                student_email: $email,
                course_lms_id: $course_lms_id,
                name_key: toLower($name)
            })
            ON CREATE SET k.name = $name, k.description = $description,
                          k.created_at = $now, k.mention_count = 0
            ON MATCH  SET k.description = coalesce(k.description, $description)
            SET k.mention_count = k.mention_count + 1,
                k.last_seen_at = $now
            // Global per-student concept node — lets the Coach see one
            // idea's footprint across every course.
            MERGE (g:Concept {
                student_email: $email,
                name_key: toLower($name)
            })
            ON CREATE SET g.name = $name, g.created_at = $now,
                          g.course_count = 0, g.mention_count = 0
            SET g.last_seen_at = $now,
                g.mention_count = g.mention_count + 1
            // Edges
            MERGE (course)-[:COVERS]->(k)
            MERGE (k)-[:CANONICALIZES_AS]->(g)
            MERGE (m)-[:MENTIONS]->(k)
            MERGE (m)-[:MENTIONS_CONCEPT]->(g)
            WITH g
            // Refresh course_count to reflect every course currently
            // covering this canonical concept.
            OPTIONAL MATCH (c2:LMSCourse {student_email: $email})-[:COVERS]->(:LMSConcept)-[:CANONICALIZES_AS]->(g)
            WITH g, count(DISTINCT c2) AS cc
            SET g.course_count = cc
            """, {"email": student_email, "course_lms_id": course_lms_id, "material_id": material_id, "name": name, "description": c.get("description") or "", "now": datetime.now(timezone.utc).isoformat()})


def _mark_failed(material_id: str, reason: str, *, student_email: str,
                 status: str = "failed") -> None:
    """Set processed_at + process_error + extraction_status on the
    material so the sweeper doesn't pick it again AND so future audits
    can SELECT instead of guess.

    `status` is a structured enum so the dashboard / coverage reports
    can filter without parsing free-text reasons:
      fetch_failed        — HTTP error, redirect to login, DNS, etc.
      no_content          — fetched ok but bytes → <100 chars
      qwen_failed         — text extracted but Qwen rejected
      missing_metadata    — url/email/course missing on the node
      crash               — uncaught exception in process_resource
      auth_required       — fetched but landed on login wall (heuristic)
      unsupported_format  — kind we don't yet have a parser for

    student_email is mandatory — previously the function used material_id
    as the graph key, which routed writes to a brand-new orphan graph
    the student's reads never touch."""
    graph = get_student_graph(student_email)
    graph.query(
        "MATCH (m) WHERE (m.resource_id = $material_id OR m.lms_id = $material_id) AND (m:LMSResource OR m:LMSAssignment) "
        "WITH m LIMIT 1 "
        "SET m.processed_at = $now, "
        "    m.process_error = $reason, "
        "    m.extraction_status = $status",
        {
            "material_id": material_id,
            "reason": reason[:500],
            "status": status,
            "now": datetime.now(timezone.utc).isoformat(),
        },
    )


def _mark_ok(material_id: str, *, student_email: str, chunks: int, chars: int) -> None:
    """Set extraction_status='ok' on a material that finished cleanly,
    so coverage reports can distinguish "indexed" from "tried but empty"."""
    graph = get_student_graph(student_email)
    graph.query(
        "MATCH (m) WHERE (m.resource_id = $material_id OR m.lms_id = $material_id) AND (m:LMSResource OR m:LMSAssignment) "
        "WITH m LIMIT 1 "
        "SET m.extraction_status = 'ok', "
        "    m.extraction_chunks = $chunks, "
        "    m.extraction_chars = $chars, "
        "    m.process_error = NULL",
        {
            "material_id": material_id,
            "chunks": int(chunks),
            "chars": int(chars),
        },
    )


# ---------------------------------------------------------------------------
# Per-resource pipeline
# ---------------------------------------------------------------------------

def _resource_host(url: str) -> str:
    m = re.match(r"https?://([^/]+)/", url)
    return m.group(1) if m else ""


async def process_resource(*, material: dict, fastapi_url: str) -> dict:
    """Run the full pipeline for one :LMSResource node. Returns a stat dict."""
    material_id = material["id"]
    url = material.get("url") or ""
    title = material.get("title") or ""
    course_title = material.get("course_title") or ""
    course_lms_id = material.get("course_lms_id") or ""
    student_email = material.get("student_email") or ""
    if not url or not student_email or not course_lms_id:
        _mark_failed(material_id, "missing_url_or_metadata",
                     student_email=student_email, status="missing_metadata")
        return {"id": material_id, "status": "skipped", "reason": "missing_metadata"}

    cookies = _cookies_for(student_email, _resource_host(url))
    try:
        # student_email lets _fetch route Google URLs through the
        # Workspace ingestor instead of trying an unauthenticated httpx.
        body, ct = await _fetch(url, cookies, student_email=student_email)
    except httpx.HTTPError as e:
        # Google Workspace failures use a more specific status so the
        # coverage report can route them to "needs Drive OAuth" not
        # "generic fetch fail".  A 401 on a Google URL when the student has
        # no Google token connected is the common case — classify it as
        # google_auth_required so the UI prompts "connect Google Drive"
        # instead of a meaningless generic fetch error.
        from app.sync.google_workspace import GoogleIngestError, is_google_workspace_url
        if isinstance(e, GoogleIngestError):
            status = "google_unsupported"
        elif is_google_workspace_url(url):
            status = "google_auth_required"
        else:
            status = "fetch_failed"
        _mark_failed(material_id, f"{status}: {e}",
                     student_email=student_email, status=status)
        return {"id": material_id, "status": status, "reason": str(e)[:200]}

    text = _bytes_to_text(body, ct, url)
    text_stripped = text.strip()

    # Auth-wall heuristic — run REGARDLESS of length.  A login/SSO page can
    # be hundreds of chars (Google's "Sign in to continue to Google Docs"
    # wall is ~230), so the old `len < 100` gate let those through and they
    # got chunked as if they were the real document — polluting the graph
    # with a sign-in page instead of the syllabus.  Detect login markers in
    # the extracted text AND the raw body and fail retriably instead.
    from app.sync.google_workspace import is_google_workspace_url
    body_head = body[:4000].decode("utf-8", errors="ignore").lower()
    tl = text_stripped.lower()
    _LOGIN_MARKERS = (
        "shibboleth", "sso.nyu.edu", "login.microsoftonline",
        "accounts.google.com", "sign in to continue",
        "google docs: sign-in", "use guest mode to sign in",
        "forgot email?", "enter your nyu",
    )
    if any(m in body_head or m in tl for m in _LOGIN_MARKERS):
        status = ("google_auth_required" if is_google_workspace_url(url)
                  else "auth_required")
        _mark_failed(material_id,
                     f"{status} (login wall, {len(text_stripped)} chars)",
                     student_email=student_email, status=status)
        return {"id": material_id, "status": status, "chars": len(text_stripped)}
    if len(text_stripped) < 100:
        _mark_failed(material_id,
                     f"no_content ({len(text_stripped)} chars)",
                     student_email=student_email, status="no_content")
        return {"id": material_id, "status": "no_content", "chars": len(text_stripped)}

    # Chunk + embed for retrieval
    chunks = _chunk(text)
    embeddings = await _embed_batch(chunks, fastapi_url)
    chunk_records = [
        {"id": f"{material_id}_chunk_{i}", "position": i,
         "text": chunks[i], "embedding": embeddings[i] if i < len(embeddings) else None}
        for i in range(len(chunks))
    ]
    _write_chunks(material_id, chunk_records, student_email=student_email)

    # Qwen pass — summary + concepts + prerequisites + objectives
    try:
        bundle = await understand_material(
            course_title=course_title, material_title=title, content=text,
        )
    except QwenError as e:
        _mark_failed(material_id, f"qwen_failed: {e}",
                     student_email=student_email, status="qwen_failed")
        return {"id": material_id, "status": "qwen_failed", "reason": str(e)[:200]}

    _write_concepts(
        course_lms_id=course_lms_id, material_id=material_id,
        student_email=student_email,
        summary=bundle.get("summary") or "",
        concepts=bundle.get("concepts") or [],
        prerequisites=bundle.get("prerequisites") or [],
        learning_objectives=bundle.get("learning_objectives") or [],
        material_kind=bundle.get("material_kind") or "other",
    )
    _mark_ok(material_id, student_email=student_email,
             chunks=len(chunks), chars=len(text))
    return {
        "id": material_id, "status": "ok",
        "chars": len(text), "chunks": len(chunks),
        "concepts": len(bundle.get("concepts") or []),
    }


# ---------------------------------------------------------------------------
# Sweeper — find unprocessed resources and run them N at a time
# ---------------------------------------------------------------------------

# Failure statuses that can succeed on a later attempt — an expired LMS
# session (fetch lands on the SSO wall → fetch_failed/auth_required), a
# Google Doc that needs Drive OAuth, a transient network/Qwen hiccup, or an
# uncaught crash.  A manual re-sync (e.g. right after the student
# re-authenticates) re-queues these.  PERMANENT failures
# (missing_metadata, unsupported_format) stay tombstoned — retrying them
# changes nothing without a code/data fix.
_RETRIABLE_STATUSES = [
    "fetch_failed", "auth_required", "no_content",
    "qwen_failed", "crash", "google_unsupported", "google_auth_required",
]


def _list_unprocessed(student_email: str | None = None,
                      course_lms_id: str | None = None,
                      limit: int = 50,
                      retry_failed: bool = False) -> list[dict]:
    """Return :LMSResource AND :LMSAssignment nodes that haven't been
    semantically processed yet.  Assignments use html_url (the Canvas
    assignment page) as their fetchable URL.

    When `retry_failed` is set, also re-include materials whose previous
    attempt failed with a retriable status (see _RETRIABLE_STATUSES) — the
    whole point of a student-triggered re-sync is to retry the things that
    a dead session or a transient error left empty.  Without this, every
    failure is tombstoned by `processed_at` and never tried again.

    Each row carries a `node_label` so the per-resource pipeline knows
    what kind of node to MATCH/SET on."""
    # A material is eligible when it was never processed, OR (on a retry
    # sweep) when its last attempt failed retriably.
    not_done = (
        "(r.processed_at IS NULL OR r.extraction_status IN $retriable)"
        if retry_failed else "(r.processed_at IS NULL)"
    )
    # Pass 1 — :LMSResource (PDFs, files, links)
    res_where: list[str] = [
        not_done,
        "r.url IS NOT NULL AND r.url <> ''",
        "(r.resource_type IS NULL OR NOT r.resource_type IN ['video'])",
    ]
    if student_email:
        res_where.append("r.student_email = $email")
    # Path matches what CourseAgent's _persist.ts actually writes:
    #   (course)-[:HAS_MODULE]->(:LMSModule)-[:HAS_ITEM]->(:LMSResource)
    # The previous query walked [:HAS_RESOURCE|HAS_ASSIGNMENT] — a rel
    # type the writer never emits — and silently returned zero rows.
    # That's why ContentExtractor produced 0 :LMSChunk for 216 resources.
    res_cypher = f"""
        MATCH (course:LMSCourse)-[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r:LMSResource)
        WHERE {' AND '.join(res_where)}
        {'AND course.lms_id = $course_lms_id' if course_lms_id else ''}
        RETURN 'LMSResource' AS node_label,
               coalesce(r.resource_id, r.id) AS id,
               r.url AS url, r.title AS title,
               coalesce(r.resource_type, r.type) AS resource_type,
               r.student_email AS student_email,
               course.lms_id AS course_lms_id, course.title AS course_title
        LIMIT $limit
    """
    # Pass 2 — :LMSAssignment (Canvas assignment description pages)
    asg_not_done = (
        "(a.processed_at IS NULL OR a.extraction_status IN $retriable)"
        if retry_failed else "(a.processed_at IS NULL)"
    )
    asg_where: list[str] = [
        asg_not_done,
        "a.html_url IS NOT NULL AND a.html_url <> ''",
    ]
    if student_email:
        asg_where.append("a.student_email = $email")
    asg_cypher = f"""
        MATCH (course:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        WHERE {' AND '.join(asg_where)}
        {'AND course.lms_id = $course_lms_id' if course_lms_id else ''}
        RETURN 'LMSAssignment' AS node_label,
               a.lms_id AS id, a.html_url AS url, a.title AS title,
               'assignment' AS resource_type,
               a.student_email AS student_email,
               course.lms_id AS course_lms_id, course.title AS course_title
        LIMIT $limit
    """
    params: dict[str, Any] = {"limit": limit}
    if student_email:
        params["email"] = student_email
    if course_lms_id:
        params["course_lms_id"] = course_lms_id
    if retry_failed:
        params["retriable"] = _RETRIABLE_STATUSES

    # Process both queries with the student graph
    graph = get_student_graph(student_email or "")
    res_result = graph.query(res_cypher, {**params})
    asg_result = graph.query(asg_cypher, {**params})
    
    res_rows = [dict(zip([h[1] for h in res_result.header], row)) for row in res_result.result_set]
    asg_rows = [dict(zip([h[1] for h in asg_result.header], row)) for row in asg_result.result_set]
    
    # Interleave so the daemon doesn't starve one kind while chewing through
    # a huge backlog of the other (e.g. all 39 resources before any of the
    # 85 assignments).
    interleaved: list[dict] = []
    i = j = 0
    while i < len(res_rows) or j < len(asg_rows):
        if i < len(res_rows):
            interleaved.append(res_rows[i]); i += 1
        if j < len(asg_rows):
            interleaved.append(asg_rows[j]); j += 1
    return interleaved[:limit]


async def process_one_assignment(*, student_email: str, lms_id: str,
                                 fastapi_url: str = "http://localhost:8000") -> dict:
    """Process a single :LMSAssignment synchronously.  Used by the
    "Build understanding" button so the student gets fast feedback
    without waiting on a 80-item background sweep."""
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (course:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id: $lid})
        RETURN a.lms_id AS id, a.html_url AS url, a.title AS title,
               'assignment' AS resource_type, a.student_email AS student_email,
               course.lms_id AS course_lms_id, course.title AS course_title,
               'LMSAssignment' AS node_label
        """, {"email": student_email, "lid": lms_id})
    if not result.result_set:
        return {"id": lms_id, "status": "not_found"}
    rec = result.result_set[0]
    # Convert to dict format
    rec_dict = dict(zip([h[1] for h in result.header], rec))
    return await process_resource(material=dict(rec_dict), fastapi_url=fastapi_url)


async def run_sweep(*, student_email: str | None = None,
                    course_lms_id: str | None = None,
                    limit: int = 50, concurrency: int = 4,
                    retry_failed: bool = False,
                    fastapi_url: str = "http://localhost:8000") -> dict:
    """Process up to `limit` unprocessed resources, `concurrency` at a time."""
    pending = _list_unprocessed(student_email, course_lms_id, limit,
                                retry_failed=retry_failed)
    if not pending:
        return {"processed": 0, "results": []}

    sem = asyncio.Semaphore(concurrency)

    async def _go(material: dict) -> dict:
        async with sem:
            try:
                return await process_resource(material=material, fastapi_url=fastapi_url)
            except Exception as e:
                logger.exception("extractor crashed on %s", material.get("id"))
                _mark_failed(material["id"], f"crash: {e}",
                             student_email=material.get("student_email") or "",
                             status="crash")
                return {"id": material["id"], "status": "crash", "reason": str(e)[:200]}

    results = await asyncio.gather(*(_go(m) for m in pending))
    return {
        "processed": len([r for r in results if r["status"] == "ok"]),
        "total_attempted": len(results),
        "results": results,
    }


async def run_daemon(*, fastapi_url: str = "http://localhost:8000",
                     batch_size: int = 12, idle_seconds: int = 30,
                     concurrency: int = 2) -> None:
    """Long-lived sweep loop. Processes a batch, sleeps, repeats forever.

    - Never exits — every error is caught and logged so a single bad
      material can't kill the daemon.
    - Backs off exponentially when Qwen is unreachable.
    - Idle-sleeps when no unprocessed materials remain so we don't
      hammer Neo4j with empty queries.
    """
    # Skip the sweep entirely when no students exist — without this,
    # _list_unprocessed() calls get_student_graph(student_email or "")
    # and the sanitiser raises ValueError, crash-looping the daemon.
    from app.mongo_driver import get_students_collection
    if await get_students_collection().count_documents({}) == 0:
        logger.info("[material_extractor daemon] early-return: no students")
        while True:
            await asyncio.sleep(60)
    backoff = idle_seconds
    while True:
        try:
            result = await run_sweep(
                limit=batch_size, concurrency=concurrency,
                fastapi_url=fastapi_url,
            )
            attempted = result.get("total_attempted", 0)
            ok = result.get("processed", 0)
            if attempted == 0:
                # Nothing to do — long idle.
                await asyncio.sleep(idle_seconds)
                backoff = idle_seconds
                continue
            qwen_failures = sum(
                1 for r in result.get("results", [])
                if r.get("status") in {"qwen_failed", "crash"}
            )
            logger.info("[material_extractor daemon] batch ok=%d/%d (qwen_fail=%d)",
                        ok, attempted, qwen_failures)
            if qwen_failures > 0 and ok == 0:
                # Qwen looks dead — back off.
                backoff = min(backoff * 2, 600)
                logger.warning("[material_extractor daemon] all qwen calls failed — sleeping %ds", backoff)
                await asyncio.sleep(backoff)
            else:
                backoff = idle_seconds
                # Tight loop while there's still work to do.
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            logger.info("[material_extractor daemon] cancelled")
            raise
        except Exception:
            logger.exception("[material_extractor daemon] unexpected error — sleeping 60s")
            await asyncio.sleep(60)


if __name__ == "__main__":
    import sys
    student_email = sys.argv[1] if len(sys.argv) > 1 else None
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 20
    out = asyncio.run(run_sweep(
        student_email=student_email, limit=limit,
        fastapi_url="http://localhost:8000",
    ))
    print(json.dumps(out, indent=2))
