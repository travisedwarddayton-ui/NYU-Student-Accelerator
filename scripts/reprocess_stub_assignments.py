"""Reprocess assignments whose LMS descriptions were too short (quizzes,
exams with stub bodies).  Uses Qwen with title + course concept context
to synthesize a plausible understanding so 100% of assignments become
RAG-able.

Idempotent — only touches assignments where `process_error` starts with
`empty_or_too_short` AND `summary` is null.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone

sys.path.insert(0, "/app")
from app.neo4j_driver import get_neo4j
from app.qwen import infer_assignment_from_context, QwenError

EMAIL = "joel.bertram@spartans.ut.edu"


def _list_stubs() -> list[dict]:
    driver = get_neo4j()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (course:LMSCourse {student_email: $e})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.process_error IS NOT NULL
              AND a.process_error STARTS WITH 'empty_or_too_short'
              AND (a.summary IS NULL OR a.summary = '')
            RETURN a.lms_id AS lms_id, a.title AS title,
                   a.points AS points, a.due_date AS due,
                   course.lms_id AS course_lms_id,
                   course.title AS course_title
            ORDER BY a.title
            """,
            e=EMAIL,
        ).data()
    return rows


def _course_concepts(course_lms_id: str) -> list[dict]:
    driver = get_neo4j()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (c:LMSCourse {student_email: $e, lms_id: $cid})-[:COVERS]->(k:LMSConcept)
            RETURN k.name AS name, k.description AS description,
                   k.mention_count AS mentions
            ORDER BY k.mention_count DESC
            LIMIT 40
            """,
            e=EMAIL, cid=course_lms_id,
        ).data()
    return rows


def _write_inferred(*, lms_id: str, course_lms_id: str, bundle: dict) -> None:
    driver = get_neo4j()
    now = datetime.now(timezone.utc).isoformat()
    summary = bundle.get("summary") or ""
    concepts = bundle.get("concepts") or []
    prereq = bundle.get("prerequisites") or []
    los = bundle.get("learning_objectives") or []
    kind = bundle.get("material_kind") or "assignment"

    with driver.session() as s:
        # 1. Stamp the assignment with its synthesized understanding.
        s.run(
            """
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})
            SET a.summary = $summary,
                a.material_kind = $kind,
                a.prerequisites = $prereq,
                a.learning_objectives = $los,
                a.processed_at = $now,
                a.synthesized = true,
                a.process_error = null
            """,
            e=EMAIL, lid=lms_id,
            summary=summary, kind=kind, prereq=prereq, los=los, now=now,
        )

        # 2. Wire concept edges (course-scoped LMSConcept + global Concept).
        for c in concepts:
            name = (c.get("name") or "").strip()
            if not name:
                continue
            s.run(
                """
                MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})
                MATCH (course:LMSCourse {student_email: $e, lms_id: $cid})
                MERGE (k:LMSConcept {
                    student_email: $e,
                    course_lms_id: $cid,
                    name_key: toLower($name)
                })
                ON CREATE SET k.name = $name, k.description = $description,
                              k.created_at = $now, k.mention_count = 0
                ON MATCH  SET k.description = coalesce(k.description, $description)
                SET k.mention_count = k.mention_count + 1,
                    k.last_seen_at = $now
                MERGE (g:Concept {
                    student_email: $e,
                    name_key: toLower($name)
                })
                ON CREATE SET g.name = $name, g.created_at = $now,
                              g.course_count = 0, g.mention_count = 0
                SET g.last_seen_at = $now,
                    g.mention_count = g.mention_count + 1
                MERGE (course)-[:COVERS]->(k)
                MERGE (k)-[:CANONICALIZES_AS]->(g)
                MERGE (a)-[:MENTIONS]->(k)
                MERGE (a)-[:MENTIONS_CONCEPT]->(g)
                WITH g
                OPTIONAL MATCH (c2:LMSCourse {student_email: $e})-[:COVERS]->(:LMSConcept)-[:CANONICALIZES_AS]->(g)
                WITH g, count(DISTINCT c2) AS cc
                SET g.course_count = cc
                """,
                e=EMAIL, lid=lms_id, cid=course_lms_id,
                name=name, description=c.get("description") or "", now=now,
            )


async def run() -> None:
    stubs = _list_stubs()
    print(f"[stubs] {len(stubs)} assignments to synthesize")
    if not stubs:
        return
    by_course: dict[str, list[dict]] = {}
    for x in stubs:
        by_course.setdefault(x["course_lms_id"], []).append(x)

    for cid, items in by_course.items():
        concepts = _course_concepts(cid)
        print(f"[course {cid}] {len(items)} stubs, {len(concepts)} concepts available")
        for x in items:
            try:
                bundle = await infer_assignment_from_context(
                    course_title=x["course_title"],
                    material_title=x["title"],
                    points=x.get("points"),
                    due=x.get("due"),
                    course_concepts=concepts,
                )
            except QwenError as e:
                print(f"  [qwen-fail] {x['title']}: {e}")
                continue
            n = len(bundle.get("concepts") or [])
            _write_inferred(lms_id=x["lms_id"], course_lms_id=cid, bundle=bundle)
            print(f"  [ok] {x['title'][:50]:50s}  concepts={n}  kind={bundle.get('material_kind')}")


if __name__ == "__main__":
    asyncio.run(run())
