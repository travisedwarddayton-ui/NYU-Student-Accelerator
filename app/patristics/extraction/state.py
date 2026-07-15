"""Extraction graph state — the single audited object every node reads/writes.

Keeping all cross-node data here (not in hidden globals) is what makes the run
auditable: after any node you can inspect exactly what it produced.
"""
from __future__ import annotations

from typing import Any, TypedDict


class ExtractionState(TypedDict, total=False):
    # --- inputs / config ---
    batch_size: int              # max chunks to pull this run (E0)
    chunk_ids: list[str]         # optional: (re)process these specific chunk ids (E0)
    tradition: str               # "eastern_orthodox" | "oriental_orthodox" | "roman_catholic" (certainty-tag scope, E8)
    graph_name: str              # corpus graph to target (default patristic_data; "western_data" for the Summa)
    dry_run: bool                # if True, E11 does not write back

    # --- E0 selector/batcher ---
    chunks: list[dict[str, Any]]     # [{id, text, ref, work, father}] unprocessed

    # --- E1 preprocess ---
    # chunks get enriched in place with {lang, locus, norm_snippet}

    # --- E2..E10 per-chunk results ---
    # each: {chunk_id, concepts:[{name, definition, quote, ...}], status, error?}
    processed: list[dict[str, Any]]

    # --- E7 relationships ---
    relations: list[dict[str, Any]]  # [{src, type, dst, chunk_id}]

    # --- E10 ambiguity gate ---
    review_queue: list[dict[str, Any]]  # [{kind, chunk_id, name}]

    # --- E11 write-back tally ---
    written: dict[str, int]          # {concepts, mentions, loci, relations, chunks_marked}

    # --- E13 HITL ---
    reviews_queued: int

    # --- E12 audit ---
    audit: dict[str, Any]            # {ok: bool, checks: {...}, violations: [...]}

    # --- diagnostics ---
    errors: list[str]
