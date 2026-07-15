"""Library read model — browse & read the shared canon, CONFESSION-SCOPED.

A student sees only works whose corpus their institution's confession entitles
(``active_sources_for`` — the same fail-closed resolver the Coach uses), and only
works that are fully embedded (``w.ready``) so what appears in the Library is
actually searchable/citable, never a half-ingested stub.

This module does read-only graph queries; entitlement resolution and the LLM
explain/translate live in ``app.api.library``. Reading order is ``k.ordinal`` —
the only place chunk ordinal is read back, turning a RAG corpus into a readable
book.
"""
from __future__ import annotations

import logging

from app.grounding import sources as _sources
from app.grounding.institution import active_sources_for, available_sources_for
from app.patristics import schema

logger = logging.getLogger(__name__)


def _ready_works(graph_name: str) -> list:
    """Fully-embedded (reader-visible) works in one corpus graph, with their
    Father (incl. its shelf category). Fails soft: missing graph → []."""
    try:
        r = schema.graph(graph_name).query(
            "MATCH (f:Father)-[:WROTE]->(w:Work) WHERE coalesce(w.ready,false)=true "
            "RETURN f.slug, coalesce(f.name,f.slug), coalesce(f.tradition,''), "
            "       coalesce(f.era,''), w.slug, coalesce(w.title,w.slug), "
            "       coalesce(w.n_chunks,0), coalesce(w.language,''), "
            "       coalesce(f.category,'') "
            "ORDER BY coalesce(f.name,f.slug), coalesce(w.title,w.slug)")
        return r.result_set or []
    except Exception as e:
        logger.warning("[library] ready-works query failed for %s: %s", graph_name, e)
        return []


# The reading room's shelf order — the taxonomy applied to navigation
# (Travis, 2026-07-11). Authority shelves first (Fathers grouped by their
# tradition, Orthodox-first), then the context shelves in registry order.
# Unclassified authors ride the patristic shelf, same as retrieval.
SHELF_ORDER = ["scripture_adjacent", "patristic", "liturgical", "judaica",
               "philosophy_classics", "islamica", "gnostica", "modern_scholarship"]
SHELF_LABELS = {
    "scripture_adjacent": "Scripture & Deuterocanon",
    "patristic": "The Fathers",
    "liturgical": "Liturgy & Hymnography",
    "judaica": "Second Temple & Jewish Records",
    "philosophy_classics": "Classical Philosophy",
    "islamica": "Islamic Sources",
    "gnostica": "Gnostic Texts",
    "modern_scholarship": "Modern Scholarship",
}
SHELF_NOTES = {
    "judaica": "Historical context the Fathers knew — never doctrinal authority.",
    "philosophy_classics": "The world the Fathers answered.",
    "islamica": "Texts the polemical Fathers engaged.",
    "gnostica": "The texts the Fathers refuted.",
    "modern_scholarship": "Studies about the sources — commentary, not the voice of a tradition.",
}


async def library_view(email: str) -> list[dict]:
    """Grouped browse model: tradition → Father → works, across every corpus the
    student is entitled to. Orthodox-first tradition order (the taxonomy)."""
    available = await available_sources_for(email)
    # the library shelves the AUTHORITY corpora (a context shelf's authors
    # live inside the same graphs — separate shelving in the reading room
    # can come later); entitlement = institution ceiling, NOT Coach toggles
    corpora = [s for s in available
               if s.kind == "corpus" and s.graph_name and s.role == "authority"]
    # shelf → (sub-group key) → father. The patristic shelf sub-groups by
    # tradition (Orthodox-first); every other shelf is a single group.
    shelves: dict[str, dict] = {}
    for s in corpora:
        for (fslug, fname, ftrad, fera, wslug, wtitle, nch, lang, fcat) in _ready_works(s.graph_name):
            cat = fcat if fcat in SHELF_LABELS else "patristic"
            sub = (ftrad or s.tradition or "") if cat == "patristic" else ""
            groups = shelves.setdefault(cat, {})
            fathers = groups.setdefault(sub, {})
            f = fathers.setdefault(
                fslug, {"slug": fslug, "name": fname, "era": fera, "works": []})
            f["works"].append({
                "source_key": s.key, "slug": wslug, "title": wtitle,
                "n_chunks": int(nch or 0), "language": lang,
                "foreign": bool(lang) and lang.strip().lower() not in ("english", "en", ""),
            })
    out: list[dict] = []
    for cat in SHELF_ORDER:
        groups = shelves.get(cat)
        if not groups:
            continue
        rendered_groups = []
        for sub in (_sources.order_traditions([k for k in groups if k]) + ([""] if "" in groups else [])):
            fathers = sorted(groups[sub].values(), key=lambda x: x["name"].lower())
            rendered_groups.append({
                "tradition": sub,
                "label": _sources.tradition_label(sub) if sub else "",
                "fathers": fathers,
                "n_works": sum(len(f["works"]) for f in fathers),
            })
        out.append({
            "shelf": cat,
            "label": SHELF_LABELS[cat],
            "note": SHELF_NOTES.get(cat, ""),
            "context": cat not in ("scripture_adjacent", "patristic", "liturgical"),
            "groups": rendered_groups,
            "n_works": sum(g["n_works"] for g in rendered_groups),
        })
    return out


