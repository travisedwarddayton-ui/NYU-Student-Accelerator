"""Reader PDF formatting: layout-marked extraction + coherence gate.

Builds synthetic PDFs with PyMuPDF (real type sizes/positions — the same
signals pdfplumber reads back) and asserts:
  * larger/bold standalone lines become <h3> headings, title-case included
  * short display lines (TOC entries, verse) keep their line breaks
  * hard-wrapped prose still merges into paragraphs
  * a corrupt embedded OCR layer is refused by the coherence gate
"""
import fitz
import pytest

from app.populi.embed_materials import (
    COHERENT_MIN, _HD_MARK, _BR_MARK, extract_pdf_footnote_aware,
    text_coherence)
from app.populi.materials import _pdf_text_to_html

PROSE = ("It is a truth universally acknowledged, that a single man in "
         "possession of a good fortune, must be in want of a wife. However "
         "little known the feelings or views of such a man may be on his "
         "first entering a neighbourhood, this truth is so well fixed in the "
         "minds of the surrounding families, that he is considered as the "
         "rightful property of some one or other of their daughters. ")


def _build_pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 90
    page.insert_text((72, y), "Contents", fontsize=20); y += 40
    for entry in ("Introduction", "The First Voyage of Sindbad",
                  "The Second Voyage of Sindbad", "A Note on the Text"):
        page.insert_text((72, y), entry, fontsize=11); y += 18
    page2 = doc.new_page(width=595, height=842)
    y = 90
    page2.insert_text((72, y), "Introduction", fontsize=20); y += 40
    import textwrap
    for _ in range(2):
        for line in textwrap.wrap(PROSE * 2, width=88):  # fills the column
            page2.insert_text((72, y), line, fontsize=11); y += 15
        y += 15
    data = doc.tobytes()
    doc.close()
    return data


def test_layout_marks_and_reflow():
    txt = extract_pdf_footnote_aware(_build_pdf(), marks=True)
    assert txt, "marked extraction should succeed on a clean text layer"
    assert _HD_MARK + "Contents" in txt          # larger type → heading mark
    assert "Sindbad" + _BR_MARK in txt           # short line → hard line end

    html = _pdf_text_to_html(txt)
    assert _HD_MARK not in html and _BR_MARK not in html
    assert "<h3>Contents</h3>" in html
    assert "<h3>Introduction</h3>" in html
    # TOC entries stay line-separated, not merged into run-on prose
    assert "The First Voyage of Sindbad<br>The Second Voyage of Sindbad" in html
    # hard-wrapped prose merges back into a paragraph
    assert "acknowledged, that a single man in possession" in html.replace("\n", " ")


def test_ingestion_never_sees_marks():
    txt = extract_pdf_footnote_aware(_build_pdf())
    if txt is not None:   # None → plain-extraction fallback, also unmarked
        assert _HD_MARK not in txt and _BR_MARK not in txt


def test_coherence_gate():
    assert text_coherence(PROSE * 20) >= COHERENT_MIN
    # Folger-style all-caps furniture (FTLN line numbers) is not junk
    verse = "FTLN 0001 Tush, never tell me! I take it much unkindly\n" * 40
    assert text_coherence(verse) >= COHERENT_MIN
    # interleaved / dropped-glyph OCR layers are refused
    soup = ("THEL OCATION OFC ULTURE HomKi. Bhabha Londoann dN ew York "
            "Firpsutb lis1h9e9d4 byR outledge overla and dis lacemen "
            "o.cculturaLvalue are n c:f at e intersubjective ") * 20
    assert text_coherence(soup) < COHERENT_MIN
