"""Re-fire Qwen extraction for LMSResources that previously failed.

These resources already have chunks (raw text was downloaded + parsed
successfully). The Qwen pass — which extracts summary/concepts/objectives —
failed in an earlier run when `enable_thinking:false` wasn't yet wired into
the chat client.  Now that the flag is in place, re-running succeeds.

Usage:
    docker exec pac-student-platform-web-1 python /app/scripts/reprocess_qwen_failures.py
"""

from __future__ import annotations

import asyncio
import sys

sys.path.insert(0, "/app")
from app.neo4j_driver import get_neo4j
from app.sync.material_extractor import _write_concepts
from app.qwen import understand_material, QwenError

EMAIL = "joel.bertram@spartans.ut.edu"


def _list_targets() -> list[dict]:
    driver = get_neo4j()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (r:LMSResource {student_email: $e})
            WHERE r.process_error IS NOT NULL
              AND r.process_error STARTS WITH 'qwen_failed'
              AND EXISTS { MATCH (r)-[:HAS_CHUNK]->() }
            OPTIONAL MATCH (c:LMSCourse)-[:HAS_RESOURCE]->(r)
            WITH r, c LIMIT 1000
            MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
            WITH r, c, ch ORDER BY ch.position
            RETURN r.resource_id AS id, r.title AS title,
                   r.resource_type AS type,
                   c.title AS course_title, c.lms_id AS course_lms_id,
                   collect(ch.text) AS chunks
            """,
            e=EMAIL,
        ).data()
    return rows


async def main() -> None:
    targets = _list_targets()
    print(f"[reprocess] {len(targets)} resources to redo Qwen on")
    if not targets:
        return
    ok, fail = 0, 0
    for i, m in enumerate(targets, 1):
        title = (m["title"] or "")[:55]
        text = "\n\n".join(m["chunks"])
        print(f"  [{i:>3}/{len(targets)}] {title:<55} ({len(text)} chars)", flush=True)
        try:
            bundle = await understand_material(
                course_title=m["course_title"] or "",
                material_title=m["title"] or "",
                content=text,
            )
        except QwenError as e:
            print(f"      qwen_failed: {str(e)[:100]}")
            fail += 1
            continue
        # Clear the old error and write the new concepts
        driver = get_neo4j()
        with driver.session() as s:
            s.run(
                """
                MATCH (r:LMSResource {student_email: $e, resource_id: $id})
                SET r.process_error = NULL
                """,
                e=EMAIL, id=m["id"],
            )
        _write_concepts(
            course_lms_id=m["course_lms_id"] or "",
            material_id=m["id"],
            student_email=EMAIL,
            summary=bundle.get("summary") or "",
            concepts=bundle.get("concepts") or [],
            prerequisites=bundle.get("prerequisites") or [],
            learning_objectives=bundle.get("learning_objectives") or [],
            material_kind=bundle.get("material_kind") or "other",
        )
        ok += 1
        print(f"      ok  concepts={len(bundle.get('concepts') or [])}  kind={bundle.get('material_kind')}")
    print(f"\n=== TOTALS ===  ok={ok}  fail={fail}")


if __name__ == "__main__":
    asyncio.run(main())