async def entitled_graph_for_key(email: str, source_key: str):
    """Resolve a source_key → (graph_name, Source) ONLY if the student is
    entitled to it (fail-closed). Returns (None, None) otherwise — this is the
    read-side isolation gate: an unentitled corpus is never named in any query."""
    for s in await available_sources_for(email):
        if s.key == source_key and s.kind == "corpus" and s.graph_name:
            return s.graph_name, s
    return None, None


def work_meta(graph_name: str, work_slug: str) -> dict | None:
    """Light metadata for the reader shell (no chunk load)."""
    r = schema.graph(graph_name).query(
        "MATCH (f:Father)-[:WROTE]->(w:Work {slug:$s}) WHERE coalesce(w.ready,false)=true "
        "RETURN coalesce(w.title,w.slug), coalesce(f.name,f.slug), coalesce(f.era,''), "
        "       coalesce(w.language,''), coalesce(w.source_url,'')", {"s": work_slug})
    if not r.result_set:
        return None
    title, father, era, lang, src_url = r.result_set[0]
    foreign = bool(lang) and lang.strip().lower() not in ("english", "en", "")
    return {"title": title, "father": father, "era": era, "language": lang,
            "source_url": src_url, "foreign": foreign}


def _maybe_beta_to_uni(text: str) -> str:
    r"""TLG Beta Code → Greek Unicode, display-time and self-validating.

    Some harvested sources (Philo et al.) store Greek as Beta Code — ASCII
    with diacritic markers (``sofi/a``, ``qeo/j``, ``a)lla\``) — which is
    unreadable in the reader and untranslatable by the LLM. Detect by marker
    density, convert, and keep the conversion only if the result is actually
    Greek. Non-destructive: the stored corpus (ingest frozen) is untouched."""
    import re
    if not text:
        return text
    n = len(text)
    greek = sum(1 for ch in text if "\u0370" <= ch <= "\u03ff" or "\u1f00" <= ch <= "\u1fff")
    if greek > 0.02 * n:                      # already real Greek
        return text
    markers = len(re.findall(r"[a-z][)(/\\=|+]", text))
    if markers < 0.02 * n:                    # not Beta-Code-dense
        return text
    try:
        import betacode.conv
        # Perseus-flavor Beta Code writes final sigma as "j"; the converter
        # only knows "s" (auto-finalized), so normalize first. Safe here:
        # this branch is already detected-Beta-Code, not English.
        uni = betacode.conv.beta_to_uni(text.replace("j", "s"))
    except Exception as e:
        logger.warning("[library] betacode conversion failed: %s", e)
        return text
    g2 = sum(1 for ch in uni if "\u0370" <= ch <= "\u03ff" or "\u1f00" <= ch <= "\u1fff")
    return uni if g2 > 0.3 * max(len(uni), 1) else text


def _work_chunks(graph_name: str, work_slug: str) -> list[dict]:
    r = schema.graph(graph_name).query(
        "MATCH (w:Work {slug:$s})-[:HAS_CHUNK]->(k:PatristicChunk) "
        "RETURN coalesce(k.ordinal,0), coalesce(k.ref,''), coalesce(k.text,'') "
        "ORDER BY k.ordinal", {"s": work_slug})
    return [{"ordinal": int(o or 0), "ref": ref, "text": _maybe_beta_to_uni(txt)}
            for (o, ref, txt) in (r.result_set or [])]


