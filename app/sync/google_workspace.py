"""Google Workspace content ingestor.

Pulls text from Google Docs, Sheets, Slides, and Drive files using the
student's stored OAuth access_token. Plugs into material_extractor._fetch
so the existing chunk → embed → Qwen pipeline doesn't need to know
where the bytes came from.

Auth model:
  • Student has already completed Google OAuth (the Gmail flow added
    drive/documents/spreadsheets/presentations.readonly scopes).
  • access_token + refresh_token are stored on the Mongo `students` doc.
  • This module never opens browser windows; everything is server-side
    API calls using the bearer token.

Scope of this module:
  ✓ docs.google.com/document/d/<id>           → Docs API
  ✓ docs.google.com/spreadsheets/d/<id>       → Sheets API
  ✓ docs.google.com/presentation/d/<id>       → Slides API
  ✓ drive.google.com/file/d/<id>              → Drive API export/download
  ✗ sites.google.com/<…>                      → no clean API; defer to
                                                 openclaw scrape
  ✗ docs.google.com/forms/d/e/<…>/viewform    → no API for student-facing
                                                 forms; tag and skip

Failure behaviour mirrors httpx in material_extractor: raise
httpx.HTTPError (or our own GoogleIngestError that subclasses it) so the
caller's existing try/except writes the right extraction_status.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)


class GoogleIngestError(httpx.HTTPError):
    """Marker so material_extractor can distinguish Google failures from
    plain LMS-fetch failures and tag them with a more specific status."""


@dataclass
class GoogleKind:
    kind: str   # 'doc' | 'sheet' | 'slides' | 'drive_file' | 'site' | 'form' | 'unknown'
    file_id: str | None


# Pre-compiled URL parsers. Tested against ksm6079's actual URL shapes.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"docs\.google\.com/document/d/([^/?#]+)"),     "doc"),
    (re.compile(r"docs\.google\.com/spreadsheets/d/([^/?#]+)"), "sheet"),
    (re.compile(r"docs\.google\.com/presentation/d/([^/?#]+)"), "slides"),
    (re.compile(r"drive\.google\.com/file/d/([^/?#]+)"),         "drive_file"),
    (re.compile(r"drive\.google\.com/open\?id=([^&]+)"),         "drive_file"),
    # Order matters — forms must be detected BEFORE the generic document
    # pattern in case Google ever shortens the path.
    (re.compile(r"docs\.google\.com/forms/d/(?:e/)?([^/?#]+)"),  "form"),
    (re.compile(r"sites\.google\.com/.+"),                       "site"),
]


def classify_google_url(url: str) -> GoogleKind:
    """Return what kind of Google Workspace resource this is and its file ID.
    Returns kind='unknown' if not a Google URL — caller should fall through
    to the regular httpx fetch."""
    if not url:
        return GoogleKind("unknown", None)
    u = url.lower()
    if "google.com" not in u and "googleusercontent.com" not in u:
        return GoogleKind("unknown", None)
    for pat, kind in _PATTERNS:
        m = pat.search(url)
        if m:
            fid = m.group(1) if m.groups() else None
            return GoogleKind(kind, fid)
    return GoogleKind("unknown", None)


def is_google_workspace_url(url: str) -> bool:
    """True for any URL we know how to route through the Google APIs."""
    k = classify_google_url(url)
    return k.kind in ("doc", "sheet", "slides", "drive_file")


# ─── Per-kind fetchers ──────────────────────────────────────────────────────


async def _docs_get(file_id: str, token: str) -> bytes:
    """Pull a Google Doc's structural content via the Docs API.

    We could use Drive's export endpoint (export_mimeType=text/plain) but
    Docs API gives us paragraph-level text + headings, which preserves the
    structure the chunker uses to split sensibly. Plain-text export
    collapses everything to a flat stream.
    """
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(
            f"https://docs.googleapis.com/v1/documents/{file_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        if r.status_code != 200:
            raise GoogleIngestError(f"docs api {r.status_code}: {r.text[:160]}")
        doc = r.json()

    parts: list[str] = []
    title = (doc.get("title") or "").strip()
    if title:
        parts.append(title)
    for el in (doc.get("body") or {}).get("content") or []:
        # Paragraph elements have textRun children with .content
        para = el.get("paragraph") or {}
        for run in para.get("elements") or []:
            tr = run.get("textRun") or {}
            text = tr.get("content") or ""
            if text:
                parts.append(text)
        # Table cells — flatten by walking nested rows/cells.
        table = el.get("table") or {}
        for row in table.get("tableRows") or []:
            for cell in row.get("tableCells") or []:
                for inner in cell.get("content") or []:
                    for run in (inner.get("paragraph") or {}).get("elements") or []:
                        text = (run.get("textRun") or {}).get("content") or ""
                        if text:
                            parts.append(text)
    return "".join(parts).encode("utf-8")


async def _sheets_get(file_id: str, token: str) -> bytes:
    """Pull every cell value across every tab via the Sheets API."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        # First, list the sheet (tab) names.
        meta = await client.get(
            f"https://sheets.googleapis.com/v4/spreadsheets/{file_id}"
            "?fields=properties.title,sheets.properties.title",
            headers={"Authorization": f"Bearer {token}"},
        )
        if meta.status_code != 200:
            raise GoogleIngestError(f"sheets meta {meta.status_code}: {meta.text[:160]}")
        m = meta.json()
        sheet_titles = [
            s.get("properties", {}).get("title")
            for s in m.get("sheets", [])
            if s.get("properties", {}).get("title")
        ]
        if not sheet_titles:
            return b""
        # Batch-fetch every range.
        ranges = "&".join(f"ranges={t}" for t in sheet_titles)
        r = await client.get(
            f"https://sheets.googleapis.com/v4/spreadsheets/{file_id}/values:batchGet?{ranges}",
            headers={"Authorization": f"Bearer {token}"},
        )
        if r.status_code != 200:
            raise GoogleIngestError(f"sheets values {r.status_code}: {r.text[:160]}")
        data = r.json()

    parts: list[str] = []
    title = (m.get("properties") or {}).get("title")
    if title:
        parts.append(title)
    for rng in data.get("valueRanges") or []:
        tab = rng.get("range", "").split("!")[0]
        parts.append(f"\n## {tab}")
        for row in rng.get("values") or []:
            parts.append("\t".join(str(c) for c in row))
    return "\n".join(parts).encode("utf-8")


