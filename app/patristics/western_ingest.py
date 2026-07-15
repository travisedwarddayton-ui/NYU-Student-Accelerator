"""western_data — the Latin/scholastic West corpus (Aquinas' Summa Theologica).

The companion to ``patristic_data`` (the Eastern Fathers). It lives in its OWN
FalkorDB graph, ``western_data``, deliberately SEPARATE from ``patristic_data`` so
the Summa never pollutes the Coach's Eastern-Orthodox grounding pool — the
East↔West comparative lens reaches into both graphs *explicitly*.

Same node shape as the Eastern corpus (so the concept-extraction graph can run on
it unchanged, pointed at this graph):

  (:Father {slug, name, tradition, era, region, ...})   # Aquinas — 'Father' label
        -[:WROTE]->                                      # kept for schema parity
  (:Work {slug, title, language, translator, source, source_url})
        -[:HAS_CHUNK]->
  (:PatristicChunk {id, work_slug, father_slug, ordinal, ref, text, tradition})

Chunking is BY ARTICLE. The Summa's atomic unit is the Article — a single
question ("Whether X?") with its Objections, *Sed contra*, *Respondeo* ("I answer
that,") and Replies. Each Article is one coherent concept treatment, so one
Article ≈ one chunk, and the Article's question line is its human-readable
citation ``ref`` (e.g. "ST: Whether delight is required for happiness?").
"""
from __future__ import annotations

import logging
import re

from app.neo4j_driver import falkor_client

logger = logging.getLogger(__name__)

GRAPH_NAME = "western_data"
TRADITION = "roman_catholic"      # Latin/scholastic West (parity w/ 'eastern_orthodox')


def graph():
    return falkor_client.select_graph(GRAPH_NAME)


def _embed_dim() -> int:
    try:
        from app.populi.embed_materials import EMBED_DIM
        return int(EMBED_DIM)
    except Exception:
        return 4096


# ── Article-aware parsing ────────────────────────────────────────────────────

_PAGE_NUM = re.compile(r"^\d{1,5}$")
# Running header/footer repeated on every page an article spans, e.g.
#   "Article. 8 - Whether man's happiness consists in the vision of the divine…"
#   "Question. 4 - OF THOSE THINGS THAT ARE REQUIRED FOR HAPPINESS (EIGHT AR…"
_RUN_HEADER = re.compile(r"^(Article|Question)\.\s*\d+\s*-\s")
# A genuine article question in the BODY: "Whether ...?"
_QUESTION = re.compile(r"(?<!\))\bWhether\b[^?\n]{3,240}\?")


def _clean(text: str) -> str:
    """Drop standalone page numbers and repeated running headers so they don't
    fragment articles or masquerade as article starts."""
    keep = []
    for ln in text.split("\n"):
        s = ln.strip()
        if not s:
            keep.append(ln)
            continue
        if _PAGE_NUM.match(s):
            continue
        if _RUN_HEADER.match(s):          # page running-header — not body
            continue
        keep.append(ln)
    return "\n".join(keep)


def parse_summa_articles(pdf_path: str, max_chars: int = 6000) -> list[dict]:
    """Parse the Summa PDF into per-Article chunks.

    Returns ``[{ordinal, ref, text}]``. An Article start is a body "Whether …?"
    that (a) is not an inquiry-list item "(n) Whether…?", (b) is not a running
    header "Article. n - Whether…", and (c) is followed shortly by "Objection 1:"
    or "I answer that" — the reliable signature of an article body. Articles
    longer than ``max_chars`` are split into sized sub-chunks that keep the same
    ref (+ a "(cont. k)" suffix)."""
    import fitz  # PyMuPDF
    doc = fitz.open(pdf_path)
    text = _clean("\n".join(doc[i].get_text() for i in range(doc.page_count)))

    starts: list[tuple[int, str]] = []
    for m in _QUESTION.finditer(text):
        pre = text[max(0, m.start() - 30):m.start()]
        if re.search(r"\(\d+\)\s*$", pre):                 # "(n) Whether…?" inquiry list
            continue
        if re.search(r"(Article|Question)\.\s*\d+\s*-\s*$", pre):  # header remnant
            continue
        tail = text[m.end():m.end() + 600]
        if "Objection 1:" not in tail and "I answer that" not in tail:
            continue
        q = re.sub(r"\s+", " ", m.group(0)).strip()
        starts.append((m.start(), q))

    chunks: list[dict] = []
    ordn = 0
    for i, (pos, q) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else len(text)
        body = text[pos:end].strip()
        if len(body) < 120:                                # stray/empty — skip
            continue
        ref_base = f"ST: {q}"[:180]
        if len(body) <= max_chars:
            chunks.append({"ordinal": ordn, "ref": ref_base, "text": body}); ordn += 1
        else:
            for k in range(0, len(body), max_chars):
                suffix = f" (cont. {k // max_chars + 1})" if k else ""
                chunks.append({"ordinal": ordn, "ref": (ref_base + suffix)[:190],
                               "text": body[k:k + max_chars]}); ordn += 1
    return chunks


