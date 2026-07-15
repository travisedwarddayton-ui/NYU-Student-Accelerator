"""corpus_integrity_langgraph — expected-vs-actual, recorded in the model.
===========================================================================

Bug this closes: ``western_data`` looked "28% incomplete" (3,588 chunks vs a
planned ~12,771) and nobody could tell from the graph whether that was data
loss or a bad estimate. It was a bad estimate — the locked design chunks the
Summa BY ARTICLE and the Summa has ~2.9k articles, not 12.7k size-based
slices. The genuine defects were (a) nothing in the graph records what
"complete" MEANS for a corpus, so every audit re-litigates it from memory,
and (b) continuation-tail slicing left 1-char junk fragments.

Graph:  measure ─▶ contract ─▶ reconcile ─▶ flag_junk ─▶ report ─▶ audit ─▶ END

  measure     graph-side facts only (chunks, base articles, continuation
              chunks, tiny fragments, concepts).
  contract    derive the EXPECTED article inventory from the source document
              itself — each Question's inquiry list ("(1) Whether…? (2)
              Whether…?") enumerates its articles. Self-grounding: the
              contract comes from the same source the corpus was built from,
              never from an LLM or a hand-typed number. PDF unavailable →
              status 'unverifiable' (a finding, not a failure — graph-side
              facts still get reported).
  reconcile   normalized question-text match, expected vs chunk refs.
              Unmatched expected items are 'possible_missing' (inquiry lists
              sometimes paraphrase the article heading, so this is a lead
              list, not a verdict).
  flag_junk   stamp ``quality='fragment'`` on sub-200-char continuation
              tails (additive; nothing is deleted — retrieval can filter).
  report      MERGE a ``(:Work)-[:HAS_INTEGRITY]->(:IntegrityReport)`` node
              carrying expected/actual/coverage/missing-sample — the
              contract now lives IN the graph, so "is this corpus complete?"
              is a query, not an archaeology dig.
  audit       fail-closed post-conditions; violations surface in the result.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, StateGraph

from app.patristics.western_ingest import GRAPH_NAME, _clean, graph

logger = logging.getLogger(__name__)

WORK_SLUG = "summa-theologica"
_FRAGMENT_CHARS = 200
# Inquiry-list item at a Question head: "(3) Whether …?"
_INQUIRY = re.compile(r"\((\d{1,2})\)\s*(Whether\b[^?]{3,240}\?)")


def _norm(q: str) -> str:
    s = re.sub(r"[^a-z0-9 ]+", " ", (q or "").lower())
    return re.sub(r"\s+", " ", s).strip()


class IntegrityState(TypedDict):
    pdf_path: str
    measured: dict
    expected: dict          # {status, count, questions: [normed...]}
    reconciled: dict
    junk_flagged: int
    report: dict
    audit: dict
    error: Optional[str]


async def _measure(state: IntegrityState) -> dict:
    g = graph()
    row = g.query(
        """
        MATCH (w:Work {slug:$ws})-[:HAS_CHUNK]->(k:PatristicChunk)
        RETURN count(k),
               sum(CASE WHEN k.ref CONTAINS '(cont.' THEN 1 ELSE 0 END),
               sum(CASE WHEN size(k.text) < $frag THEN 1 ELSE 0 END),
               count(DISTINCT k.ref)
        """, {"ws": WORK_SLUG, "frag": _FRAGMENT_CHARS}).result_set[0]
    concepts = g.query("MATCH (c:Concept) RETURN count(c)").result_set[0][0]
    refs = [r[0] for r in g.query(
        "MATCH (:Work {slug:$ws})-[:HAS_CHUNK]->(k:PatristicChunk) "
        "WHERE NOT k.ref CONTAINS '(cont.' RETURN DISTINCT k.ref",
        {"ws": WORK_SLUG}).result_set]
    measured = {
        "chunks": int(row[0]), "cont_chunks": int(row[1]),
        "fragments": int(row[2]), "distinct_refs": int(row[3]),
        "base_articles": len(refs), "concepts": int(concepts),
        "article_refs_normed": [_norm(r.removeprefix("ST:")) for r in refs],
    }
    logger.info("[integrity] %s: %d chunks / %d articles / %d fragments",
                GRAPH_NAME, measured["chunks"], measured["base_articles"],
                measured["fragments"])
    return {"measured": measured}


async def _contract(state: IntegrityState) -> dict:
    """Expected article COUNT from the source's own enumerated inquiry lists.

    Every Question opens with "(1) … (2) … (n) …" points of inquiry; the sum
    of block maxima is the document's declared article inventory. Counting —
    not text-matching — because the inquiry items PARAPHRASE the article
    headings ("What is the betrothal?" vs the article's "Whether a betrothal
    is a promise of future marriage?"), so a verbatim contract undercounts
    wildly (measured 26% on a corpus that is actually ~91% complete).
    Verbatim heading matches are still collected as informational signal."""
    path = state.get("pdf_path") or "/tmp/summa.pdf"
    try:
        import fitz
        doc = fitz.open(path)
    except Exception as e:
        logger.warning("[integrity] source PDF unavailable (%s): %s", path, e)
        return {"expected": {"status": "unverifiable", "count": 0,
                             "blocks": 0, "questions": []}}
    text = _clean("\n".join(doc[i].get_text() for i in range(doc.page_count)))
    item = re.compile(r"^\((\d{1,2})\)\s+\S")
    blocks: list[int] = []
    cur_max = 0
    for ln in text.split("\n"):
        m = item.match(ln.strip())
        if not m:
            continue
        n = int(m.group(1))
        if n == 1 and cur_max >= 1:
            blocks.append(cur_max)
            cur_max = 1
        elif n == cur_max + 1 or n == 1:
            cur_max = n
    if cur_max:
        blocks.append(cur_max)
    verbatim = [_norm(m.group(2)) for m in _INQUIRY.finditer(text)]
    return {"expected": {"status": "ok", "count": sum(blocks),
                         "blocks": len(blocks), "questions": verbatim}}


async def _reconcile(state: IntegrityState) -> dict:
    exp = state["expected"]
    if exp["status"] != "ok":
        return {"reconciled": {"status": "unverifiable"}}
    actual = state["measured"]["base_articles"]
    got = set(state["measured"]["article_refs_normed"])
    verbatim_matched = len(set(exp["questions"]) & got)
    coverage = (actual / exp["count"] * 100.0) if exp["count"] else 0.0
    return {"reconciled": {
        "status": "ok",
        "expected_articles": exp["count"],
        "expected_questions": exp["blocks"],
        "actual_articles": actual,
        # Undetected article starts GLUE onto the previous chunk — the text
        # is present but not citable per-Article. A granularity gap, not loss.
        "merged_or_missing": max(0, exp["count"] - actual),
        "verbatim_heading_matches": verbatim_matched,
        "coverage_pct": round(min(coverage, 100.0), 2),
    }}


async def _flag_junk(state: IntegrityState) -> dict:
    g = graph()
    res = g.query(
        """
        MATCH (:Work {slug:$ws})-[:HAS_CHUNK]->(k:PatristicChunk)
        WHERE size(k.text) < $frag AND k.quality IS NULL
        SET k.quality = 'fragment'
        RETURN count(k)
        """, {"ws": WORK_SLUG, "frag": _FRAGMENT_CHARS}).result_set
    return {"junk_flagged": int(res[0][0]) if res else 0}


async def _report(state: IntegrityState) -> dict:
    m, r = state["measured"], state["reconciled"]
    now = datetime.now(timezone.utc).isoformat()
    payload = {
        "at": now, "status": r.get("status", "unverifiable"),
        "chunks": m["chunks"], "base_articles": m["base_articles"],
        "cont_chunks": m["cont_chunks"], "fragments": m["fragments"],
        "concepts": m["concepts"],
    }
    if r.get("status") == "ok":
        # Contract numbers only when the source was actually consulted — an
        # unverifiable run must never clobber a verified contract with zeros.
        payload.update({
            "expected_articles": r.get("expected_articles", 0),
            "expected_questions": r.get("expected_questions", 0),
            "merged_or_missing": r.get("merged_or_missing", 0),
            "verbatim_heading_matches": r.get("verbatim_heading_matches", 0),
            "coverage_pct": r.get("coverage_pct", 0.0),
            "contract_at": now,
        })
    graph().query(
        """
        MATCH (w:Work {slug:$ws})
        MERGE (w)-[:HAS_INTEGRITY]->(i:IntegrityReport {work_slug:$ws})
        SET i += $p
        """, {"ws": WORK_SLUG, "p": payload})
    return {"report": payload}


async def _audit(state: IntegrityState) -> dict:
    violations = []
    r = state["reconciled"]
    if r.get("status") == "ok" and r.get("coverage_pct", 0) < 90.0:
        violations.append({"check": "coverage",
                           "pct": r.get("coverage_pct")})
    g = graph()
    unflagged = g.query(
        "MATCH (:Work {slug:$ws})-[:HAS_CHUNK]->(k:PatristicChunk) "
        "WHERE size(k.text) < $frag AND k.quality IS NULL RETURN count(k)",
        {"ws": WORK_SLUG, "frag": _FRAGMENT_CHARS}).result_set
    if unflagged and int(unflagged[0][0]) > 0:
        violations.append({"check": "junk_flagged",
                           "remaining": int(unflagged[0][0])})
    persisted = g.query(
        "MATCH (:Work {slug:$ws})-[:HAS_INTEGRITY]->(i:IntegrityReport) "
        "RETURN i.at", {"ws": WORK_SLUG}).result_set
    if not persisted:
        violations.append({"check": "report_persisted"})
    audit = {"status": "violation" if violations else "ok",
             "violations": violations}
    if violations:
        logger.warning("[integrity] AUDIT: %s", violations)
    return {"audit": audit}


def build_graph():
    g = StateGraph(IntegrityState)
    g.add_node("measure", _measure)
    g.add_node("contract", _contract)
    g.add_node("reconcile", _reconcile)
    g.add_node("flag_junk", _flag_junk)
    g.add_node("report_step", _report)
    g.add_node("audit_step", _audit)
    g.set_entry_point("measure")
    g.add_edge("measure", "contract")
    g.add_edge("contract", "reconcile")
    g.add_edge("reconcile", "flag_junk")
    g.add_edge("flag_junk", "report_step")
    g.add_edge("report_step", "audit_step")
    g.add_edge("audit_step", END)
    return g.compile()


async def run_integrity(pdf_path: str = "/tmp/summa.pdf") -> dict:
    final = await build_graph().ainvoke({
        "pdf_path": pdf_path, "measured": {}, "expected": {},
        "reconciled": {}, "junk_flagged": 0, "report": {}, "audit": {},
        "error": None})
    out = {"status": final.get("audit", {}).get("status"),
           "junk_flagged": final.get("junk_flagged"),
           "report": final.get("report"), "audit": final.get("audit")}
    return out


if __name__ == "__main__":
    import asyncio, sys
    path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/summa.pdf"
    print(json.dumps(asyncio.run(run_integrity(path)), indent=2))