async def _slides_get(file_id: str, token: str) -> bytes:
    """Pull every text element from every slide via the Slides API."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.get(
            f"https://slides.googleapis.com/v1/presentations/{file_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        if r.status_code != 200:
            raise GoogleIngestError(f"slides api {r.status_code}: {r.text[:160]}")
        deck = r.json()

    parts: list[str] = []
    title = (deck.get("title") or "").strip()
    if title:
        parts.append(title)
    for i, slide in enumerate(deck.get("slides") or [], start=1):
        parts.append(f"\n## Slide {i}")
        for element in slide.get("pageElements") or []:
            shape = element.get("shape") or {}
            for tx in (shape.get("text") or {}).get("textElements") or []:
                content = (tx.get("textRun") or {}).get("content") or ""
                if content:
                    parts.append(content)
    return "".join(parts).encode("utf-8")


async def _drive_file_get(file_id: str, token: str) -> tuple[bytes, str]:
    """Download a Drive file. Returns (bytes, mime). For Google-native
    docs (Drive returns mime application/vnd.google-apps.*), we export
    as text/plain (Docs), CSV (Sheets), or text/plain (Slides). For
    binary files (PDF, DOCX, …) we use the raw download endpoint and
    let material_extractor._bytes_to_text pick the right parser."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        meta = await client.get(
            f"https://www.googleapis.com/drive/v3/files/{file_id}"
            "?fields=name,mimeType",
            headers={"Authorization": f"Bearer {token}"},
        )
        if meta.status_code != 200:
            raise GoogleIngestError(f"drive meta {meta.status_code}: {meta.text[:160]}")
        info = meta.json()
        mime = info.get("mimeType") or ""

        # Google-native formats need an export step
        export_map = {
            "application/vnd.google-apps.document":      "text/plain",
            "application/vnd.google-apps.spreadsheet":   "text/csv",
            "application/vnd.google-apps.presentation":  "text/plain",
        }
        if mime in export_map:
            r = await client.get(
                f"https://www.googleapis.com/drive/v3/files/{file_id}/export",
                params={"mimeType": export_map[mime]},
                headers={"Authorization": f"Bearer {token}"},
            )
            if r.status_code != 200:
                raise GoogleIngestError(f"drive export {r.status_code}: {r.text[:160]}")
            return r.content, export_map[mime]

        # Binary file — download raw bytes
        r = await client.get(
            f"https://www.googleapis.com/drive/v3/files/{file_id}",
            params={"alt": "media"},
            headers={"Authorization": f"Bearer {token}"},
        )
        if r.status_code != 200:
            raise GoogleIngestError(f"drive download {r.status_code}: {r.text[:160]}")
        return r.content, mime


# ─── Public entry point ─────────────────────────────────────────────────────


async def fetch_google_workspace(url: str, access_token: str) -> tuple[bytes, str]:
    """Fetch the content of a Google Workspace URL as (bytes, content_type).

    Caller must already have a fresh access_token (use _ensure_fresh_token).
    Raises GoogleIngestError on any API failure — material_extractor
    catches httpx.HTTPError (parent class) and writes status='fetch_failed'.
    Unsupported kinds (sites, forms, unknown) raise so the caller can
    tag them distinctly via extraction_status."""
    k = classify_google_url(url)
    if k.kind == "doc" and k.file_id:
        return await _docs_get(k.file_id, access_token), "text/plain"
    if k.kind == "sheet" and k.file_id:
        return await _sheets_get(k.file_id, access_token), "text/csv"
    if k.kind == "slides" and k.file_id:
        return await _slides_get(k.file_id, access_token), "text/plain"
    if k.kind == "drive_file" and k.file_id:
        return await _drive_file_get(k.file_id, access_token)
    if k.kind == "site":
        raise GoogleIngestError(
            "google sites needs openclaw scrape — no public API for non-published sites"
        )
    if k.kind == "form":
        raise GoogleIngestError(
            "google forms have no learner-side content API — form responses live behind the form"
        )
    raise GoogleIngestError(f"unrecognised google URL shape: {url[:80]}")
