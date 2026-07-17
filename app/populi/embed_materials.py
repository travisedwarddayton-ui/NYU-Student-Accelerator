"""4096-dim embedding of downloaded Populi course materials.

Grounding for the per-document chat is **local and private**: the material
bytes (already in GridFS) are extracted to text, chunked, and embedded with
**Qwen3-Embedding-8B (4096-d)** served locally as an OpenAI ``/v1/embeddings``
endpoint (``framework-graph/serve_embed.sh`` on :8002). Nothing leaves the box
— fitting the "formation data is sacred / no externals" constraint.

FalkorDB stores the 4096-d vectors directly (verified: 4096-d
``CREATE VECTOR INDEX`` + ``db.idx.vector.queryNodes`` both work). Each chunk
is a ``:LMSChunk`` hung off its ``:LMSResource`` inside the student's graph.

GPU reality (single 4090): the 30B chat model and this 8B embedder cannot
co-reside. Bring the embedder onto the card with ``model.sh embed`` first
(evicts the chat model), embed, then ``model.sh coder`` to restore chat. If
the endpoint is down we **fail closed** — resources are marked
``embed_status='pending'``, never fabricated vectors.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
from datetime import datetime, timezone
from io import BytesIO
from typing import Optional

import httpx
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.mongo_driver import get_db
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)

# Local Qwen3-Embedding-8B, OpenAI-compatible, on the host (:8002).
EMBED_URL = os.environ.get("POPULI_EMBED_URL", "http://host.docker.internal:8002/v1/embeddings")
EMBED_MODELS_URL = EMBED_URL.rsplit("/embeddings", 1)[0] + "/models"
EMBED_MODEL = os.environ.get("POPULI_EMBED_MODEL", "qwen3-embedding-8b")
EMBED_DIM = int(os.environ.get("POPULI_EMBED_DIM", "4096"))
CHUNK_CHARS = int(os.environ.get("POPULI_CHUNK_CHARS", "1200"))
CHUNK_OVERLAP = int(os.environ.get("POPULI_CHUNK_OVERLAP", "150"))
# Qwen embedding query instruction (documents are embedded bare).
QUERY_INSTRUCT = "Instruct: Given a question, retrieve passages that answer it\nQuery: "


class EmbedderDown(RuntimeError):
    """The local embedder is not resident on the GPU (fail-closed signal)."""


# ── embedder client ─────────────────────────────────────────────────────────
async def embedder_ready() -> bool:
    try:
        async with httpx.AsyncClient(timeout=3.0) as c:
            r = await c.get(EMBED_MODELS_URL)
            return r.status_code == 200
    except Exception:
        return False


async def embed_texts(texts: list[str], *, is_query: bool = False) -> list[list[float]]:
    """Embed via the local Qwen endpoint. Raises EmbedderDown if unreachable."""
    if not texts:
        return []
    payload_input = [QUERY_INSTRUCT + t for t in texts] if is_query else texts
    try:
        async with httpx.AsyncClient(timeout=120.0) as c:
            r = await c.post(EMBED_URL, json={"model": EMBED_MODEL, "input": payload_input})
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        raise EmbedderDown(f"embedder at {EMBED_URL} unavailable: {e}") from e
    vecs = [row["embedding"] for row in data.get("data", [])]
    if len(vecs) != len(texts):
        raise EmbedderDown(f"embedder returned {len(vecs)} vectors for {len(texts)} inputs")
    for v in vecs:
        if len(v) != EMBED_DIM:
            raise EmbedderDown(f"embedder returned dim {len(v)}, expected {EMBED_DIM}")
    return vecs


# ── text extraction ─────────────────────────────────────────────────────────
def _looks_pdf(name: str, ctype: str, data: bytes) -> bool:
    return (ctype or "").lower().find("pdf") >= 0 or name.lower().endswith(".pdf") or data[:5] == b"%PDF-"


def extract_text(data: bytes, name: str, content_type: str, *, ocr: bool = False) -> str:
    """Best-effort text extraction. Returns "" when unsupported (caller
    marks the resource so it is not silently treated as embedded).
    ``ocr=True`` allows the slow tesseract rung for unmappable-font PDFs —
    ingestion-time only."""
    name = name or ""
    ctype = content_type or ""
    try:
        if _looks_pdf(name, ctype, data):
            return _extract_pdf(data, ocr=ocr)
        low = name.lower()
        if low.endswith(".docx") or "openxmlformats" in ctype:
            return _extract_docx(data)
        if low.endswith(".doc") or ctype == "application/msword":
            return _extract_doc(data)
        if low.endswith((".txt", ".md", ".csv")) or ctype.startswith("text/"):
            return data.decode("utf-8", "ignore")
    except Exception as e:
        logger.warning("[populi embed] extract failed for %s: %s", name, e)
        return ""
    logger.info("[populi embed] no extractor for %s (%s)", name, ctype)
    return ""


# PDFs whose fonts lack a ToUnicode map extract as garbage: pdfplumber/pypdf
# emit "(cid:N)" placeholder strings, PyMuPDF emits the raw glyph ids as
# control/private-use codepoints. Both are unusable; when the mapping simply
# doesn't exist in the file, only OCR can recover real text (the glyph
# *drawings* are fine — pdf.js renders such documents correctly).
_CID_RE = re.compile(r"\(cid:\d+\)")


def _text_garbage(text: str) -> bool:
    """True when extracted text is placeholder/mojibake soup rather than
    prose: dense "(cid:N)" strings, or dense control / private-use-area /
    replacement characters."""
    if not text.strip():
        return False
    if sum(len(m) for m in _CID_RE.findall(text)) > 0.05 * len(text):
        return True
    import unicodedata
    bad = sum(
        1 for ch in text
        if ch == "�"
        or 0xE000 <= ord(ch) <= 0xF8FF
        or (ch not in "\n\t\r\x0c" and unicodedata.category(ch).startswith("C"))
    )
    return bad > 0.05 * len(text)


# A corrupt embedded OCR layer (common in scanned books) extracts as REAL
# letters that _text_garbage cannot flag: words with dropped glyphs
# ("dis lacemen" for "displacement"), stray letter fragments, foreign-script
# noise. Score windows of text for prose-intactness; the reader and the
# ingest ladder refuse to reflow a low-scoring layer — the scan itself (or
# our own confidence-filtered OCR) reads better.
COHERENT_MIN = 0.90
_WORD_RE = re.compile(r"[^\W\d_]+")
_MIXED_CAP = re.compile(r"[a-z][A-Z]")
_VOWEL = re.compile(r"[aeiouyAEIOUYÀ-ſ]")


def _window_score(t: str) -> tuple[int, int]:
    words = _WORD_RE.findall(t)
    bad = 0
    for w in words:
        if any(ord(c) > 0x24F for c in w):            # non-Latin glyph noise
            bad += 1
        elif len(w) == 1 and w.lower() not in "aio":  # stray letter fragment
            bad += 1
        elif _MIXED_CAP.search(w):                    # "cculturaLvalue"
            bad += 1
        elif len(w) > 3 and not w.isupper() and not _VOWEL.search(w):
            bad += 1    # vowelless pseudo-word (all-caps = acronym/furniture,
                        # e.g. Folger's FTLN line numbers — not junk)
    return bad, len(words)


def text_coherence(text: str) -> float:
    """Share of the text living in ~500-char windows that read as intact
    prose (1.0 = clean). Windowed so a few mangled scan pages cannot hide
    inside an otherwise-clean book-length average."""
    t = (text or "")
    for m in (_FN_START, _FN_END, _HD_MARK, _BR_MARK):
        t = t.replace(m, " ")
    if not t.strip():
        return 1.0
    win = 500
    good_w = tot_w = 0
    for i in range(0, len(t), win):
        w = t[i:i + win]
        bad, n = _window_score(w)
        if n < 8:
            continue
        tot_w += len(w)
        if bad / n <= 0.08:
            good_w += len(w)
    return good_w / tot_w if tot_w else 1.0


def _ocr_pdf(data: bytes) -> str:
    """Rasterize with PyMuPDF and OCR with tesseract. Slow (seconds per
    page, CPU) — ingestion-time only, never in a request path.

    Word-level confidence filter: tesseract reads non-text typography
    (TOC dot leaders, rules, ornaments) as letter soup, but scores it
    conf≈0 while genuine words score far higher — drop words below 10."""
    import fitz  # PyMuPDF
    import pytesseract
    from PIL import Image
    def _page_words(img):
        d = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
        lines: list[list[str]] = []
        confs: list[float] = []
        prev_key = None
        for j, word in enumerate(d["text"]):
            if not word.strip() or float(d["conf"][j]) < 10:
                continue
            confs.append(float(d["conf"][j]))
            key = (d["block_num"][j], d["par_num"][j], d["line_num"][j])
            if key != prev_key:
                lines.append([])
                prev_key = key
            lines[-1].append(word)
        return ("\n".join(" ".join(w) for w in lines),
                sum(confs) / len(confs) if confs else 0.0)

    doc = fitz.open(stream=data, filetype="pdf")
    out = []
    for i, pg in enumerate(doc):
        pix = pg.get_pixmap(dpi=200, colorspace=fitz.csGRAY)
        img = Image.frombytes("L", (pix.width, pix.height), pix.samples)
        text, conf = _page_words(img)
        if conf < 40:
            # low confidence usually means the scan is rotated (tesseract
            # reads an upside-down page as letter soup). Ask OSD for the
            # angle when available; otherwise race the 180° flip and keep
            # whichever reads better.
            rots = []
            try:
                m = re.search(r"Rotate:\s*(\d+)", pytesseract.image_to_osd(img))
                if m and int(m.group(1)) % 360:
                    rots.append(int(m.group(1)) % 360)
            except Exception:
                pass
            for rot in rots or [180]:
                t2, c2 = _page_words(img.rotate(-rot, expand=True))
                if c2 > conf:
                    text, conf = t2, c2
        out.append(text)
        if i % 10 == 0:
            logger.info("[populi embed] OCR page %d/%d", i + 1, doc.page_count)
    return "\n".join(out)


def _extract_pdf(data: bytes, *, ocr: bool = False) -> str:
    n_pages = 1
    try:
        import pdfplumber
        out = []
        with pdfplumber.open(BytesIO(data)) as pdf:
            for pg in pdf.pages:
                out.append(pg.extract_text() or "")
        n_pages = max(len(out), 1)
        text = "\n".join(out)
    except Exception:
        from pypdf import PdfReader
        reader = PdfReader(BytesIO(data))
        n_pages = max(len(reader.pages), 1)
        text = "\n".join((pg.extract_text() or "") for pg in reader.pages)

    def _too_thin(t: str) -> bool:
        # a scanned PDF extracts almost NOTHING (not garbage) — a page of
        # prose is >1000 chars, so far under ~25/page means image-only
        return len(t.strip()) < max(200, 25 * n_pages)

    if not _text_garbage(text) and not _too_thin(text) and text_coherence(text) >= COHERENT_MIN:
        # readable text layer → try the footnote-aware upgrade so page-bottom
        # citations never splice mid-sentence into chunks; falls back to the
        # plain text untouched when layout is unreadable or footnote-free
        fn_text = extract_pdf_footnote_aware(data)
        if fn_text:
            resolved = resolve_footnotes_plain(fn_text)
            if resolved and not _too_thin(resolved):
                return resolved
        return text
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(stream=data, filetype="pdf")
        retext = "\n".join(pg.get_text() for pg in doc)
        if retext.strip() and not _text_garbage(retext) and not _too_thin(retext) \
                and text_coherence(retext) >= COHERENT_MIN:
            return retext
    except Exception as e:
        logger.warning("[populi embed] pymupdf fallback failed: %s", e)
    if ocr:
        try:
            logger.warning("[populi embed] pdf text unmappable — OCR recovery started")
            retext = _ocr_pdf(data)
            if retext.strip() and not _text_garbage(retext):
                return retext
        except Exception as e:
            logger.warning("[populi embed] OCR fallback failed: %s", e)
    # Fail closed: garbage is worse than no text — the embedder marks the
    # resource unextractable and the reader falls back to the pdf.js viewer,
    # which renders the glyphs correctly regardless.
    logger.warning("[populi embed] pdf text is unmappable glyph soup; returning no text (ocr=%s)", ocr)
    return ""


# ── footnote-aware PDF extraction ───────────────────────────────────────────
# Linear extraction splices a page's footnotes into whatever sentence continues
# onto the next page. These helpers lift each page's trailing small-font
# footnote block out of the body flow; the sentinel-wrapped form lets a
# consumer re-place the notes after the paragraph they interrupted (the reader
# renders them as <aside>; ingestion re-joins them as standalone paragraphs).
_FN_START = "\x02FN\x02"
_FN_END = "\x03FN\x03"
_NOTE_NUM = re.compile(r"^\d{1,3}[\s.)]")
# Layout marks (reader path only, marks=True): the reflow cannot tell a
# title-case chapter heading or a TOC entry from hard-wrapped prose by text
# alone, so the extractor — which CAN see type size, weight and line extent —
# marks them: _HD_MARK prefixes a heading line; _BR_MARK suffixes a line
# whose type visibly stops short of the column edge (TOC entry, verse,
# title-page line) and must not be merged into the following line.
_HD_MARK = "\x02HD\x02"
_BR_MARK = "\x02BR\x02"
_BOLD_FONT = re.compile(r"bold|black|heavy|semib", re.I)


def _page_body_and_footnotes(page, prev_had_fns: bool) -> tuple[list[dict], list[str]] | None:
    """Split one pdfplumber page into (body_lines, footnote_lines).

    Body lines carry their layout facts ({t,size,bold,x0,x1}) so the caller
    can mark headings and intentional line ends for the reader; footnote
    lines stay plain text. Footnotes are the trailing block of
    clearly-smaller-font lines in the bottom half of the page. Conservative:
    when unsure, everything stays body. None = can't read the page's layout
    at all (caller falls back to plain extraction)."""
    from collections import Counter

    try:
        lines = page.extract_text_lines(strip=True, return_chars=True)
    except Exception:
        return None
    lines = sorted(lines or [], key=lambda l: l.get("top") or 0)
    if not lines:
        return [], []
    sizes: Counter = Counter()
    for ln in lines:
        for ch in ln.get("chars") or []:
            if ch.get("size"):
                sizes[round(ch["size"] * 2) / 2] += 1

    def _info(ln) -> dict:
        chars = ln.get("chars") or []
        cs = sorted(c.get("size") or 0 for c in chars)
        bold = sum(1 for c in chars if _BOLD_FONT.search(c.get("fontname") or ""))
        return {"t": ln.get("text") or "", "size": cs[len(cs) // 2] if cs else None,
                "bold": bold / len(chars) if chars else 0.0,
                "x0": ln.get("x0"), "x1": ln.get("x1")}

    infos = [_info(l) for l in lines]
    if not sizes:
        return infos, []
    body_size = max(sizes.items(), key=lambda kv: kv[1])[0]

    def _line_size(k: int) -> float:
        s = infos[k]["size"]
        return s if s is not None else body_size

    half = (page.height or 0) * 0.5
    # a page number can sit BELOW the footnotes at ANY size (seen live:
    # body-size folios under 9pt notes) — skip that furniture first so it
    # can't mask the footnote block from the bottom-up walk
    j = len(infos)
    while j > 0 and re.fullmatch(r"\d{1,4}", (infos[j - 1]["t"] or "").strip()) \
            and (lines[j - 1].get("top") or 0) >= half:
        j -= 1
    i = j
    while i > 0 and _line_size(i - 1) <= body_size - 0.9 \
            and (lines[i - 1].get("top") or 0) >= half:
        i -= 1
    body, fns_rich, trailing = infos[:i], infos[i:j], infos[j:]
    fns = [d["t"] for d in fns_rich]
    # the block must LOOK like footnotes: numbered or symbol-marked first
    # line, or an unnumbered continuation of footnotes that started on the
    # previous page
    first = fns[0].strip() if fns else ""
    if fns and not (_NOTE_NUM.match(first) or first[:1] in "*†‡" or prev_had_fns):
        body, fns = body + fns_rich, []
    if fns:
        return body, fns          # confident lift → the folio lines are page
                                  # numbers; drop them like in-block ones
    return body + trailing, []    # nothing lifted → leave the page untouched


def _head_key(t: str) -> str:
    """Normalize a candidate running-head line: page numbers vary per page,
    the rest of the head repeats verbatim."""
    t = re.sub(r"\d+", "", t or "").strip().lower()
    return re.sub(r"\s+", " ", t)


def extract_pdf_footnote_aware(data: bytes, marks: bool = False) -> str | None:
    """Sentinel-wrapped extraction: body lines flow page-to-page; each page's
    footnote block sits between _FN_START/_FN_END lines, and running heads
    (journal/chapter titles + folios repeating at the top of pages) are
    stripped — they are page furniture, and inline they splice into prose or
    masquerade as section headings. Returns None when the layout is unusable
    or there is nothing to fix (callers fall back to plain extraction —
    behaviour then identical to before).

    marks=True (reader path only — ingestion must never see marks): heading
    lines (clearly-larger or fully-bold type) get an _HD_MARK prefix, and
    lines whose type stops well short of the column's right edge get a
    trailing _BR_MARK — the reflow uses these to keep chapter titles, TOC
    entries and verse from merging into run-on prose."""
    try:
        import pdfplumber
        pages: list[tuple[list[dict], list[str]]] = []
        with pdfplumber.open(BytesIO(data)) as pdf:
            prev_had = False
            for pg in pdf.pages:
                res = _page_body_and_footnotes(pg, prev_had)
                if res is None:
                    return None
                body, fns = res
                prev_had = bool(fns)
                pages.append((body, fns))
        # running heads repeat across pages (alternating verso/recto heads
        # each repeat on half the pages); one-off top lines are real content
        from collections import Counter
        keys: Counter = Counter()
        digit_first = 0
        for body, _ in pages:
            for li in body[:2]:
                k = _head_key(li["t"])
                if len(k) >= 4:
                    keys[k] += 1
            if any(re.fullmatch(r"\d{1,4}", (li["t"] or "").strip()) for li in body[:2]):
                digit_first += 1
        min_rep = max(4, len(pages) // 3)
        heads = {k for k, c in keys.items() if c >= min_rep}
        strip_digits = digit_first >= min_rep

        # doc-wide type stats: the body size is the length-weighted modal line
        # size (per-PAGE modes lie on TOC/title pages, where no prose exists);
        # the column's right edge is where body-size lines typically end
        size_w: Counter = Counter()
        bold_w = total_w = 0
        for body, _ in pages:
            for li in body:
                if li["size"]:
                    size_w[round(li["size"] * 2) / 2] += len(li["t"])
                total_w += len(li["t"])
                if li["bold"] >= 0.9:
                    bold_w += len(li["t"])
        doc_body = max(size_w.items(), key=lambda kv: kv[1])[0] if size_w else None
        mostly_bold = total_w and bold_w / total_w > 0.4
        x1s = sorted(li["x1"] for body, _ in pages for li in body
                     if li["x1"] and li["size"] and doc_body
                     and abs(li["size"] - doc_body) < 0.9)
        x0s = sorted(li["x0"] for body, _ in pages for li in body if li["x0"] is not None)
        right = x1s[int(0.9 * (len(x1s) - 1))] if x1s else None
        left = x0s[int(0.1 * (len(x0s) - 1))] if x0s else None
        short_cut = None
        if right is not None and left is not None and right - left > 150:
            short_cut = right - max(0.22 * (right - left), 60)

        def _mark(li: dict) -> str:
            t = li["t"]
            st = t.strip()
            if not marks or not st:
                return t
            s = li["size"]
            letters = sum(c.isalpha() for c in st)
            if (doc_body and s and 3 <= len(st) <= 90 and letters >= 3
                    and st[-1:] not in ".,;"
                    and (s >= doc_body + 1.4
                         or (not mostly_bold and li["bold"] >= 0.9
                             and s >= doc_body - 0.2))):
                return _HD_MARK + t
            if short_cut is not None and li["x1"] and li["x1"] < short_cut:
                return t + _BR_MARK
            return t

        out: list[str] = []
        any_fns = False
        stripped_heads = False
        any_marks = False
        for body, fns in pages:
            i = 0
            while i < min(2, len(body)):
                t = body[i]["t"].strip()
                if (strip_digits and re.fullmatch(r"\d{1,4}", t)) or _head_key(t) in heads:
                    i += 1
                    stripped_heads = True
                    continue
                break
            for li in body[i:]:
                m = _mark(li)
                if m is not li["t"]:
                    any_marks = True
                out.append(m)
            if fns:
                any_fns = True
                out.extend([_FN_START, *fns, _FN_END])
        if not any_fns and not stripped_heads and not any_marks:
            return None
        text = "\n".join(out)
        if not text.strip() or _text_garbage(text):
            return None
        return text
    except Exception as e:
        logger.debug("[populi embed] footnote-aware pdf extract failed: %s", e)
        return None


def _split_notes(lines: list[str]) -> list[str]:
    """Merge a footnote block's hard-wrapped lines into one string per note
    (a new note starts at a leading note number); stray page-number lines
    are dropped."""
    notes: list[str] = []
    for ln in lines:
        ln = ln.strip()
        if not ln or re.fullmatch(r"\d{1,4}", ln):
            continue
        if _NOTE_NUM.match(ln) or ln[:1] in "*†‡" or not notes:
            notes.append(ln)
        else:
            notes[-1] += " " + ln
    return notes


def resolve_footnotes_plain(text: str) -> str:
    """Turn sentinel-wrapped text into plain chunkable text: hard-wrapped body
    lines merge into paragraphs that flow across page boundaries; each
    footnote becomes its own blank-line-separated paragraph placed after the
    paragraph it interrupted — so no chunk ever contains a sentence spliced
    mid-thought by a citation."""
    parts: list[str] = []
    cur: list[str] = []
    pending: list[str] = []

    def _drain():
        parts.extend(pending)
        pending.clear()

    def _flush():
        if cur:
            parts.append(" ".join(cur))
            cur.clear()
        _drain()

    in_fn, fn_lines = False, []
    for raw in text.split("\n"):
        line = raw.strip()
        if line == _FN_START:
            in_fn, fn_lines = True, []
            continue
        if line == _FN_END:
            in_fn = False
            pending.extend(_split_notes(fn_lines))
            if not cur:
                _drain()
            continue
        if in_fn:
            fn_lines.append(line)
            continue
        if not line:
            _flush()
            continue
        cur.append(line)
        if len(line) < 60 and line[-1:] in ".!?:”\"'":
            _flush()
    _flush()
    return "\n\n".join(p for p in parts if p.strip())


def _extract_docx(data: bytes) -> str:
    import docx
    d = docx.Document(BytesIO(data))
    return "\n".join(p.text for p in d.paragraphs)


def _extract_doc(data: bytes) -> str:
    """Old binary .doc — use antiword/catdoc if present (added to the image),
    else return "" (fail-closed, marked unsupported)."""
    for tool in (["antiword", "-"], ["catdoc", "-"]):
        try:
            p = subprocess.run(tool, input=data, capture_output=True, timeout=30)
            if p.returncode == 0 and p.stdout.strip():
                return p.stdout.decode("utf-8", "ignore")
        except FileNotFoundError:
            continue
        except Exception as e:
            logger.warning("[populi embed] %s failed: %s", tool[0], e)
    return ""


def chunk_text(text: str) -> list[str]:
    """Paragraph-aware fixed-size chunks with overlap."""
    text = re.sub(r"[ \t]+", " ", (text or "")).strip()
    if not text:
        return []
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks, cur = [], ""
    for p in paras:
        if len(cur) + len(p) + 1 <= CHUNK_CHARS:
            cur = (cur + "\n" + p) if cur else p
        else:
            if cur:
                chunks.append(cur)
            # hard-split paragraphs longer than the window
            while len(p) > CHUNK_CHARS:
                chunks.append(p[:CHUNK_CHARS])
                p = p[CHUNK_CHARS - CHUNK_OVERLAP:]
            cur = p
    if cur:
        chunks.append(cur)
    return chunks


# ── storage ─────────────────────────────────────────────────────────────────
def ensure_chunk_index(email: str) -> None:
    graph = get_student_graph(email)
    try:
        graph.query(
            "CREATE VECTOR INDEX FOR (n:LMSChunk) ON (n.embedding) "
            f"OPTIONS {{dimension:{EMBED_DIM}, similarityFunction:'cosine'}}"
        )
    except Exception:
        pass  # already exists


async def _download_bytes(mongo_id: str) -> Optional[bytes]:
    bucket = AsyncIOMotorGridFSBucket(get_db(), bucket_name="populi_materials")
    try:
        stream = await bucket.open_download_stream(ObjectId(mongo_id))
        return await stream.read()
    except Exception as e:
        logger.warning("[populi embed] gridfs read %s failed: %s", mongo_id, e)
        return None


async def embed_materials(email: str, offering_id: Optional[str] = None,
                          *, retry: bool = False) -> dict:
    """Embed downloaded resources that aren't embedded yet (4096-d).

    Fail-closed: if the embedder isn't resident, resources are left/marked
    ``embed_status='pending'`` and the summary says ``embedder_down`` — no
    fabricated vectors, nothing lost (re-runnable once the model is swapped in).
    """
    from app.grounding.corpus_dedup import (
        corpus_material_chunks, entitle, publish_material)
    from app.grounding.institution import resolve_institution_id
    from app.sync.resource_concept_extraction import _chunks_hash

    graph = get_student_graph(email)
    inst = await resolve_institution_id(email)
    ready = await embedder_ready()

    ensure_chunk_index(email)
    where_off = "AND c.lms_id = $off" if offering_id else ""
    done_filter = "" if retry else "AND coalesce(r.embed_status,'') <> 'done'"
    # Every match starts at the Student root — chunks provably branch down
    # from the student (schema hard rule: Student isolation).
    rows = graph.query(
        f"""
        MATCH (s:Student {{email:$email}})-[:ENROLLED_IN]->(c:LMSCourse)
              -[:HAS_RESOURCE]->(r:LMSResource)
        WHERE r.mongo_id IS NOT NULL {where_off} {done_filter}
        RETURN r.lms_id AS fid, r.mongo_id AS mid, r.name AS name,
               r.content_type AS ctype, c.lms_id AS course_id
        """,
        {"email": email, "off": offering_id} if offering_id else {"email": email},
    )
    now = datetime.now(timezone.utc).isoformat()
    embedded = copied = skipped = failed = 0
    for fid, mid, name, ctype, course_id in rows.result_set:
        data = await _download_bytes(mid)
        if not data:
            failed += 1
            continue
        text = extract_text(data, name or "", ctype or "", ocr=True)
        chunks = chunk_text(text)
        anchor = ("MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)"
                  "-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid}) ")
        if not chunks:
            graph.query(
                anchor + "SET r.embed_status='unsupported', r.embed_reason=$why, r.updated_at=$now",
                {"email": email, "fid": fid, "why": "no extractable text", "now": now})
            skipped += 1
            continue
        # Institution-corpus bleed-stop: identical content already embedded
        # anywhere in this institution → COPY the cached vectors. Zero GPU,
        # works even while the embedder is swapped out.
        content_hash = _chunks_hash(chunks)
        cached = corpus_material_chunks(inst, content_hash)
        if cached and [c["text"] for c in cached] == chunks:
            vecs = [c["vec"] for c in cached]
            embed_source = "corpus_copy"
        elif not ready:
            # fail-closed, honestly pending — re-runnable after a GPU swap.
            graph.query(anchor + "SET r.embed_status='pending'",
                        {"email": email, "fid": fid})
            failed += 1
            continue
        else:
            try:
                vecs = await embed_texts(chunks, is_query=False)
                embed_source = "embedder"
            except EmbedderDown as e:
                logger.warning("[populi embed] %s", e)
                graph.query(anchor + "SET r.embed_status='pending'", {"email": email, "fid": fid})
                failed += 1
                continue
        # replace any prior chunks for this resource, then write fresh.
        graph.query(
            anchor + "MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk) DETACH DELETE ch",
            {"email": email, "fid": fid})
        payload = [{"cid": f"{fid}:{i}", "idx": i, "text": chunks[i], "vec": vecs[i]}
                   for i in range(len(chunks))]
        graph.query(
            anchor +
            """
            UNWIND $chunks AS ch
            MERGE (r)-[:HAS_CHUNK]->(k:LMSChunk {lms_id: ch.cid})
            SET k.idx = ch.idx, k.text = ch.text, k.resource_id = $fid,
                k.student_email = $email,
                k.embedding = vecf32(ch.vec), k.dim = $dim, k.model = $model
            """,
            {"email": email, "fid": fid, "chunks": payload, "dim": EMBED_DIM, "model": EMBED_MODEL},
        )
        graph.query(
            anchor +
            "SET r.embed_status='done', r.chunk_count=$n, r.embed_dim=$dim, "
            "r.embed_model=$model, r.embedded_at=$now, r.embed_reason=null, "
            "r.embed_source=$src, r.content_hash=$hash",
            {"email": email, "fid": fid, "n": len(chunks), "dim": EMBED_DIM,
             "model": EMBED_MODEL, "now": now, "src": embed_source,
             "hash": content_hash},
        )
        # Populate the shared corpus + this student's allow-list so the NEXT
        # student with the same content copies instead of re-embedding.
        try:
            if embed_source == "embedder":
                publish_material(
                    inst, content_hash, title=name or "", kind=ctype or "file",
                    chunks=[{"idx": i, "text": chunks[i], "vec": vecs[i]}
                            for i in range(len(chunks))],
                    dim=EMBED_DIM, model=EMBED_MODEL)
            entitle(email, content_hash, course_lms_id=str(course_id or ""),
                    resource_id=str(fid))
        except Exception as e:   # dedup is an optimisation — never fail embed
            logger.warning("[populi embed] corpus publish/entitle failed: %s", e)
        if embed_source == "corpus_copy":
            copied += 1
        else:
            embedded += 1
        logger.info("[populi embed] %s → %d chunks @ %dd (%s)",
                    name, len(chunks), EMBED_DIM, embed_source)
    if not ready and (embedded + copied + skipped) == 0 and failed > 0:
        return {"status": "embedder_down", "embedded": 0, "copied": 0,
                "detail": f"local embedder not resident ({EMBED_MODELS_URL}) "
                          "and no corpus copies available; run `model.sh embed` "
                          "then re-run."}
    return {"status": "ok", "embedded": embedded, "copied": copied,
            "skipped": skipped, "failed": failed}
