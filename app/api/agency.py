"""Student agency — OECD Learning Compass 2030, Phase 3.

Lets the student set their own learning direction:
  - up to 3 :LearningGoal nodes (semester intentions)
  - 1 :StudentValue node (the "why" — what matters to them)

These become the north star the Coach + Dio reference back to in every
drilldown, briefing, and chat.  Stored as nodes (not properties) so we
can later draw (:LearningGoal)-[:ALIGNS_WITH]->(:Concept) edges and
measure how a student's actual coursework aligns with their stated aims.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

router = APIRouter()


def _student_email(request: Request) -> str:
    return get_session_email(request)


class GoalsBody(BaseModel):
    goals: list[str]  # 1-3 strings, ≤ 200 chars each

class ValueBody(BaseModel):
    value: str  # ≤ 200 chars


@router.get("/agency/state")
async def agency_state(request: Request):
    """Read the student's current goals + value.  Returns empty arrays/null
    if the student hasn't onboarded yet.
    """
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    graph = get_student_graph(email)
    goals = rows_to_dicts(graph.query("""
        MATCH (g:LearningGoal {student_email: $email})
        RETURN g.id AS id, g.position AS position, g.text AS text,
               g.created_at AS created_at, g.updated_at AS updated_at
        ORDER BY g.position ASC
        """, {"email": email}))
    value = first_dict(graph.query("""
        MATCH (v:StudentValue {student_email: $email})
        RETURN v.text AS text, v.updated_at AS updated_at
        LIMIT 1
        """, {"email": email}))

    return {
        "goals": [dict(zip(['id', 'position', 'text', 'created_at', 'updated_at'], g)) for g in goals],
        "value": value if value else None,
        "is_onboarded": bool(goals) or bool(value),
    }


@router.post("/agency/goals")
async def save_goals(body: GoalsBody, request: Request, background_tasks: BackgroundTasks):
    """Replace the student's learning goals (1-3).  Empty strings are
    dropped.  Position is the order in the input list."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    cleaned = [g.strip()[:200] for g in (body.goals or []) if g and g.strip()]
    if not cleaned:
        raise HTTPException(400, "Provide at least one goal")
    if len(cleaned) > 3:
        cleaned = cleaned[:3]

    now = datetime.now(timezone.utc).isoformat()
    graph = get_student_graph(email)
    # Wipe existing goals so a save is a full replace.
    graph.query("MATCH (g:LearningGoal {student_email: $email}) DETACH DELETE g", {"email": email})
    for i, text in enumerate(cleaned, 1):
        goal_id = f"{email}:goal:{i}:{int(datetime.now(timezone.utc).timestamp())}"
        graph.query("""
            CREATE (g:LearningGoal {
                id: $id, student_email: $email,
                position: $position, text: $text,
                created_at: $now, updated_at: $now
            })
            """, {"id": goal_id, "email": email, "position": i, "text": text, "now": now})

    # Kick off Qwen-driven alignment in the background so the save stays fast.
    # The frontend polls /agency/alignment to render the chips when ready.
    background_tasks.add_task(_align_goals_to_graph, email)

    return {"ok": True, "saved": len(cleaned), "alignment": "pending"}


@router.post("/agency/realign")
async def realign(request: Request):
    """Manually re-run Qwen alignment of goals → concepts/skills.  Useful
    when new coursework lands after the goals were set."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    out = await _align_goals_to_graph(email)
    return {"ok": True, **out}


@router.get("/agency/alignment")
async def agency_alignment(request: Request):
    """Read each goal's :ALIGNS_WITH edges, grouped by goal.  Frontend
    uses this to render '→ N concepts · M skills' chips and the
    click-through evidence list."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    graph = get_student_graph(email)
    rows = rows_to_dicts(graph.query("""
        MATCH (g:LearningGoal {student_email: $email})
        OPTIONAL MATCH (g)-[r:ALIGNS_WITH]->(t)
        RETURN g.id AS goal_id, g.position AS position, g.text AS text,
               collect({
                   kind: head(labels(t)),
                   name: t.name,
                   confidence: r.confidence,
                   why: r.why
               }) AS aligned
        ORDER BY g.position ASC
        """, {"email": email}))

    goals_out = []
    for row in rows:
        aligned = [a for a in row["aligned"] if a.get("name")]
        concepts = sorted(
            [a for a in aligned if a["kind"] == "Concept"],
            key=lambda a: a.get("confidence") or 0, reverse=True,
        )
        skills = sorted(
            [a for a in aligned if a["kind"] == "Skill"],
            key=lambda a: a.get("confidence") or 0, reverse=True,
        )
        goals_out.append({
            "goal_id": row["goal_id"],
            "position": row["position"],
            "text": row["text"],
            "concepts": concepts,
            "skills": skills,
            "concept_count": len(concepts),
            "skill_count": len(skills),
        })

    return {"goals": goals_out}


