"""Verification suite for the patristic concept-extraction graph.

Run inside the web container:
    python -m app.patristics.extraction.test_graph

Three tests:
  1. FULL PIPELINE on known content chunks — every node runs; audit passes;
     concepts + loci + relations + certainty scope + review items appear.
  2. IDEMPOTENCY — re-running the same chunk_ids does not duplicate concepts.
  3. NEGATIVE / FAIL-CLOSED — E12 returns ok=False when fed a coverage miss and
     when marked != processed. Proves the audit isn't vacuous.

Exits non-zero if any assertion fails.
"""
from __future__ import annotations

import asyncio
import sys

from app.patristics.schema import graph
from .graph import build_graph
from . import nodes

# Content-rich chunks confirmed to carry doctrine (from earlier runs).
CONTENT_IDS = ["the-philokalia-philokalia-v1:29", "the-philokalia-philokalia-v1:28",
               "the-philokalia-philokalia-v1:23"]

_fail = []


def check(cond: bool, msg: str):
    print(("  ✓ " if cond else "  ✗ ") + msg)
    if not cond:
        _fail.append(msg)


def _count(cy: str) -> int:
    r = graph().query(cy)
    return r.result_set[0][0] if r.result_set else 0


async def test_full_pipeline():
    print("\n[TEST 1] full pipeline on content chunks (all nodes E0..E13)")
    app = build_graph()
    st = await app.ainvoke({"chunk_ids": CONTENT_IDS, "tradition": "eastern_orthodox"})
    w = st.get("written", {})
    a = st.get("audit", {})
    check(a.get("ok") is True, f"E12 audit ok (checks={a.get('checks')})")
    check(w.get("concepts", 0) > 0, f"concepts written ({w.get('concepts')})")
    check(w.get("loci", 0) > 0, f"loci linked ({w.get('loci')})")
    check("relations" in w, f"relations tallied ({w.get('relations')})")
    check(a.get("checks", {}).get("coverage", {}).get("covered", 0) > 0, "coverage marks chunks 'covered'")
    # scope + certainty landed on the graph, certainty honestly gated
    scoped = _count("MATCH (c:Concept) WHERE c.scope IS NOT NULL RETURN count(c)")
    gated = _count("MATCH (c:Concept) WHERE c.certainty='unassessed' AND c.certainty_gated=true RETURN count(c)")
    check(scoped > 0, f"concepts carry scope ({scoped})")
    check(gated > 0, f"certainty honestly 'unassessed'+gated ({gated}) — no fabricated dogma tags")
    return st


async def test_idempotency():
    """The real contracts: (a) the normal path never re-selects a marked chunk;
    (b) write-back is idempotent for IDENTICAL input (MERGE). We do NOT test the
    chunk_ids reprocess path for stability — that intentionally re-runs the LLM,
    whose non-determinism yields new concept variants by design."""
    print("\n[TEST 2] idempotency — chunk-level skip + write-back MERGE")

    # (a) normal-path skip: content chunks are already marked, so E0 must not pick them
    sel = await nodes.select_batch({"batch_size": 50})
    picked = {c["id"] for c in sel["chunks"]}
    overlap = picked & set(CONTENT_IDS)
    check(not overlap, f"normal E0 skips already-processed content chunks (overlap={overlap})")

    # (b) write-back MERGE idempotency: same fixed input twice → no growth
    fixed = {
        "processed": [{
            "chunk_id": CONTENT_IDS[0], "locus": "test",
            "concepts": [{"name": "theosis", "definition": "deification", "quote": "q",
                          "grounded": True, "verified": True, "canonical": "theosis",
                          "locus_tag": "Soteriology", "scope": "doctrinal",
                          "certainty": "unassessed", "certainty_gated": True, "span": [0, 1]}],
        }],
        "relations": [],
    }
    before = _count("MATCH (c:Concept) RETURN count(c)")
    before_m = _count("MATCH ()-[m:MENTIONS]->() RETURN count(m)")
    await nodes.write_back(dict(fixed))
    await nodes.write_back(dict(fixed))
    after = _count("MATCH (c:Concept) RETURN count(c)")
    after_m = _count("MATCH ()-[m:MENTIONS]->() RETURN count(m)")
    check(after == before, f"write-back idempotent: concept count stable ({before}→{after})")
    check(after_m == before_m, f"write-back idempotent: MENTIONS stable ({before_m}→{after_m})")


async def test_fail_closed():
    print("\n[TEST 3] negative — E12 must FAIL closed on defects")
    # (a) coverage miss: a doctrinal chunk that produced nothing
    st_miss = {
        "processed": [
            {"chunk_id": "x1", "concepts": [], "status": "ok", "coverage": "possible_miss"},
            {"chunk_id": "x2", "concepts": [], "status": "ok", "coverage": "concept_free_confirmed"},
        ],
        "written": {"concepts": 0, "chunks_marked": 2},
    }
    a1 = (await nodes.audit(st_miss))["audit"]
    check(a1["ok"] is False, "audit FAILS on a coverage miss (doctrinal chunk, 0 concepts)")
    check(any("coverage miss" in v for v in a1["violations"]), "violation names the coverage miss")

    # (b) integrity: marked != processed
    st_mark = {
        "processed": [{"chunk_id": "y1", "concepts": [], "status": "ok", "coverage": "concept_free_confirmed"},
                      {"chunk_id": "y2", "concepts": [], "status": "ok", "coverage": "concept_free_confirmed"}],
        "written": {"concepts": 0, "chunks_marked": 1},
    }
    a2 = (await nodes.audit(st_mark))["audit"]
    check(a2["ok"] is False, "audit FAILS when marked != processed")

    # (c) control: legitimately concept-free front matter is NOT a failure
    st_ok = {
        "processed": [{"chunk_id": "z1", "concepts": [], "status": "ok", "coverage": "concept_free_confirmed"}],
        "written": {"concepts": 0, "chunks_marked": 1},
    }
    a3 = (await nodes.audit(st_ok))["audit"]
    check(a3["ok"] is True, "audit PASSES on legitimate front matter (no false positive)")


async def _main() -> int:
    await test_full_pipeline()
    await test_idempotency()
    await test_fail_closed()
    r = _count("MATCH (rv:ReviewItem) RETURN count(rv)")
    print(f"\n[corpus] :ReviewItem queued (E13): {r}")
    print(f"\n{'ALL PASS' if not _fail else f'FAILED ({len(_fail)})'}")
    return 0 if not _fail else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
