"""Structured blocks → a real Microsoft Word .docx.

The same block list that drives the in-browser editor and the live
preview is rendered here into a genuine .docx so the student can hand
the file in.  No template file — we build the document programmatically
so it always matches whatever the agent + student produced.

Blocks (v2):
    {type: heading|paragraph|bullet|number|quote, level?, text}
Inline markup inside `text`: **bold**, *italic*, and [[cite:ID|loc]]
citation tokens.  Citations are expanded with the document's chosen
style and a bibliography is appended automatically.
"""

from __future__ import annotations

import io
import re
from typing import Iterable

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt

from app.homework.citation_engine import (
    bibliography_entry, bibliography_title, cited_ids, expand_tokens,
    normalize_source,
)

# Inline tokeniser: **bold**, *italic*, plain.
_INLINE = re.compile(r"(\*\*.+?\*\*|\*.+?\*)")


def _clean_level(block: dict) -> int:
    try:
        lvl = int(block.get("level") or 1)
    except (TypeError, ValueError):
        lvl = 1
    return max(1, min(3, lvl))


def _add_runs(paragraph, text: str) -> None:
    """Render inline **bold** / *italic* markup into Word runs."""
    if not text:
        return
    for piece in _INLINE.split(text):
        if not piece:
            continue
        if piece.startswith("**") and piece.endswith("**") and len(piece) > 4:
            paragraph.add_run(piece[2:-2]).bold = True
        elif piece.startswith("*") and piece.endswith("*") and len(piece) > 2:
            paragraph.add_run(piece[1:-1]).italic = True
        else:
            paragraph.add_run(piece)


def _block_para(doc, block: dict, *, by_id: dict, style: str):
    text = expand_tokens((block.get("text") or "").strip(), by_id, style)
    btype = (block.get("type") or "paragraph").lower()
    if not text:
        doc.add_paragraph("")
        return
    if btype == "heading":
        doc.add_heading(text, level=_clean_level(block))
        return
    if btype == "bullet":
        p = doc.add_paragraph(style="List Bullet")
    elif btype == "number":
        p = doc.add_paragraph(style="List Number")
    elif btype == "quote":
        try:
            p = doc.add_paragraph(style="Quote")
        except KeyError:
            p = doc.add_paragraph()
    else:
        p = doc.add_paragraph()
    _add_runs(p, text)


def build_docx(*, title: str, blocks: Iterable[dict],
               sources: Iterable[dict] | None = None,
               style: str = "mla") -> bytes:
    """Render blocks into .docx bytes, expanding citations in `style` and
    appending the bibliography."""
    blocks = list(blocks or [])
    style = (style or "mla").lower()
    by_id = {s["id"]: normalize_source(s)
             for s in (sources or []) if s and s.get("id")}

    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Georgia"
    normal.font.size = Pt(11)

    clean_title = (title or "").strip()
    if clean_title:
        heading = doc.add_heading(clean_title, level=0)
        heading.alignment = WD_ALIGN_PARAGRAPH.LEFT

    for block in blocks:
        if isinstance(block, dict):
            _block_para(doc, block, by_id=by_id, style=style)

    # ── Bibliography ────────────────────────────────────────────────────
    ids = cited_ids(blocks) or list(by_id.keys())
    entries = [by_id[i] for i in ids if i in by_id]
    if entries:
        doc.add_page_break()
        doc.add_heading(bibliography_title(style), level=1)
        # Alphabetise by author/title for the reference list.
        from app.homework.citation_engine import _sort_key
        for src in sorted(entries, key=_sort_key):
            p = doc.add_paragraph()
            p.paragraph_format.left_indent = Pt(18)
            p.paragraph_format.first_line_indent = Pt(-18)  # hanging indent
            _add_runs(p, bibliography_entry(src, style))

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
