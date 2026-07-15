"""Run + self-test the patristic concept-extraction graph on the REAL corpus.

Usage (inside the web container):
    python -m app.patristics.extraction.run --limit 3
    python -m app.patristics.extraction.run --limit 3 --dry-run

Exits non-zero if the E12 audit fails — so it doubles as a test.
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from app.patristics.schema import graph
from .graph import build_graph


async def _main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=3)
    ap.add_argument("--tradition", default="eastern_orthodox")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    app = build_graph()
    print(f"→ running extraction graph: batch_size={args.limit} dry_run={args.dry_run}")
    state = await app.ainvoke({
        "batch_size": args.limit,
        "tradition": args.tradition,
        "dry_run": args.dry_run,
    })

    processed = state.get("processed", [])
    written = state.get("written", {})
    audit = state.get("audit", {})

    print(f"\n[E0] selected {len(state.get('chunks', []))} chunks")
    for p in processed:
        names = ", ".join(c["name"] for c in p["concepts"] if c.get("grounded")) or "(none grounded)"
        print(f"  {p['chunk_id']:<24} [{p['status']}] {len(p['concepts'])} cand → {names}")
    print(f"[E11] written: {written}")
    print(f"[E12] audit ok={audit.get('ok')} checks={audit.get('checks')}")
    if audit.get("violations"):
        print(f"      VIOLATIONS: {audit['violations']}")

    # Idempotency probe: how many chunks now carry the processed marker?
    g = graph()
    r = g.query("MATCH (k:PatristicChunk) WHERE k.concepts_extracted_at IS NOT NULL "
                "RETURN count(k)")
    marked_total = r.result_set[0][0] if r.result_set else 0
    r2 = g.query("MATCH (c:Concept) RETURN count(c)")
    concept_total = r2.result_set[0][0] if r2.result_set else 0
    r3 = g.query("MATCH (l:Locus) RETURN count(l)")
    locus_total = r3.result_set[0][0] if r3.result_set else 0
    r4 = g.query("MATCH ()-[r:REL]->() RETURN count(r)")
    rel_total = r4.result_set[0][0] if r4.result_set else 0
    print(f"\n[corpus] chunks marked processed (all-time): {marked_total}")
    print(f"[corpus] :Concept nodes: {concept_total} | :Locus nodes: {locus_total} | REL edges: {rel_total}")

    ok = bool(audit.get("ok"))
    print(f"\n{'PASS' if ok else 'FAIL'} — E12 audit {'passed' if ok else 'FAILED'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
