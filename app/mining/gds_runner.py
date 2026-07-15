"""GDS (PageRank/KNN/community detection) was removed in the Neo4j -> FalkorDB migration.

FalkorDB does not ship Neo4j's GDS library. The original use case (surfacing
"important" contacts and topic clusters) should re-emerge as agent-driven
scoring (CLAUDE.md: every intelligent decision is made by an LLM agent, not by
hardcoded rules). Until that's wired, run_gds_for_student is a no-op.

The public API surface is preserved (only `run_gds_for_student` is imported
externally) so callers in worker.py / router.py continue to compile and run.
"""

import logging

logger = logging.getLogger(__name__)


def run_gds_for_student(student_email: str) -> dict:
    """No-op stub. GDS was Neo4j-only; agent-driven scoring will replace it."""
    logger.debug(f"gds noop for {student_email}")
    return {
        "pagerank": {"skipped": True, "reason": "gds-removed-in-falkordb-migration"},
        "knn": {"skipped": True, "reason": "gds-removed-in-falkordb-migration"},
        "communities": {"skipped": True, "reason": "gds-removed-in-falkordb-migration"},
    }
