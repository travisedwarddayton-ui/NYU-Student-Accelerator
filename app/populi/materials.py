"""Populi course-materials orchestration: run the files LangGraph and read back
what it stored (for the course-details page + in-app file serving).

In-app only: materials are served from GridFS through the app (see open_material)
— never linked out to Populi. Keeps the semantic layer self-contained.
"""
from __future__ import annotations

import logging

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.mongo_driver import get_db
from app.neo4j_driver import get_student_graph
from app.populi.get_course_files_graph import run_populi_course_files
from app.populi.ingest import _portal_url, _resolve_credentials

logger = logging.getLogger(__name__)


async def ingest_course_files(email: str, offering_id: str,
                              username: str | None = None, password: str | None = None) -> dict:
    user, pwd = _resolve_credentials(email, username, password)
    if not user or not pwd:
        return {"status": "no_credentials", "stored": [], "files": [],
                "error": "No Populi credentials available for background sync."}
    result = await run_populi_course_files(
        student_email=email, offering_id=offering_id,
        portal_url=_portal_url(email), username=user, password=pwd,
    )
    logger.info("[populi materials] %s offering %s → %d stored",
                email, offering_id, len(result.get("stored") or []))
    return result


def read_course(email: str, offering_id: str) -> dict | None:
    graph = get_student_graph(email)
    try:
        rows = graph.query(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $off})
            RETURN c.lms_id AS lms_id, c.code AS code, c.title AS title,
                   c.instructor AS instructor, c.term_start AS term_start,
                   c.term_end AS term_end, c.status AS status,
                   c.progress AS progress, c.url AS url
            """,
            {"email": email, "off": offering_id},
        )
    except Exception as e:
        logger.debug("read_course failed: %s", e)
        return None
    if not rows.result_set:
        return None
    return dict(zip([h[1] for h in rows.header], rows.result_set[0]))


def read_course_files(email: str, offering_id: str) -> list[dict]:
    graph = get_student_graph(email)
    try:
        rows = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $off})-[:HAS_RESOURCE]->(r:LMSResource)
            RETURN r.lms_id AS file_id, r.name AS name, r.kind AS kind, r.size AS size,
                   r.content_type AS content_type, r.bytes AS bytes,
                   r.mongo_id AS mongo_id, r.lesson_id AS lesson_id
            ORDER BY r.name
            """,
            {"off": offering_id},
        )
    except Exception as e:
        logger.debug("read_course_files failed: %s", e)
        return []
    return [dict(zip([h[1] for h in rows.header], r)) for r in rows.result_set]


async def open_material(email: str, file_id: str) -> tuple[bytes, str, str] | None:
    """Return (bytes, filename, content_type) for a stored material, or None.
    Anchored at the Student root (belt) + per-student graph (suspenders) so
    one student can never read another's material."""
    graph = get_student_graph(email)
    rows = graph.query(
        """
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(:LMSCourse)
              -[:HAS_RESOURCE]->(r:LMSResource {lms_id: $fid})
        RETURN r.mongo_id, r.name, r.content_type
        """,
        {"email": email, "fid": file_id},
    )
    if not rows.result_set or not rows.result_set[0][0]:
        return None
    mongo_id, name, ctype = rows.result_set[0]
    bucket = AsyncIOMotorGridFSBucket(get_db(), bucket_name="populi_materials")
    stream = await bucket.open_download_stream(ObjectId(mongo_id))
    data = await stream.read()
    return data, name or f"file-{file_id}", ctype or "application/octet-stream"


# ── document display rendering (viewer right-pane) ──────────────────────────
import re as _re
from html import escape as _esc
from io import BytesIO as _BytesIO


_HEADING_NUM = _re.compile(
    r"^(?:\d+(?:\.\d+)*[.)]?|[IVXLC]+\.|(?:Chapter|Section|Part|Appendix)\s+\S+)(?:\s+\S|$)",
    _re.I)


