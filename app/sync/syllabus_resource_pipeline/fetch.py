"""URL fetch + content extraction for syllabus external references.

Tight budget — every fetch is bounded by connect timeout (5s), read
timeout (25s), and max response size (5 MB). Sniffs content-type to
route HTML through BeautifulSoup readability-lite and PDFs through
pypdf.  Returns a uniform dict shape so downstream nodes can map
success vs error uniformly.
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timezone
from io import BytesIO
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

MAX_BYTES = 5 * 1024 * 1024
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 25.0
MAX_OUTPUT_CHARS = 50_000


async def fetch_url_content(url: str) -> dict:
    """Fetch a URL → {url, content_type, text, content_hash, fetched_at, error}.

    text is set on success; error is set on failure. Mutually exclusive.
    """
    out: dict = {
        "url": url,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    timeout = httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT)
    try:
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (dio-syllabus-resource-pipeline)"},
        ) as c:
            r = await c.get(url)
            r.raise_for_status()
            ct = (r.headers.get("content-type") or "").lower()
            out["content_type"] = ct.split(";")[0].strip() or "unknown"

            if len(r.content) > MAX_BYTES:
                out["error"] = f"too large: {len(r.content)} bytes"
                return out

            if "pdf" in ct or url.lower().endswith(".pdf"):
                text = _extract_pdf_text(r.content)
            elif "html" in ct or "xml" in ct or "text" in ct:
                text = _extract_html_text(r.content)
            else:
                out["error"] = f"unsupported content type: {out['content_type']}"
                return out

            text = (text or "").strip()
            if len(text) < 100:
                out["error"] = "no extractable text"
                return out

            text = text[:MAX_OUTPUT_CHARS]
            out["text"] = text
            out["content_hash"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    except httpx.HTTPError as e:
        out["error"] = f"http {type(e).__name__}: {str(e)[:200]}"
    except Exception as e:
        out["error"] = f"fetch {type(e).__name__}: {str(e)[:200]}"
    return out


def _extract_pdf_text(content: bytes) -> str:
    try:
        # footnote-aware first: keeps page-bottom citations from splicing
        # mid-sentence into the text (shared with the Populi embed pipeline)
        from app.populi.embed_materials import (extract_pdf_footnote_aware,
                                                resolve_footnotes_plain)
        fn_text = extract_pdf_footnote_aware(content)
        if fn_text:
            return resolve_footnotes_plain(fn_text)
    except Exception:
        pass
    from pypdf import PdfReader
    try:
        reader = PdfReader(BytesIO(content))
    except Exception:
        return ""
    parts: list[str] = []
    for page in reader.pages:
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            continue
    return "\n\n".join(p for p in parts if p)


def _extract_html_text(content: bytes) -> str:
    try:
        soup = BeautifulSoup(content, "html.parser")
    except Exception:
        return ""
    # Strip noise — scripts, styles, chrome
    for tag in soup(["script", "style", "nav", "footer", "header",
                     "aside", "form", "noscript"]):
        tag.decompose()
    main = (soup.find("main") or soup.find("article")
            or soup.body or soup)
    text = main.get_text(separator="\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text


def domain_of(url: str) -> str:
    try:
        return urlparse(url).netloc.lower() or "unknown"
    except Exception:
        return "unknown"
