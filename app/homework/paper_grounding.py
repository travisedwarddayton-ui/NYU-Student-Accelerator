"""Populi-native grounding for the segment paper writer.

The existing homework retrieval (``app.homework.retrieval``) targets the
D2L/Brightspace graph shape (``HAS_MODULE → HAS_ITEM``) and Voyage 2048-d
query vectors — incompatible with Populi materials, which hang chunks off
``(:LMSCourse)-[:HAS_RESOURCE]->(:LMSResource)-[:HAS_CHUNK]`` and are embedded
at Qwen 4096-d. This module grounds against the **Populi** shape, anchored at
the Student root, and spans **all** the student's courses (the paper is meant
to draw on the totality of their learning material, not one course).

Retrieval is keyword-over-all-chunks today (no GPU dependency, always
available); a semantic path drops in once the 4096/1024-d embedder is
co-resident — same contract, better ranking.
"""
from __future__ import annotations

import logging
import re as _re

from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)

_STOP = {
    "the", "and", "for", "are", "but", "not", "you", "all", "any", "can", "her",
    "was", "one", "our", "out", "his", "has", "had", "how", "what", "why", "who",
    "does", "did", "this", "that", "with", "from", "have", "them", "they", "will",
    "into", "than", "then", "when", "were", "been", "being", "about", "which",
    "essay", "paper", "assignment", "section", "discuss", "write", "analyse",
    "analyze", "explain", "describe", "compare", "using", "based",
}


def _terms(text: str) -> tuple[list[str], list[str]]:
    words = _re.findall(r"[a-z0-9]+", (text or "").lower())
    content = [w for w in words if len(w) >= 3 and w not in _STOP]
    uni = list(dict.fromkeys(content))
    bi = [f"{content[i]} {content[i+1]}" for i in range(len(content) - 1)]
    return uni, list(dict.fromkeys(bi))


def retrieve_grounding(email: str, query: str, *, scope: str = "all",
                       course_lms_id: str | None = None, k: int = 8) -> list[dict]:
    """Keyword retrieval over the student's Populi chunks (list-only API —
    see ``retrieve_with_coverage`` for the ranked passages PLUS the coverage
    report)."""
    passages, _cov = retrieve_with_coverage(email, query, scope=scope,
                                            course_lms_id=course_lms_id, k=k)
    return passages