def _looks_heading(line: str) -> bool:
    """Conservative section-heading test for reflowed text: short, no
    sentence-final punctuation, and numbered / Chapter-style / ALL-CAPS.
    False negatives just stay paragraphs; false positives fragment prose —
    so every branch here errs toward 'not a heading'."""
    s = line.strip()
    if not (3 <= len(s) <= 70) or s[-1] in ".!?,;”\"')]":
        return False
    if _re.fullmatch(r"\d{1,4}", s):
        return False   # a bare folio/page number is never a heading
    if _HEADING_NUM.match(s):
        # numbered headings are short titles; a long numbered line is a
        # list item or a wrapped citation, not a section break
        return len(s.split()) <= 9
    letters = [c for c in s if c.isalpha()]
    return len(letters) >= 4 and all(c.isupper() for c in letters)


def _doc_to_html_paragraphs(text: str) -> str:
    """Wrap plain text (e.g. antiword .doc output) into paragraphs, keeping
    intra-paragraph line breaks; a standalone heading-looking line becomes an
    <h3> so the sheet keeps its visual sections. Escaped — safe to inject."""
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return ""
    blocks = _re.split(r"\n\s*\n", text)
    out = []
    for b in blocks:
        b = b.strip("\n")
        if not b.strip():
            continue
        if "\n" not in b and _looks_heading(b):
            out.append("<h3>" + _esc(b.strip()) + "</h3>")
        else:
            out.append("<p>" + _esc(b).replace("\n", "<br>") + "</p>")
    return "\n".join(out)


def _sanitize_html(html: str) -> str:
    """Defensive strip of scripts/handlers from converter output (mammoth emits
    only semantic HTML, but never trust markup we inject verbatim)."""
    html = _re.sub(r"(?is)<script.*?</script>", "", html or "")
    html = _re.sub(r"(?is)<style.*?</style>", "", html)
    html = _re.sub(r'(?i)\son\w+\s*=\s*"[^"]*"', "", html)
    html = _re.sub(r"(?i)\son\w+\s*=\s*'[^']*'", "", html)
    return html


# footnote-aware PDF machinery is shared with ingestion — one implementation
# (app/populi/embed_materials.py) feeds both the reader and the chunk store
from app.populi.embed_materials import (  # noqa: E402
    _BR_MARK, _FN_END, _FN_START, _HD_MARK, COHERENT_MIN, _split_notes,
    extract_pdf_footnote_aware, text_coherence)


_SENT_SPLIT = _re.compile(r"(?<=[.!?…])[”\"')\]]*\s+(?=[“\"'(\[]?[A-Z0-9])")
# Lead sentence of a paragraph (12-180 chars, ends at sentence punctuation) —
# emphasised as the section's "starting point" in the reflow reader.
_LEAD_SENT = _re.compile(r"^.{12,180}?[.!?…](?=\s|$)")


def _looks_readable(t: str) -> bool:
    """True when text reads as prose rather than OCR letter-soup (a rotated
    or mangled scan recognizes as vowelless junk with heavy symbols). Gates
    the reader's reflow-from-chunks fallback: soup → show the real scanned
    pages in the pdf.js viewer instead."""
    words = _re.findall(r"[A-Za-z'’\-]+", t or "")
    if not words:
        return False
    ok = sum(1 for w in words if len(w) >= 2 and _re.search(r"[aeiouAEIOU]", w))
    junk = len(_re.findall(r"[{}\[\]|\\^~@#$%_=<>]", t))
    return (ok / len(words) - 10 * junk / max(len(t), 1)) >= 0.75


