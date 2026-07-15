"""Full-corpus patristic concept-extraction sweep — background job.

Drains EVERY unprocessed :PatristicChunk through the extraction graph, building
the :Concept/:Locus/:REL taxonomy layer over the whole corpus.

Idempotent + resumable + bulk-tolerant: safe to re-run after any interruption
(content-hash / NULL-marker skips finished chunks); coverage flags are recorded
as :ReviewItems and do NOT halt the run.

    python -m app.patristics.extraction.sweep_runner                 # East (patristic_data)
    python -m app.patristics.extraction.sweep_runner western_data roman_catholic
"""
from __future__ import annotations

import asyncio
import logging
import sys

from app.neo4j_driver import falkor_client
from . import sweep

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s",
                    stream=sys.stdout)
log = logging.getLogger("concept_sweep")

# CLI: [graph_name] [tradition]. Defaults preserve the original East behaviour.
GRAPH_NAME = sys.argv[1] if len(sys.argv) > 1 else "patristic_data"
TRADITION = sys.argv[2] if len(sys.argv) > 2 else (
    "roman_catholic" if GRAPH_NAME == "western_data" else "eastern_orthodox")


def _remaining() -> int:
    r = falkor_client.select_graph(GRAPH_NAME).query(
        "MATCH (k:PatristicChunk) WHERE k.text IS NOT NULL AND k.text<>'' "
        "AND k.concepts_extracted_at IS NULL RETURN count(k)")
    return r.result_set[0][0] if r.result_set else 0


async def _main() -> int:
    start_remaining = _remaining()
    log.info("=== CONCEPT SWEEP START [%s / %s] — %d chunks remaining ===",
             GRAPH_NAME, TRADITION, start_remaining)
    res = await sweep(batch_size=25, continue_on_audit_fail=True,
                      graph_name=GRAPH_NAME, tradition=TRADITION)
    left = _remaining()
    log.info("=== SWEEP DONE [%s] — %s ===", GRAPH_NAME, res)
    log.info("=== remaining after run: %d (was %d) ===", left, start_remaining)
    return 0 if (left < start_remaining or start_remaining == 0) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