def retrieve_with_coverage(email: str, query: str, *, scope: str = "all",
                           course_lms_id: str | None = None,
                           k: int = 8) -> tuple[list[dict], dict]:
    """TF-IDF keyword retrieval, Student-anchored, plus a COVERAGE report so
    callers can show how much of the evidence base was actually searched
    (no silent caps).

    The old scorer counted raw term hits, so generic terms ("church",
    "orthodox") saturated it: every broadly-on-topic chunk tied at the same
    score and the RARE terms that actually locate the evidence
    ("eschatology") counted no more than the common ones — measured live, a
    corpus with 35 eschatology chunks returned none of them. IDF weighting
    makes rare terms dominate; same lesson the Coach's performance snapshot
    already learned.

    ``scope='all'`` spans every enrolled course (the default — totality of
    the student's material); ``scope='course'`` restricts to
    ``course_lms_id``. Returns ``([{text, material, course, score}...],
    {chunks_searched, passages_returned, materials})`` ranked best-first.
    """
    import math
    uni, bi = _terms(query)
    empty_cov = {"chunks_searched": 0, "passages_returned": 0, "materials": []}
    if not uni:
        return [], empty_cov
    graph = get_student_graph(email)
    course_filter = "" if scope == "all" or not course_lms_id else "{lms_id:$cid}"
    base = (f"MATCH (s:Student {{email:$e}})-[:ENROLLED_IN]->(c:LMSCourse {course_filter})"
            "-[:HAS_RESOURCE]->(r:LMSResource)-[:HAS_CHUNK]->(k:LMSChunk) "
            "WHERE coalesce(k.quality,'') <> 'unreadable' ")
    params = {"e": email, "cid": course_lms_id}
    try:
        total = int(graph.query(base + "RETURN count(k)", params).result_set[0][0])
        if not total:
            return [], empty_cov
        # document frequency per term (one round trip) -> IDF weights
        terms = uni + bi
        dfr = graph.query(
            "UNWIND $terms AS t " + base +
            "AND toLower(k.text) CONTAINS t RETURN t, count(k)",
            {**params, "terms": terms}).result_set
        df = {t: int(n) for t, n in dfr}
        tw = [{"t": t, "w": math.log((total + 1) / (df.get(t, 0) + 1)) + 1.0}
              for t in uni if df.get(t, 0) > 0]
        bw = [{"t": t, "w": 2.0 * (math.log((total + 1) / (df.get(t, 0) + 1)) + 1.0)}
              for t in bi if df.get(t, 0) > 0]
        if not tw and not bw:
            return [], {**empty_cov, "chunks_searched": total}
        res = graph.query(
            base +
            """
            WITH k, r, c, toLower(k.text) AS lt
            WITH k, r, c,
                 reduce(s = 0.0, x IN $tw | s + CASE WHEN lt CONTAINS x.t THEN x.w ELSE 0.0 END)
               + reduce(s = 0.0, x IN $bw | s + CASE WHEN lt CONTAINS x.t THEN x.w ELSE 0.0 END)
                 AS score
            WHERE score > 0
            RETURN k.text AS text, r.name AS material, c.code AS course, score
            ORDER BY score DESC LIMIT $k
            """,
            {**params, "tw": tw, "bw": bw, "k": k},
        )
    except Exception as e:
        logger.warning("[paper grounding] retrieval failed: %s", e)
        return [], empty_cov
    student = [{"text": t or "", "material": m or "course material",
                "course": c or "", "score": round(float(s), 2), "kind": "course",
                "father": "", "work": "", "ref": ""}
               for t, m, c, s in res.result_set]
    # Blend in the shared Patristics corpus — "totality of information we have".
    # Empty (returns []) until the corpus is ingested; then it contributes
    # source-citable passages ranked by the same term-overlap score.
    try:
        from app.patristics.schema import keyword_search as _patristic_search
        patristic = _patristic_search(query, k=max(3, k // 2))
    except Exception as e:
        logger.warning("[paper grounding] patristic search skipped: %s", e)
        patristic = []
    merged = student + patristic
    merged.sort(key=lambda p: p.get("score", 0), reverse=True)
    out = merged[:k]
    coverage = {"chunks_searched": total,
                "passages_returned": len(out),
                "materials": sorted({p.get("material") or p.get("work") or ""
                                     for p in out if p})}
    return out, coverage


def cite_label(p: dict) -> str:
    """Human-readable inline citation label the writer uses, e.g.
    '(Ignatius of Antioch, Epistle to the Ephesians 5.2)' for a Father, or the
    document title for a course reading."""
    if p.get("kind") == "patristic":
        parts = [x for x in (p.get("father"), p.get("work")) if x]
        base = ", ".join(parts) if parts else (p.get("material") or "Patristic source")
        return base + (f" {p['ref']}" if p.get("ref") else "")
    # course reading — a readable title (drop the file extension)
    m = p.get("material") or "course material"
    return _re.sub(r"\.(pdf|docx?|txt|md|pptx?|rtf)$", "", m, flags=_re.I)


def bib_entry(c: dict) -> str:
    """A bibliography line for a source used in the paper."""
    if c.get("kind") == "patristic":
        f, w, r = c.get("father") or "", c.get("work") or "", c.get("ref") or ""
        e = ""
        if f:
            e += f + ". "
        if w:
            e += f"{w}. "
        if r:
            e += f"({r})."
        return e.strip() or (c.get("material") or "Patristic source")
    m = c.get("material") or "Course material"
    return _re.sub(r"\.(pdf|docx?|txt|md|pptx?|rtf)$", "", m, flags=_re.I)


def build_bibliography(segments: list) -> list[str]:
    """Unique, formatted sources across the paper's (approved) segments — built
    from the grounding actually used, not parsed from the prose, so it is
    reliable. Course readings and Fathers both appear."""
    seen, out = set(), []
    for seg in segments or []:
        if seg.get("status") not in (None, "approved", "draft"):
            continue
        for c in (seg.get("citations") or []):
            e = bib_entry(c)
            key = e.lower().strip()
            if e and key not in seen:
                seen.add(key)
                out.append(e)
    return sorted(out, key=str.lower)


def context_block(passages: list[dict]) -> str:
    """Numbered context for the prompt. Each passage carries the exact inline
    citation label the writer must use, so citations are grounded in real
    sources and never invented."""
    return "\n\n".join(
        f"(cite in text as: {cite_label(p)})\n{p.get('text') or ''}"
        for p in passages
    )