def _split_long(t: str, target: int = 1200, hard: int = 1800) -> list[str]:
    """Break a wall-of-text paragraph at sentence boundaries into ~target-char
    pieces (continuous prose otherwise renders as unreadable multi-page
    blocks). Pieces that still exceed `hard` (no sentence ends at all) are
    word-split as a last resort. Short paragraphs pass through untouched."""
    if len(t) <= hard:
        return [t]
    pieces, cur = [], ""
    for s in _SENT_SPLIT.split(t):
        if cur and len(cur) + len(s) + 1 > target:
            pieces.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}" if cur else s
    if cur:
        pieces.append(cur)
    out = []
    for p in pieces:
        while len(p) > hard:
            cut = p.rfind(" ", target // 2, hard)
            if cut < 0:
                cut = hard
            out.append(p[:cut])
            p = p[cut:].lstrip()
        out.append(p)
    return out


def _pdf_text_to_html(text: str) -> str:
    """Reflow raw PDF text into readable paragraphs for the mobile reader:
    hard-wrapped lines are merged; blank lines and short sentence-final lines
    end a paragraph. A heading-looking line at a paragraph boundary becomes an
    <h3> — without this, section titles collapse into the body text and the
    document reads as one undifferentiated wall. Layout marks from
    extract_pdf_footnote_aware(marks=True) override the text heuristics:
    _HD_MARK lines become headings outright, and runs of _BR_MARK lines
    (TOC entries, verse, title pages) keep their line breaks as one display
    block instead of merging into run-on prose. Sentinel-wrapped footnote
    blocks are held until the paragraph they interrupted completes, then
    emitted as <aside> notes after it. Escaped — safe to inject."""
    text = (text or "").replace("\r\n", "\n")
    # gutenberg-style sources blank-separate EVERY hard-wrapped line — those
    # blanks are line breaks, not paragraph breaks; collapse them so the
    # normal merge rules can rebuild real paragraphs
    all_lines = text.split("\n")
    if len(all_lines) > 20 and sum(1 for l in all_lines if not l.strip()) >= 0.35 * len(all_lines):
        text = _re.sub(r"\n\s*\n", "\n", text)
    parts, cur, pending, disp = [], [], [], []

    def _drain():
        parts.extend(("fn", n) for n in pending)
        pending.clear()

    def _flush():
        if cur:
            parts.extend(("p", piece) for piece in _split_long(" ".join(cur)))
            cur.clear()
        _drain()

    def _flush_disp():
        if disp:
            parts.append(("pbr", "\n".join(disp)))
            disp.clear()

    in_fn, fn_lines = False, []
    for raw in text.split("\n"):
        line = raw.strip()
        if line == _FN_START:
            in_fn, fn_lines = True, []
            continue
        if line == _FN_END:
            in_fn = False
            pending.extend(_split_notes(fn_lines))
            if not cur:      # no paragraph mid-flight — notes go right here
                _drain()
            continue
        if in_fn:
            fn_lines.append(line)
            continue
        hd = line.startswith(_HD_MARK)
        if hd:
            line = line[len(_HD_MARK):].strip()
        br = line.endswith(_BR_MARK)
        if br:
            line = line[:-len(_BR_MARK)].rstrip()
        if not line:
            _flush()
            _flush_disp()
            continue
        if hd:
            _flush()
            _flush_disp()
            parts.append(("h3", line))
            continue
        # numbered/Chapter-style headings end the open paragraph even
        # mid-flow (sources separate them with dashes, not blank lines);
        # bare ALL-CAPS lines still need a paragraph boundary — mid-flow
        # they are usually just an emphasized wrapped fragment
        if _looks_heading(line) and (not cur or _HEADING_NUM.match(line)):
            _flush()
            _flush_disp()
            parts.append(("h3", line))
            continue
        # a marked line-end with no paragraph mid-flight is display text
        # (TOC entry, verse line, title-page line) — keep its line break;
        # mid-paragraph it simply ends the paragraph like short punctuated
        # lines always have
        if br and not cur:
            disp.append(line)
            continue
        _flush_disp()
        cur.append(line)
        if br or (len(line) < 60 and line[-1:] in ".!?:”\"'"):
            _flush()
    _flush()
    _flush_disp()
    # "bold starting points": emphasise the opening sentence of each section's
    # first paragraph so the reader can scan the flow of the argument at a glance.
    marked, prev_head = [], True   # the document's very first paragraph is a start
    for tag, t in parts:
        if not t.strip():
            continue
        if tag == "h3":
            marked.append((tag, t)); prev_head = True
        elif tag == "p":
            marked.append(("plead" if prev_head else "p", t)); prev_head = False
        else:
            marked.append((tag, t)); prev_head = False

    def _wrap(tag: str, t: str) -> str:
        if tag == "fn":
            return '<aside class="fn">' + _esc(t) + "</aside>"
        if tag == "pbr":
            return "<p>" + "<br>".join(_esc(s) for s in t.split("\n")) + "</p>"
        if tag == "plead":
            s = t.strip()
            m = _LEAD_SENT.match(s)
            if m and 0 < m.end() < len(s):
                return "<p><strong>" + _esc(s[:m.end()]) + "</strong>" + _esc(s[m.end():]) + "</p>"
            return "<p>" + _esc(s) + "</p>"
        return f"<{tag}>{_esc(t)}</{tag}>"

    return "\n".join(_wrap(tag, t) for tag, t in marked)


async def render_document(email: str, file_id: str, reader: bool = False) -> dict | None:
    """Render a material for readable in-app display, from the ORIGINAL bytes
    (not the normalized chunks). Returns:
      {mode:'pdf'}                      → right pane iframes /api/populi/file/{id}
      {mode:'html', html, name}         → docx (mammoth) / doc (antiword)
      {mode:'text', text, name}         → plain text / fallback
    or None if the material isn't found.
    reader=True additionally reflows text-bearing PDFs into {mode:'html'}
    for the mobile reader; scanned/image-only PDFs still return {mode:'pdf'}.
    YouTube readings return {mode:'video', video_id, segments, ...} — our own
    player chrome with transcript-synced bullets, never a link-out."""
    vrow = get_student_graph(email).query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)
              -[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid})
        RETURN r.video_id, r.name, r.transcript_status
        """, {"email": email, "fid": file_id}).result_set
    if vrow and vrow[0][0]:
        video_id, vname, tstatus = vrow[0]
        from app.populi.video_ingest import load_segments
        segs = await load_segments(email, file_id) if tstatus == "ok" else None
        return {"mode": "video", "video_id": video_id, "name": vname,
                "transcript_available": bool(segs),
                "segments": (segs or {}).get("segments") or []}

    got = await open_material(email, file_id)
    if not got:
        return None
    data, name, ctype = got
    low = (name or "").lower()
    ctype = (ctype or "").lower()

    if "pdf" in ctype or low.endswith(".pdf") or data[:5] == b"%PDF-":
        if reader:
            g = get_student_graph(email)
            # Fast path: reader HTML cached on the resource (built at ingest or
            # lazily on first open) — instant, no per-request PDF re-parse.
            _anchor = ("MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)"
                       "-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid}) ")
            crow = g.query(
                _anchor + "RETURN r.reader_html, r.reader_pdf_only, "
                          "coalesce(r.chunk_count,0)",
                {"email": email, "fid": file_id}).result_set
            cached_html, pdf_only_at, n_chunks = (
                crow[0] if crow else (None, None, 0))
            if cached_html:
                return {"mode": "html", "html": cached_html, "name": name}
            # Negative memo — the SAME fast path for the other outcome. A scanned
            # or unmappable-font PDF concludes "not reflowable" and falls through
            # to pdf.js, and without this it re-parsed the whole file on EVERY
            # open: measured 17.4 s per request on a 12.6 MB scan, every time,
            # only ever to return {mode:'pdf'} again. The reader pane sat blank
            # for those 17 s because it cannot start pdf.js until this answers.
            # Keyed on chunk_count so a re-ingest (incl. an OCR pass, which is
            # what would make the text reflowable) re-probes instead of staying
            # pinned to the stale verdict.
            if pdf_only_at is not None and pdf_only_at == n_chunks:
                return {"mode": "pdf", "name": name}
            try:
                from app.populi.embed_materials import _extract_pdf
                # No OCR here — this is a request path. Unmappable-font PDFs
                # return "" and we reflow from the stored chunks instead
                # (ingestion OCRs those), else fall back to the pdf.js viewer.
                txt = extract_pdf_footnote_aware(data, marks=True) or _extract_pdf(data)
                if len((txt or "").strip()) < 200 or text_coherence(txt) < COHERENT_MIN:
                    rows = g.query(
                        _anchor + "MATCH (r)-[:HAS_CHUNK]->(c:LMSChunk) RETURN c.text ORDER BY c.idx",
                        {"email": email, "fid": file_id})
                    txt = "\n".join(t for (t,) in rows.result_set if t)
                    if not _looks_readable(txt) or text_coherence(txt) < COHERENT_MIN:
                        txt = ""   # OCR soup — the scanned pages read better
                if len((txt or "").strip()) >= 200:
                    html = _pdf_text_to_html(txt)
                    if html:
                        try:   # lazy-cache so the next open is instant
                            g.query(_anchor + "SET r.reader_html=$h",
                                    {"email": email, "fid": file_id, "h": html})
                        except Exception:
                            pass
                        return {"mode": "html", "html": html, "name": name}
                # Probe ran cleanly and this PDF cannot be reflowed. Record the
                # verdict so the next open skips the parse. Only on the clean
                # path: a transient failure below must NOT pin the document to
                # pdf-only forever.
                try:
                    g.query(_anchor + "SET r.reader_pdf_only=$n",
                            {"email": email, "fid": file_id, "n": n_chunks})
                except Exception:
                    pass
            except Exception as e:
                logger.warning("[materials] pdf reader render failed for %s: %s", name, e)
        return {"mode": "pdf", "name": name}

    # .docx → semantic HTML (headings, lists, bold, tables, inline images)
    if low.endswith(".docx") or "openxmlformats" in ctype:
        try:
            import mammoth
            res = mammoth.convert_to_html(_BytesIO(data))
            html = _sanitize_html(res.value or "")
            if html.strip():
                return {"mode": "html", "html": html, "name": name}
        except Exception as e:
            logger.warning("[materials] mammoth render failed for %s: %s", name, e)

    # old-binary .doc → antiword text → same reflow as PDFs (merged paragraphs,
    # headings, wall-of-text splitting) so every reading shares one texture
    if low.endswith(".doc") or ctype == "application/msword":
        try:
            from app.populi.embed_materials import _extract_doc
            txt = _extract_doc(data)
            html = _pdf_text_to_html(txt) or _doc_to_html_paragraphs(txt)
            if html:
                return {"mode": "html", "html": html, "name": name}
        except Exception as e:
            logger.warning("[materials] .doc render failed for %s: %s", name, e)

    # text-ish (captured web readings land here as text/plain) → formatted
    # sheet, not raw text; .csv stays raw (tabular, reflow would mangle it)
    if low.endswith((".txt", ".md")) or (ctype.startswith("text/") and not low.endswith(".csv")):
        raw = data.decode("utf-8", "ignore")
        html = _pdf_text_to_html(raw)
        if html:
            return {"mode": "html", "html": html, "name": name}
        return {"mode": "text", "text": raw, "name": name}
    if low.endswith(".csv"):
        return {"mode": "text", "text": data.decode("utf-8", "ignore"), "name": name}

    # last resort: reconstruct from chunks (whatever we could extract)
    text = "\n\n".join(t for t in
                       (r[0] for r in get_student_graph(email).query(
                           """
                           MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)
                                 -[:HAS_RESOURCE]->(:LMSResource {lms_id:$fid})-[:HAS_CHUNK]->(k:LMSChunk)
                           RETURN k.text ORDER BY k.idx ASC
                           """, {"email": email, "fid": file_id}).result_set) if t)
    html = _pdf_text_to_html(text)
    if html:
        return {"mode": "html", "html": html, "name": name}
    return {"mode": "text", "text": text, "name": name}