# ── Graph writes (self-contained; isolated from patristic_data) ──────────────

def init_schema() -> dict:
    g = graph()
    for stmt in (
        "CREATE INDEX FOR (f:Father) ON (f.slug)",
        "CREATE INDEX FOR (w:Work) ON (w.slug)",
        "CREATE INDEX FOR (k:PatristicChunk) ON (k.id)",
        "CREATE INDEX FOR (k:PatristicChunk) ON (k.work_slug)",
    ):
        try:
            g.query(stmt)
        except Exception:
            pass
    dim = _embed_dim()
    try:
        g.query("CREATE VECTOR INDEX FOR (k:PatristicChunk) ON (k.embedding) "
                f"OPTIONS {{dimension:{dim}, similarityFunction:'cosine'}}")
    except Exception:
        pass
    return {"graph": GRAPH_NAME, "embed_dim": dim}


def ingest_summa(pdf_path: str) -> dict:
    """Parse the Summa and upsert Aquinas → Summa → per-Article chunks into
    western_data. Idempotent (MERGE by slug/id). Text only — embedding + concept
    extraction are separate stages. Returns a stats summary."""
    init_schema()
    g = graph()
    father = {"slug": "thomas-aquinas", "name": "Thomas Aquinas",
              "epithet": "Doctor Angelicus", "tradition": TRADITION,
              "era": "high-scholastic-13c", "region": "Latin West"}
    work = {"slug": "summa-theologica", "father_slug": "thomas-aquinas",
            "title": "Summa Theologica", "language": "Latin (Eng. trans.)",
            "translator": "Fathers of the English Dominican Province",
            "source": "Christian Classics Ethereal Library (CCEL)",
            "source_url": "https://www.ccel.org/ccel/a/aquinas/summa/cache/summa.pdf",
            "genre": "scholastic-systematic"}
    g.query("""MERGE (f:Father {slug:$slug})
               SET f.name=$name, f.epithet=$epithet, f.tradition=$tradition,
                   f.era=$era, f.region=$region""", father)
    g.query("""MERGE (w:Work {slug:$slug})
               SET w.title=$title, w.father_slug=$father_slug, w.language=$language,
                   w.translator=$translator, w.source=$source, w.source_url=$source_url,
                   w.genre=$genre
               WITH w MATCH (f:Father {slug:$father_slug}) MERGE (f)-[:WROTE]->(w)""", work)

    chunks = parse_summa_articles(pdf_path)
    ws, fs = work["slug"], father["slug"]
    B = 500
    for i in range(0, len(chunks), B):
        payload = [{"id": f"{ws}:{c['ordinal']}", "ordinal": c["ordinal"],
                    "ref": c["ref"], "text": c["text"]} for c in chunks[i:i + B]]
        g.query("""MATCH (w:Work {slug:$ws})
                   UNWIND $chunks AS ch
                   MERGE (w)-[:HAS_CHUNK]->(k:PatristicChunk {id: ch.id})
                   SET k.work_slug=$ws, k.father_slug=$fs, k.ordinal=ch.ordinal,
                       k.ref=ch.ref, k.text=ch.text, k.tradition=$trad""",
                {"ws": ws, "fs": fs, "chunks": payload, "trad": TRADITION})
    return {"graph": GRAPH_NAME, "father": father["name"], "work": work["title"],
            "articles_chunked": len(chunks)}


if __name__ == "__main__":
    import sys, json
    path = sys.argv[2] if len(sys.argv) > 2 else "/tmp/summa.pdf"
    if len(sys.argv) > 1 and sys.argv[1] == "parse":       # validate parser only
        cs = parse_summa_articles(path)
        lens = [len(c["text"]) for c in cs]
        print(json.dumps({"chunks": len(cs),
                          "avg_chars": sum(lens) // max(1, len(lens)),
                          "max_chars": max(lens) if lens else 0,
                          "samples": [c["ref"] for c in cs[:6]] + ["…"] + [c["ref"] for c in cs[len(cs)//2: len(cs)//2+4]]},
                         indent=1))
    else:
        print(json.dumps(ingest_summa(path), indent=1))
