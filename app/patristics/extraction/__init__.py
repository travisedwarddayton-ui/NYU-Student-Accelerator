"""Patristic concept-extraction LangGraph.

Builds the concept/taxonomy layer on top of the flat Father->Work->PatristicChunk
corpus (see docs/engineering/patristic_concept_extraction_graph.md). Auditable,
idempotent, grounded. Replaces the ad-hoc upserts in app/patristics/schema.py.

Nodes are added incrementally (E0..E13). This package is additive — it never
mutates Father/Work/Chunk destructively; it only writes the :Concept layer and
per-chunk extraction markers, and every write is idempotent (MERGE-keyed).
"""
from __future__ import annotations

import logging
from typing import Any, Iterable

logger = logging.getLogger(__name__)


async def sweep(
    chunk_ids: Iterable[str] | None = None,
    tradition: str = "eastern_orthodox",
    batch_size: int = 25,
    max_batches: int = 1000,
    continue_on_audit_fail: bool = False,
    graph_name: str | None = None,
) -> dict[str, Any]:
    """Auto-entrypoint — run concept extraction over freshly-ingested patristic
    chunks. Call this immediately after `upsert_chunks()` so every ingest also
    builds its concept layer (mirrors the coursework content-hash pattern).

    - ``chunk_ids`` given: (re)process exactly those ids. The E2 hash-guard skips
      any whose text is unchanged since last extraction, so passing the just-
      written ids is safe and cheap even on a re-ingest.
    - ``chunk_ids`` None: drain every chunk with no ``concepts_extracted_at``
      marker, in batches, until none remain (or ``max_batches`` reached).

    Idempotent by construction: unchanged chunks are skipped (NULL-marker on the
    normal path, content-hash on the reprocess path). Fail-closed: the sweep
    STOPS if any batch's E12 audit reports a violation. Returns a summary.
    """
    from .graph import build_graph

    app = build_graph()
    base = {"tradition": tradition}
    if graph_name:
        base["graph_name"] = graph_name      # target western_data etc.; None → patristic_data

    if chunk_ids is not None:
        ids = list(chunk_ids)
        if not ids:
            return {"batches": 0, "audit_ok": True, "totals": {}, "note": "no chunk_ids"}
        st = await app.ainvoke({"chunk_ids": ids, **base})
        audit = st.get("audit", {})
        logger.info("[sweep] targeted %d ids: audit_ok=%s written=%s",
                    len(ids), audit.get("ok"), st.get("written"))
        return {"batches": 1, "audit_ok": bool(audit.get("ok")),
                "totals": st.get("written", {}), "violations": audit.get("violations", [])}

    totals = {"concepts": 0, "mentions": 0, "loci": 0, "relations": 0, "chunks_marked": 0}
    batches = 0
    audit_ok = True
    violations: list[str] = []
    flagged_batches = 0
    while batches < max_batches:
        st = await app.ainvoke({"batch_size": batch_size, **base})
        if not st.get("chunks"):
            break                          # nothing left unprocessed → done
        batches += 1
        for k in totals:
            totals[k] += st.get("written", {}).get(k, 0)
        audit = st.get("audit", {})
        if not audit.get("ok"):
            audit_ok = False
            batch_v = audit.get("violations", [])
            if continue_on_audit_fail:
                # BULK backfill: a coverage flag (doctrinal chunk, 0 concepts) is
                # already captured as a :ReviewItem — record it and keep draining
                # rather than halting the whole corpus. Chunks are still marked,
                # so the loop still terminates.
                flagged_batches += 1
                violations.extend(f"batch{batches}:{v}" for v in batch_v)
                logger.warning("[sweep] batch %d audit flag (continuing): %s", batches, batch_v)
            else:
                violations = batch_v
                logger.error("[sweep] STOPPING — audit violation in batch %d: %s", batches, violations)
                break                      # fail-closed: do not keep writing past a defect
        if batches % 10 == 0:
            logger.info("[sweep] progress: %d batches, %d concepts, %d chunks marked",
                        batches, totals["concepts"], totals["chunks_marked"])
    logger.info("[sweep] drained %d batch(es): audit_ok=%s flagged_batches=%d totals=%s",
                batches, audit_ok, flagged_batches, totals)
    return {"batches": batches, "audit_ok": audit_ok, "flagged_batches": flagged_batches,
            "totals": totals, "violations": violations[:50]}
