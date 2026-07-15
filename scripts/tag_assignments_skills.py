"""Tag every LMSAssignment with the Skills it exercises.

For each assignment, Qwen receives:
  - assignment title + summary + (when present) the student's anticipation/reflection
  - the canonical OECD skill list with descriptions

It picks 2-5 skills the assignment genuinely develops and returns
{skills: [{name, evidence}]}.  We then MERGE
  (assignment)-[:EXERCISES {evidence, source, tagged_at}]->(skill)

Idempotent: skips assignments whose `skills_tagged_at` is newer than the
assignment's own `processed_at`.

Usage:
    docker exec pac-student-platform-web-1 python /app/scripts/tag_assignments_skills.py
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone

sys.path.insert(0, "/app")
from app.neo4j_driver import get_neo4j
from app.qwen import chat_json as qwen_chat_json, QwenError

EMAIL = "joel.bertram@spartans.ut.edu"


def _list_skills() -> list[dict]:
    driver = get_neo4j()
    with driver.session() as s:
        rows = list(s.run(
            """
            MATCH (sk:Skill {student_email: $e})
            RETURN sk.name AS name, sk.description AS description, sk.category AS category
            ORDER BY sk.category, sk.name
            """,
            e=EMAIL,
        ))
    return [dict(r) for r in rows]


def _list_assignments_to_tag() -> list[dict]:
    driver = get_neo4j()
    with driver.session() as s:
        rows = list(s.run(
            """
            MATCH (a:LMSAssignment {student_email: $e})
            WHERE a.summary IS NOT NULL AND a.summary <> ''
              AND (a.skills_tagged_at IS NULL
                   OR (a.processed_at IS NOT NULL AND a.skills_tagged_at < a.processed_at))
            RETURN a.lms_id AS lms_id, a.title AS title, a.summary AS summary,
                   a.material_kind AS kind,
                   coalesce(a.aar_anticipation, '') AS aar_anticipation,
                   coalesce(a.aar_reflection, '') AS aar_reflection,
                   coalesce(a.learning_objectives, []) AS objectives
            """,
            e=EMAIL,
        ))
    return [dict(r) for r in rows]


async def _tag_one(asg: dict, skill_catalog: list[dict]) -> list[dict]:
    """Ask Qwen which skills the assignment exercises.  Returns a list of
    {name, evidence} dicts where `name` matches a skill in the catalog."""
    catalog_block = "\n".join(
        f"- {s['name']} ({s['category']}): {s['description']}"
        for s in skill_catalog
    )
    objectives_block = "\n".join(f"- {o}" for o in asg["objectives"][:4]) or "(none recorded)"
    aar_block = ""
    if asg["aar_anticipation"]:
        aar_block += f"\nStudent's stated intention: {asg['aar_anticipation']}"
    if asg["aar_reflection"]:
        aar_block += f"\nStudent's reflection after: {asg['aar_reflection']}"

    system = (
        "You are an academic skills coder.  Given an assignment, identify "
        "2-5 skills from a fixed catalog that the assignment genuinely "
        "exercises — not skills it tangentially touches.  Output strict "
        "JSON.  No reasoning, no preamble, no code fences."
    )
    user = (
        f"Assignment title: {asg['title']}\n"
        f"Type: {asg['kind'] or 'assignment'}\n"
        f"\nDescription / summary:\n{asg['summary']}\n"
        f"\nLearning objectives:\n{objectives_block}\n"
        f"{aar_block}\n"
        f"\nAvailable skill catalog (use ONLY these exact names):\n{catalog_block}\n"
        f"\nReturn JSON: {{\"skills\": [{{\"name\": \"...\", \"evidence\": \"one phrase ≤ 80 chars on HOW the assignment develops this skill\"}}]}}"
    )

    try:
        bundle = await qwen_chat_json(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=900, temperature=0.2,
        )
    except QwenError as e:
        print(f"      qwen_failed: {str(e)[:100]}")
        return []

    if not isinstance(bundle, dict):
        return []
    valid_names = {s["name"] for s in skill_catalog}
    out: list[dict] = []
    for item in (bundle.get("skills") or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        evidence = str(item.get("evidence") or "").strip()
        if name in valid_names and name not in {o["name"] for o in out}:
            out.append({"name": name, "evidence": evidence})
        if len(out) >= 5:
            break
    return out


def _write_tags(lms_id: str, tags: list[dict]) -> None:
    driver = get_neo4j()
    now = datetime.now(timezone.utc).isoformat()
    with driver.session() as s:
        # Mark the assignment as tagged regardless of whether we found skills.
        s.run(
            """
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})
            SET a.skills_tagged_at = $now
            """,
            e=EMAIL, lid=lms_id, now=now,
        )
        # Replace prior tags so re-tagging is idempotent.
        s.run(
            """
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})-[r:EXERCISES]->(:Skill)
            DELETE r
            """,
            e=EMAIL, lid=lms_id,
        )
        for t in tags:
            s.run(
                """
                MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})
                MATCH (sk:Skill {student_email: $e, name: $name})
                MERGE (a)-[r:EXERCISES]->(sk)
                SET r.evidence = $evidence,
                    r.source = 'assignment_summary',
                    r.tagged_at = $now
                WITH sk
                SET sk.evidence_count = coalesce(sk.evidence_count, 0) + 1,
                    sk.last_exercised_at = $now
                """,
                e=EMAIL, lid=lms_id, name=t["name"], evidence=t["evidence"], now=now,
            )


async def main() -> None:
    skill_catalog = _list_skills()
    if not skill_catalog:
        print("[tagger] no Skill nodes found — run seed_skills.py first")
        return
    print(f"[tagger] catalog: {len(skill_catalog)} skills")

    targets = _list_assignments_to_tag()
    print(f"[tagger] {len(targets)} assignments to tag")
    if not targets:
        return

    # Reset evidence_count to 0 so totals are recomputed correctly.
    driver = get_neo4j()
    with driver.session() as s:
        s.run(
            "MATCH (sk:Skill {student_email: $e}) SET sk.evidence_count = 0",
            e=EMAIL,
        )

    ok, failed, no_skills = 0, 0, 0
    for i, asg in enumerate(targets, 1):
        title = (asg["title"] or "")[:55]
        print(f"  [{i:>3}/{len(targets)}] {title}", flush=True)
        try:
            tags = await _tag_one(asg, skill_catalog)
        except Exception as e:
            print(f"      crash: {str(e)[:120]}")
            failed += 1
            continue
        _write_tags(asg["lms_id"], tags)
        if tags:
            ok += 1
            preview = ", ".join(t["name"] for t in tags)
            print(f"      → {preview}")
        else:
            no_skills += 1
            print(f"      → (no skills tagged)")

    print(f"\n=== TOTALS ===  ok={ok}  no_skills={no_skills}  failed={failed}")

    # Show top skills by evidence count
    with driver.session() as s:
        rows = list(s.run(
            """
            MATCH (sk:Skill {student_email: $e})
            WHERE sk.evidence_count > 0
            RETURN sk.name AS name, sk.evidence_count AS n, sk.category AS cat
            ORDER BY n DESC LIMIT 10
            """,
            e=EMAIL,
        ))
    print("\n=== Top skills by evidence ===")
    for r in rows:
        print(f"  [{r['cat']:<15}] {r['name']:<30} {r['n']}")


if __name__ == "__main__":
    asyncio.run(main())