def _dedupe_join(chunks: list[dict]) -> str:
    """Concatenate ordinal-ordered chunk texts, removing the ~150-char sliding
    overlap between consecutive chunks (that overlap was for embedding recall,
    not reading — showing it duplicates sentences on screen). Longest suffix∩prefix
    match wins."""
    full = ""
    for ch in chunks:
        t = ch["text"] or ""
        if not full:
            full = t
            continue
        maxk = min(len(full), len(t), 400)
        ov = 0
        for kk in range(maxk, 24, -1):
            if full[-kk:] == t[:kk]:
                ov = kk
                break
        full += t[ov:]
    return full


def _strip_running_headers(full: str) -> str:
    """Remove PDF running headers/footers that extraction wove INTO the prose
    (e.g. '[V1] 256 St Diadochos of Photiki On Spiritual Knowledge…' appearing
    mid-sentence). General, not overfitted: a short line whose digit-normalised
    form RECURS across the document is boilerplate (the same header on every
    page); bare page/volume markers go too. Legitimate prose lines don't repeat
    verbatim, so real text is preserved."""
    import re
    from collections import Counter
    lines = full.split("\n")
    norm = lambda s: re.sub(r"\d+", "#", re.sub(r"\s+", " ", s.strip().lower()))
    freq = Counter(norm(l) for l in lines if l.strip())

    def is_boiler(s: str) -> bool:
        ns = norm(s)
        if not ns:
            return False
        if re.fullmatch(r"\[?v?\d+\]?[\s.,·:;•\-—]*", ns):      # bare page/volume marker
            return True
        if re.fullmatch(r"[#\s.,·:;•\-—]+", ns):                # pure page numbers
            return True
        if len(ns) <= 95 and freq[ns] >= 4:                     # recurring short header/footer
            return True
        return False

    return "\n".join("" if is_boiler(l) else l for l in lines)


async def work_key_points(graph_name: str, work_slug: str) -> list[dict]:
    """5 clickable key points of a library work, in the same {label, question}
    shape as coursework insights so material.html renders them unchanged.
    Cached on the shared Work node (content-derived, no student data)."""
    import hashlib
    import json as _json
    g = schema.graph(graph_name)
    row = g.query(
        "MATCH (w:Work {slug:$slug}) RETURN w.insights_json, w.insights_hash",
        {"slug": work_slug}).result_set
    chunks = _work_chunks(graph_name, work_slug)
    if not chunks:
        return []
    # sample across the whole work (intros don't hold the argument)
    texts = [c.get("text") or "" for c in chunks]
    picks = (texts if len(texts) <= 10
             else [texts[round(i * (len(texts) - 1) / 9)] for i in range(10)])
    sample = ""
    for t in picks:
        if len(sample) >= 8000:
            break
        sample += ("\n\n" if sample else "") + t[:1200]
    digest = hashlib.sha256(sample.encode()).hexdigest()[:16]
    if row and row[0][0] and row[0][1] == digest:
        try:
            return _json.loads(row[0][0])
        except Exception:
            pass
    from app.qwen import QwenError, chat_json
    sys_p = ('/no_think Output ONLY {"points":[{"label":"...","question":"..."}]}. '
             "Extract the 5 KEY POINTS of THIS work — its main claims or movements, "
             "in the order it makes them. label: the point as one short assertive "
             "sentence (6-12 words) in the work's own terms. question: what a reader "
             "who taps that point wants opened up — where the work says it, the "
             "reasoning given, and what follows; answerable from the work alone.")
    try:
        out = await chat_json([{"role": "system", "content": sys_p},
                               {"role": "user", "content": f"WORK EXCERPTS:\n{sample}"}],
                              max_tokens=800, temperature=0.3)
        points = [{"label": str(x.get("label") or "").strip(),
                   "question": str(x.get("question") or "").strip()}
                  for x in (out.get("points") or [])
                  if str(x.get("question") or "").strip()][:5]
    except QwenError as e:
        logger.warning("[library keypoints] model unavailable: %s", e)
        return []
    if points:
        try:
            g.query("MATCH (w:Work {slug:$slug}) "
                    "SET w.insights_json = $j, w.insights_hash = $h",
                    {"slug": work_slug, "j": _json.dumps(points), "h": digest})
        except Exception:
            pass
    return points