async def _align_goals_to_graph(email: str) -> dict:
    """For each :LearningGoal the student has set, ask Qwen which Concepts
    + Skills in their existing graph most genuinely align — i.e. doing the
    coursework around these would actually serve the stated goal.

    Writes (:LearningGoal)-[:ALIGNS_WITH]->(:Concept|:Skill) edges with a
    confidence score in [0..1].  Idempotent: deletes prior ALIGNS_WITH
    edges from the goal before re-creating.

    Called automatically after save_goals().  Safe to call repeatedly.
    """
    from app.qwen import chat_json as qwen_chat_json, QwenError

    graph = get_student_graph(email)
    goals = rows_to_dicts(graph.query("MATCH (g:LearningGoal {student_email: $e}) "
        "RETURN g.id AS id, g.position AS position, g.text AS text "
        "ORDER BY g.position", {"e": email}))
    if not goals:
        return {"goals_aligned": 0, "edges": 0}

    # Pull the catalog of student-specific concepts (from coursework) and
    # OECD skills.  Limited to top-N concepts by mentions to keep the
    # prompt reasonable.
    concepts = rows_to_dicts(graph.query("""
        MATCH (g:Concept {student_email: $e})
        RETURN g.name AS name, coalesce(g.mention_count, 0) AS n
        ORDER BY n DESC LIMIT 50
        """, {"e": email}))
    skills = rows_to_dicts(graph.query("MATCH (sk:Skill {student_email: $e}) "
        "RETURN sk.name AS name, sk.category AS category, sk.description AS description", {"e": email}))

    if not concepts and not skills:
        return {"goals_aligned": 0, "edges": 0}

    concepts_block = "\n".join(f"- {c['name']}" for c in concepts) or "(none)"
    skills_block = "\n".join(
        f"- {sk['name']} ({sk['category']}): {sk['description']}"
        for sk in skills
    ) or "(none)"

    edges_total = 0
    aligned = 0
    valid_concept_names = {c["name"] for c in concepts}
    valid_skill_names = {sk["name"] for sk in skills}

    for goal in goals:
        system = (
            "You map a student's stated learning goal to the most aligned "
            "Concepts and Skills from their existing coursework graph.  "
            "Output strict JSON.  Only use names from the provided lists — "
            "never invent.  No reasoning, no preamble."
        )
        user = (
            f"Student goal: \"{goal['text']}\"\n"
            f"\nAvailable concepts (from their actual coursework):\n{concepts_block}\n"
            f"\nAvailable skills (OECD catalog, tagged on their assignments):\n{skills_block}\n"
            f"\nReturn JSON:\n"
            f"{{\n"
            f"  \"concepts\": [{{\"name\": \"...\", \"confidence\": 0.0-1.0, \"why\": \"≤80 chars\"}}],\n"
            f"  \"skills\":   [{{\"name\": \"...\", \"confidence\": 0.0-1.0, \"why\": \"≤80 chars\"}}]\n"
            f"}}\n"
            f"Pick 3-7 concepts and 2-5 skills that most genuinely advance this goal.  "
            f"Confidence reflects how directly studying that item would serve the goal."
        )
        try:
            bundle = await qwen_chat_json(
                [{"role": "system", "content": system},
                 {"role": "user", "content": user}],
                max_tokens=900, temperature=0.2,
            )
        except QwenError:
            continue
        if not isinstance(bundle, dict):
            continue

        # Filter and write edges in one transaction per goal.
        graph.query("MATCH (g:LearningGoal {id: $id})-[r:ALIGNS_WITH]->() DELETE r", {"id": goal["id"]})
        for item in (bundle.get("concepts") or []):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if name not in valid_concept_names:
                continue
            conf = float(item.get("confidence") or 0)
            why = str(item.get("why") or "").strip()[:200]
            graph.query("""
                MATCH (g:LearningGoal {id: $gid})
                MATCH (c:Concept {student_email: $email, name: $name})
                MERGE (g)-[r:ALIGNS_WITH]->(c)
                SET r.confidence = $conf, r.why = $why
                """, {"gid": goal["id"], "email": email, "name": name, "conf": conf, "why": why})
            edges_total += 1
        for item in (bundle.get("skills") or []):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if name not in valid_skill_names:
                continue
            conf = float(item.get("confidence") or 0)
            why = str(item.get("why") or "").strip()[:200]
            graph.query("""
                MATCH (g:LearningGoal {id: $gid})
                MATCH (sk:Skill {student_email: $email, name: $name})
                MERGE (g)-[r:ALIGNS_WITH]->(sk)
                SET r.confidence = $conf, r.why = $why
                """, {"gid": goal["id"], "email": email, "name": name, "conf": conf, "why": why})
            edges_total += 1
        aligned += 1

    return {"goals_aligned": aligned, "edges": edges_total}


@router.post("/agency/value")
async def save_value(body: ValueBody, request: Request):
    """Set the student's value statement (one short string)."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    text = (body.value or "").strip()[:200]
    if not text:
        raise HTTPException(400, "Empty value")

    now = datetime.now(timezone.utc).isoformat()
    graph = get_student_graph(email)
    graph.query("""
        MERGE (v:StudentValue {student_email: $email})
        ON CREATE SET v.created_at = $now
        SET v.text = $text, v.updated_at = $now
        """, {"email": email, "text": text, "now": now})
    return {"ok": True}