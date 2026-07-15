"""Readable-text extraction for external reading links.

Whole-page ``soup.get_text()`` ships the source site's chrome — sidebar menus,
breadcrumbs, footers — as if it were the reading itself (COMP I week 3:
"Papism as the Oldest Protestantism" opened on a full screen of
orthodoxinfo.com nav links before the article). ``extract_readable`` isolates
the article body with trafilatura and falls back to the full-page sweep when
extraction comes back empty or suspiciously thin — degrade to
noisy-but-complete, never to silent loss.

Populi's own lesson-content iframes keep using ``full_page_text``: they are
bare prose pages with no chrome, and readability heuristics could only
subtract from them.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# hosts whose pages are player chrome, not readable text — never scrape
VIDEO_HOSTS = ("youtube.com", "youtu.be", "vimeo.com")

# below this, assume trafilatura misread the layout and fall back
_MIN_EXTRACT_CHARS = 400


def is_video_url(url: str) -> bool:
    host = re.sub(r"^https?://", "", (url or "").lower()).split("/", 1)[0]
    host = host.split("@")[-1].split(":")[0]
    return any(host == h or host.endswith("." + h) for h in VIDEO_HOSTS)


def full_page_text(body: bytes) -> str:
    """The original whole-page sweep — keeps everything, chrome included."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(["script", "style", "nav", "header", "footer"]):
        tag.decompose()
    text = soup.get_text("\n")
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


# a line that must keep its own line inside a block: markdown heading/list/
# quote/table row, or verse-style "1:2" / "3." numbering
_LINE_KEEP = re.compile(r"^(?:[#>|]|[-*•]\s|\d+[:.]\d|\(?\d+\)?[.)]\s)")


def _reflow(md: str) -> str:
    """Markdown blocks → reader text: blank lines separate paragraphs, and
    hard-wrapped source lines merge into flowing prose (the reader renders
    p.plain with pre-wrap, so stray newlines become the narrow-column effect).
    Blocks that are genuinely line-structured — verses, lists, tables — keep
    their line breaks."""
    out = []
    for b in re.split(r"\n\s*\n", md.strip()):
        lines = [ln.strip() for ln in b.split("\n") if ln.strip()]
        if not lines:
            continue
        structured = sum(1 for ln in lines if _LINE_KEEP.match(ln)) \
            >= max(2, len(lines) // 2)
        joined = "\n".join(lines) if structured else " ".join(lines)
        out.append(re.sub(r"^#{1,6}\s*", "", joined))
    text = "\n\n".join(p for p in out if p.strip())
    # the reader displays raw text — markdown emphasis reads as noise
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"\1", text)
    # verse-numbered translations (Lightfoot et al.) collapse "ways.1:2 The"
    # when <br> runs are dropped — give the verse marker its space back
    return re.sub(r"([.;:,!?}\)])(\d+:\d+\s)", r"\1 \2", text)


def extract_readable(body: bytes, url: str = "") -> str:
    """Article body only, blank-line-separated paragraphs (the reader splits
    on blank lines — see material.html fillSheet)."""
    txt = None
    try:
        import trafilatura
        tree = trafilatura.load_html(body)
        if tree is not None:
            txt = trafilatura.extract(
                tree, url=url or None, include_comments=False,
                include_tables=True, favor_precision=True,
                output_format="markdown")
    except Exception as e:
        logger.warning("[readable] trafilatura failed for %s: %s", url, e)
    if txt and len(txt.strip()) >= _MIN_EXTRACT_CHARS:
        return _reflow(txt)
    return full_page_text(body)