def read_work_html(graph_name: str, work_slug: str) -> str:
    """The work as clean, flowing reader HTML for the .docsheet pane: chunk
    overlap removed, recurring page headers/footers stripped, hard extraction
    line-breaks healed, and numbered sections split into their own paragraphs."""
    import re
    from html import escape
    chunks = _work_chunks(graph_name, work_slug)
    if not chunks:
        return ""
    full = _dedupe_join(chunks)
    full = _strip_running_headers(full)
    # Heal ALL hard extraction line-breaks into flowing text — including the gaps
    # left where a running header was removed (so a header stripped mid-sentence
    # rejoins "…consciously senses…" instead of splitting it). Paragraphing then
    # comes from the numbered patristic sections themselves.
    text = re.sub(r"\s*\n\s*", " ", full)
    text = re.sub(r"[ \t]{2,}", " ", text).strip()
    # numbered sections (" 12. Capital…") each begin a new paragraph
    text = re.sub(r"\s+(?=\d{1,3}\.\s+[\"'“‘A-ZΑ-Ω])", "\n", text).strip()

    # a work with no (or sparse) numbered sections would otherwise be one wall
    # of text — split long runs at sentence boundaries (incl. Greek · and ;)
    # into reading-sized paragraphs: visual space, and blocks the bilingual
    # reader can translate 1:1.
    def _reading_paras(p: str, target: int = 1100, hard: int = 1800) -> list[str]:
        if len(p) <= hard:
            return [p]
        sentences = re.findall(r"[^.!?;·]+[.!?;·]+[\s”’\"']*|[^.!?;·]+$", p)
        parts, cur = [], ""
        for s in sentences:
            if cur and len(cur) + len(s) > target:
                parts.append(cur.strip())
                cur = s
            else:
                cur += s
        if cur.strip():
            parts.append(cur.strip())
        return parts or [p]

    paras = [q for p in text.split("\n") if p.strip() for q in _reading_paras(p.strip())]
    return "\n".join("<p>" + escape(p) + "</p>" for p in paras)


def search_work(graph_name: str, work_slug: str, query: str, k: int = 5) -> list[dict]:
    """Keyword-rank a work's own chunks against a query (always available — no
    GPU embedder needed). Grounds the reader's Explain/Ask on THIS work."""
    import re
    chunks = _work_chunks(graph_name, work_slug)
    if not chunks:
        return []
    terms = [w for w in re.findall(r"[a-zA-ZͰ-Ͽἀ-῿]{3,}", (query or "").lower())]
    if not terms:
        return chunks[:k]
    scored = []
    for ch in chunks:
        low = (ch["text"] or "").lower()
        score = sum(low.count(t) for t in set(terms))
        if score:
            scored.append((score, ch))
    scored.sort(key=lambda x: -x[0])
    return [c for _s, c in scored[:k]] or chunks[:k]


def read_work(graph_name: str, work_slug: str) -> dict | None:
    """Full readable work: metadata + chunks in reading order (by ordinal)."""
    g = schema.graph(graph_name)
    meta = g.query(
        "MATCH (f:Father)-[:WROTE]->(w:Work {slug:$s}) "
        "WHERE coalesce(w.ready,false)=true "
        "RETURN coalesce(w.title,w.slug), coalesce(f.name,f.slug), coalesce(f.slug,''), "
        "       coalesce(w.language,''), coalesce(w.source,''), coalesce(w.source_url,''), "
        "       coalesce(f.era,''), coalesce(f.tradition,'')",
        {"s": work_slug})
    if not meta.result_set:
        return None
    title, fname, fslug, lang, src, src_url, fera, ftrad = meta.result_set[0]
    ch = g.query(
        "MATCH (w:Work {slug:$s})-[:HAS_CHUNK]->(k:PatristicChunk) "
        "RETURN coalesce(k.ordinal,0), coalesce(k.ref,''), coalesce(k.text,''), "
        "       coalesce(k.language,'') ORDER BY k.ordinal",
        {"s": work_slug})
    chunks = [{"ordinal": int(o or 0), "ref": ref, "text": txt, "language": cl}
              for (o, ref, txt, cl) in (ch.result_set or [])]
    foreign = bool(lang) and lang.strip().lower() not in ("english", "en", "")
    return {"title": title, "father": fname, "father_slug": fslug, "language": lang,
            "era": fera, "tradition": ftrad, "source": src, "source_url": src_url,
            "foreign": foreign, "chunks": chunks, "n_chunks": len(chunks)}
