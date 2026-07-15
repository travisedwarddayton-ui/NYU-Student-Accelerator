"""Study Coach API — graph-aware tutor signals.

DASHBOARD CALLER STATUS — v5: study-coach is no longer a top-level
thread in the v5 dock (its outputs are folded into the today brief
+ per-concept nudges in app/api/concepts.py). Endpoints here remain
LIVE — the study_coach agent, the post-auth sync, and the worker
still hit them. Do not delete. Add per-function `DEPRECATED — no
callers as of YYYY-MM-DD` markers only after grepping the agents
service + workers confirms zero callers.

Surfaces three things to the dashboard + study_coach agent:

  GET /api/coach/weaknesses
      Concepts where the student is graded below threshold (default 75%).
      Joins :LMSAssignment.submission_score → :LMSConcept → :Concept and
      averages percent-correct across every assignment that mentions the
      concept.

  GET /api/coach/concept/{name}
      Full picture of one concept across the student's whole journey:
      every course that covers it, every assignment that mentions it,
      and the student's score on each.

  GET /api/coach/cross-course
      Concepts that appear in 2+ of the student's courses (the "this
      idea is everywhere" hooks the coach uses to draw connections).

Used by the study_coach agent + a "weak spots" panel on the dashboard.
"""

import logging

from fastapi import APIRouter, HTTPException, Request

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)
router = APIRouter()


def _student_email(request: Request) -> str:
    return get_session_email(request)


def _agency_block(email: str) -> str:
    """Return the student's North Star (goals + value) as a prompt block.
    Empty string if the student hasn't onboarded.  Used to ground every
    Coach prompt so suggestions reference the student's own direction."""
    graph = get_student_graph(email)
    goals = rows_to_dicts(graph.query("MATCH (g:LearningGoal {student_email: $e}) "
        "RETURN g.text AS text ORDER BY g.position", {"e": email}))
    value = first_dict(graph.query("MATCH (v:StudentValue {student_email: $e}) RETURN v.text AS text LIMIT 1", {"e": email}))
    if not goals and not value:
        return ""
    parts: list[str] = ["\nThe student's North Star (their stated direction — "
                        "make sure your suggestions ladder up to this):"]
    if value and value["text"]:
        parts.append(f"  Value: \"{value['text']}\"")
    for i, g in enumerate(goals, 1):
        parts.append(f"  Goal {i}: {g['text']}")
    return "\n".join(parts) + "\n"


@router.get("/coach/weaknesses")
async def weaknesses(request: Request, threshold: float = 75.0, limit: int = 15,
                     min_assignments: int = 2, min_points: float = 5.0):
    """Concepts where the student's average grade is < threshold percent.

    Filters applied to keep "weak spot" signals meaningful:
      - Only past-due assignments (future ones can't be a knowledge weakness yet).
      - Only assignments worth at least `min_points` (default 5) — tiny
        2-point "current events" busywork shouldn't drive the dashboard.
      - At least `min_assignments` (default 2) graded assignments must
        mention the concept — single-zero hits are noise, often "didn't do
        the survey" rather than "doesn't understand the material."
    """
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    graph = get_student_graph(email)
    rows = rows_to_dicts(graph.query("""
        MATCH (a:LMSAssignment {student_email: $email})-[:MENTIONS]->
              (lc:LMSConcept)-[:CANONICALIZES_AS]->(g:Concept {student_email: $email})
        WHERE a.submission_score IS NOT NULL
          AND coalesce(a.points_possible, a.points, 0) >= $min_points
          // Only past-due (or undated, which usually means pre-loaded/optional).
          AND (a.due_date IS NULL OR a.due_date <= toString(date()))
        WITH g, a,
             (toFloat(a.submission_score) / toFloat(coalesce(a.points_possible, a.points))) * 100.0 AS pct
        WITH g, count(DISTINCT a) AS asg_count, avg(pct) AS avg_pct,
             collect(DISTINCT {title: a.title, course_lms_id: a.course_lms_id,
                               score: a.submission_score,
                               points: coalesce(a.points_possible, a.points)})[..6] AS samples
        WHERE asg_count >= $min_assignments AND avg_pct < $threshold
        RETURN g.name AS concept,
               round(avg_pct * 10) / 10.0 AS avg_pct,
               asg_count, samples,
               g.course_count AS course_count,
               g.mention_count AS mention_count
        ORDER BY avg_pct ASC, asg_count DESC
        LIMIT $limit
        """, {"email": email, "threshold": float(threshold), "limit": int(limit), "min_assignments": int(min_assignments), "min_points": float(min_points)}))
    return {
        "threshold": threshold,
        "weaknesses": [dict(zip(['concept', 'avg_pct', 'asg_count', 'samples', 'course_count', 'mention_count'], r)) for r in rows],
        "count": len(rows),
    }


@router.get("/coach/concept/{name}")
async def concept_detail(name: str, request: Request):
    """Everything we know about one concept across this student's courses."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    graph = get_student_graph(email)
    rec = first_dict(graph.query("""
        MATCH (g:Concept {student_email: $email, name_key: toLower($name)})
        RETURN g.name AS name, g.mention_count AS mentions,
               g.course_count AS course_count
        """, {"email": email, "name": name}))
    if not rec:
        raise HTTPException(404, f"Concept not found: {name}")

    courses = rows_to_dicts(graph.query("""
        MATCH (g:Concept {student_email: $email, name_key: toLower($name)})
          <-[:CANONICALIZES_AS]-(:LMSConcept)<-[:COVERS]-(c:LMSCourse)
        RETURN DISTINCT c.lms_id AS lms_id, c.title AS title, c.code AS code
        ORDER BY c.title
        """, {"email": email, "name": name}))

    assignments = rows_to_dicts(graph.query("""
        MATCH (a:LMSAssignment {student_email: $email})
          -[:MENTIONS]->(:LMSConcept)
          -[:CANONICALIZES_AS]->(g:Concept {student_email: $email, name_key: toLower($name)})
        OPTIONAL MATCH (course:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT]->(a)
        RETURN DISTINCT a.lms_id AS lms_id, a.title AS title,
               a.due_date AS due_date,
               a.submission_score AS score,
               coalesce(a.points_possible, a.points) AS out_of,
               course.title AS course_title, course.lms_id AS course_lms_id
        ORDER BY a.due_date DESC
        LIMIT 50
        """, {"email": email, "name": name}))

    # Materials: include resource_id so the UI can deep-link into the
    # same inline drawer pattern used by the assignment viewport.
    materials = rows_to_dicts(graph.query("""
        MATCH (m)-[:MENTIONS]->(:LMSConcept)
          -[:CANONICALIZES_AS]->(g:Concept {student_email: $email, name_key: toLower($name)})
        WHERE m:LMSResource OR m:LMSAssignment
        OPTIONAL MATCH (m)-[:HAS_CHUNK]->(ch:LMSChunk)
        WITH m, count(DISTINCT ch) AS chunk_count
        RETURN DISTINCT
               coalesce(m.resource_id, m.lms_id) AS id,
               labels(m)[0] AS node_label,
               m.title AS title,
               m.material_kind AS kind,
               m.summary AS summary,
               chunk_count
        ORDER BY chunk_count DESC, m.title
        LIMIT 25
        """, {"email": email, "name": name}))

    return {
        "concept": rec,
        "courses": [dict(zip(['lms_id', 'title', 'code'], c)) for c in courses],
        "assignments": [dict(zip(['lms_id', 'title', 'due_date', 'score', 'out_of', 'course_title', 'course_lms_id'], a)) for a in assignments],
        "materials": [dict(zip(['id', 'node_label', 'title', 'kind', 'summary', 'chunk_count'], m)) for m in materials],
    }


@router.post("/coach/concept/{name}/study-plan")
async def concept_study_plan(name: str, request: Request):
    """Build a Qwen-generated study plan for a single concept.

    Returns:
      - target_questions: 5 specific questions the student should be able
        to answer to demonstrate mastery.  Click-to-chat from the dashboard.
      - reading: ranked list of materials (resource_id, title, kind, why)
        — same materials as /concept/{name} but each annotated with a
        one-phrase "why this helps" by Qwen.

    Cached on the :Concept node as study_plan_text + study_plan_built_at,
    7-day TTL.
    """
    from datetime import datetime, timedelta, timezone
    import json
    from app.qwen import chat_json as qwen_chat_json, QwenError

    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    graph = get_student_graph(email)
    rec = first_dict(graph.query("""
        MATCH (g:Concept {student_email: $email, name_key: toLower($name)})
        OPTIONAL MATCH (g)<-[:CANONICALIZES_AS]-(lc:LMSConcept)
        WITH g, collect(DISTINCT lc.description)[0..3] AS descriptions
        RETURN g.name AS name,
               g.study_plan_text AS cached,
               g.study_plan_built_at AS built_at,
               descriptions
        """, {"email": email, "name": name}))
    if not rec:
        raise HTTPException(404, f"Concept not found: {name}")

    # Pull the same materials list and a couple of low-scored
    # assignments so Qwen knows what specifically tripped the student up.
    materials = rows_to_dicts(graph.query("""
        MATCH (m)-[:MENTIONS]->(:LMSConcept)
          -[:CANONICALIZES_AS]->(g:Concept {student_email: $email, name_key: toLower($name)})
        WHERE (m:LMSResource OR m:LMSAssignment)
        OPTIONAL MATCH (m)-[:HAS_CHUNK]->(ch:LMSChunk)
        WITH m, count(DISTINCT ch) AS chunk_count
        RETURN DISTINCT
               coalesce(m.resource_id, m.lms_id) AS id,
               labels(m)[0] AS node_label,
               m.title AS title,
               m.material_kind AS kind,
               m.summary AS summary,
               chunk_count
        ORDER BY chunk_count DESC, m.title
        LIMIT 12
        """, {"email": email, "name": name}))

    weak_assignments = rows_to_dicts(graph.query("""
        MATCH (a:LMSAssignment {student_email: $email})
          -[:MENTIONS]->(:LMSConcept)
          -[:CANONICALIZES_AS]->(g:Concept {student_email: $email, name_key: toLower($name)})
        WHERE a.submission_score IS NOT NULL
          AND coalesce(a.points_possible, a.points, 0) > 0
        WITH a, (toFloat(a.submission_score) /
                 toFloat(coalesce(a.points_possible, a.points))) * 100.0 AS pct
        WHERE pct < 75
        RETURN a.title AS title, pct
        ORDER BY pct ASC LIMIT 4
        """, {"email": email, "name": name}))

    # Cache check.
    if rec["cached"] and rec["built_at"]:
        try:
            built = datetime.fromisoformat(rec["built_at"].replace("Z", "+00:00"))
            if datetime.now(timezone.utc) - built < timedelta(days=7):
                cached = json.loads(rec["cached"])
                if isinstance(cached, dict) and cached.get("target_questions"):
                    return {
                        "ok": True, "cached": True,
                        "concept": rec["name"],
                        "target_questions": cached.get("target_questions") or [],
                        "reading": cached.get("reading") or [],
                        "materials": [dict(zip(['id', 'node_label', 'title', 'kind', 'summary', 'chunk_count'], m)) for m in materials],
                    }
        except (ValueError, TypeError, AttributeError):
            pass

    # Compose Qwen prompt.
    description = next((d for d in (rec["descriptions"] or []) if d), "")
    materials_block = "\n".join(
        f"- id={m['id']} | title={m['title']} | kind={m['kind'] or 'material'}"
        + (f" | summary: {(m['summary'] or '')[:140]}" if m["summary"] else "")
        for m in materials[:8]
    ) or "- (no materials linked yet)"
    weak_block = "\n".join(
        f"- {w['title']} ({w['pct']:.0f}%)"
        for w in weak_assignments
    ) or "- (no graded data yet)"

    # Patristic grounding (HARD RULE: the shared corpus is always in context).
    from app.patristics.coach_grounding import patristic_grounding
    pat_block, _pat = await patristic_grounding(rec["name"], k=4)

    system = (
        "You are an academic study coach.  For one specific concept, output "
        "a focused study plan.  Use ONLY the materials and patristic passages "
        "provided — never invent a citation.  Output strict JSON, no prose, no fences."
    )
    user = (
        f"Concept: {rec['name']}\n"
        f"Definition (from course materials): {description or '(none recorded)'}\n"
        f"\nWhere the student has struggled:\n{weak_block}\n"
        f"\nAvailable course materials linked to this concept:\n{materials_block}\n"
        + (f"\n{pat_block}\n" if pat_block else "")
        + f"{_agency_block(email)}"
        f"\nReturn JSON with these keys:\n"
        f"  - target_questions: array of 5 specific questions the student "
        f"should be able to answer to demonstrate mastery.  Sequence them "
        f"from foundational to applied.  Each ≤ 140 chars, ends with '?'.\n"
        f"  - reading: array of objects {{material_id, why}} pointing to "
        f"the 1–4 materials most worth studying.  Use the EXACT id strings.  "
        f"`why` is one short phrase ≤ 80 chars about what to focus on inside "
        f"that material.  Empty array if no materials are useful.\n"
        f"\nReturn ONLY the JSON object."
    )

    try:
        bundle = await qwen_chat_json(
            [{"role": "system", "content": system},
             {"role": "user", "content": user}],
            max_tokens=1200, temperature=0.3,
        )
    except QwenError as e:
        raise HTTPException(503, f"Qwen unavailable: {e}")

    if not isinstance(bundle, dict):
        bundle = {}
    target_questions = [str(q).strip() for q in (bundle.get("target_questions") or []) if str(q).strip()][:8]
    valid_ids = {m["id"] for m in materials if m.get("id")}
    reading_raw = bundle.get("reading") or []
    reading: list[dict] = []
    for item in reading_raw:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("material_id") or "").strip()
        why = str(item.get("why") or "").strip()
        if mid and mid in valid_ids:
            reading.append({"material_id": mid, "why": why})

    # Defensive fallback — at least show *something* if Qwen returned junk.
    if not target_questions:
        target_questions = [
            f"In your own words, what does '{rec['name']}' mean?",
            f"Where in your courses does '{rec['name']}' appear?",
            f"Walk through one worked example involving '{rec['name']}'.",
            f"What's the single most common mistake students make with '{rec['name']}'?",
            f"How would you teach '{rec['name']}' to a classmate in two minutes?",
        ]

    blob = json.dumps({"target_questions": target_questions, "reading": reading})
    graph.query("""
        MATCH (g:Concept {student_email: $email, name_key: toLower($name)})
        SET g.study_plan_text = $blob,
            g.study_plan_built_at = $now
        """, {"email": email, "name": name, "blob": blob, "now": datetime.now(timezone.utc).isoformat()})

    return {
        "ok": True, "cached": False,
        "concept": rec["name"],
        "target_questions": target_questions,
        "reading": reading,
        "materials": [dict(zip(['id', 'node_label', 'title', 'kind', 'summary', 'chunk_count'], m)) for m in materials],
    }


@router.get("/coach/cross-course")
async def cross_course(request: Request, min_courses: int = 2, limit: int = 25):
    """Concepts that appear in min_courses+ of the student's courses —
    the "this idea spans your whole semester" connections the coach draws."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")

    graph = get_student_graph(email)
    rows = rows_to_dicts(graph.query("""
        MATCH (g:Concept {student_email: $email})
        WHERE g.course_count >= $min_courses
        OPTIONAL MATCH (course:LMSCourse {student_email: $email})
          -[:COVERS]->(:LMSConcept)-[:CANONICALIZES_AS]->(g)
        WITH g, collect(DISTINCT course.title) AS courses
        RETURN g.name AS concept, g.course_count AS course_count,
               g.mention_count AS mentions, courses
        ORDER BY g.course_count DESC, g.mention_count DESC
        LIMIT $limit
        """, {"email": email, "min_courses": int(min_courses), "limit": int(limit)}))
    return {
        "min_courses": min_courses,
        "concepts": [dict(zip(['concept', 'course_count', 'mentions', 'courses'], r)) for r in rows],
        "count": len(rows),
    }


@router.post("/coach/sync-grades")
async def trigger_grade_sync(request: Request):
    """Pull fresh grades for the current student from Canvas."""
    from app.sync.grade_sync import sync_student_grades
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return await sync_student_grades(email)


from pydantic import BaseModel as _BaseModel


class _DiagramBody(_BaseModel):
    text: str
    title: str | None = None
    mobile: bool = False


@router.post("/coach/diagram")
async def coach_diagram(body: _DiagramBody, request: Request):
    """Parameterised concept-diagram service — turn any grounded explanation into a mind
    map. ``mobile`` selects the portrait (tall/narrow) variant. Shared by the Coach and
    the document reader. Fails open (ok:false)."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    text = (body.text or "").strip()
    if not text:
        return {"ok": False}
    from app.grounding.diagram import concept_diagram
    return await concept_diagram(text, title=(body.title or "Concept")[:80],
                                 mobile=bool(body.mobile))


@router.get("/coach/topics")
async def coach_topics(request: Request, q: str = "", limit: int = 8):
    """Autocomplete for the "What do you want to learn?" box — the student's own
    concept topics. Prefix matches rank first, then by how much the concept recurs.
    Empty q returns their most-covered topics as default suggestions."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    graph = get_student_graph(email)
    ql = (q or "").strip().lower()
    lim = max(1, min(int(limit), 20))
    if ql:
        rows = rows_to_dicts(graph.query("""
            MATCH (g:Concept {student_email: $email})
            WHERE g.name_key CONTAINS $q
            RETURN g.name AS name,
                   coalesce(g.course_count, 0) AS courses,
                   coalesce(g.mention_count, 0) AS mentions,
                   (CASE WHEN g.name_key STARTS WITH $q THEN 0 ELSE 1 END) AS rank
            ORDER BY rank ASC, mentions DESC, courses DESC
            LIMIT $lim
            """, {"email": email, "q": ql, "lim": lim}))
    else:
        rows = rows_to_dicts(graph.query("""
            MATCH (g:Concept {student_email: $email})
            RETURN g.name AS name,
                   coalesce(g.course_count, 0) AS courses,
                   coalesce(g.mention_count, 0) AS mentions
            ORDER BY mentions DESC, courses DESC
            LIMIT $lim
            """, {"email": email, "lim": lim}))
    topics = [{"name": r["name"], "courses": r.get("courses", 0),
               "mentions": r.get("mentions", 0)} for r in rows if r.get("name")]
    return {"topics": topics}


class _ConceptChatBody(_BaseModel):
    question: str
    history: list[dict] | None = None
    top_k: int = 6


@router.post("/coach/concept/{name}/chat")
async def concept_chat(name: str, body: _ConceptChatBody, request: Request):
    """RAG-grounded chat about one concept.

    Pulls every :LMSChunk attached to materials/assignments that MENTION
    the concept, scores by cosine against the question's Jina embedding,
    and grounds Qwen on the top-K passages.  Returns the answer + the
    citations used so the UI can show "where this came from".
    """
    import httpx
    from app.qwen import chat_json as qwen_chat_json, QwenError
    from app.api.lms import _embed_question, _cosine

    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    question = (body.question or "").strip()
    if not question:
        raise HTTPException(400, "Empty question")

    graph = get_student_graph(email)
    concept = first_dict(graph.query("""
        MATCH (g:Concept {student_email: $email, name_key: toLower($name)})
        OPTIONAL MATCH (g)<-[:CANONICALIZES_AS]-(lc:LMSConcept)
        RETURN g.name AS name,
               collect(DISTINCT lc.description)[0..3] AS descriptions
        """, {"email": email, "name": name}))
    if not concept:
        raise HTTPException(404, f"Concept not found: {name}")

    # Pull every chunk from materials/assignments tagged with this concept.
    chunks = rows_to_dicts(graph.query("""
        MATCH (m)-[:MENTIONS]->(:LMSConcept)
          -[:CANONICALIZES_AS]->(g:Concept {student_email: $email, name_key: toLower($name)})
        WHERE m:LMSResource OR m:LMSAssignment
        MATCH (m)-[:HAS_CHUNK]->(c:LMSChunk)
        RETURN DISTINCT c.id AS id, c.text AS text,
               coalesce(m.title, m.name) AS material_title,
               labels(m)[0] AS source
        LIMIT 200
        """, {"email": email, "name": name}))

    # ── Student-material grounding (lexical) ──────────────────────────────────
    # Lexical over the concept's own chunks. We do NOT call the legacy :8089
    # query-embedder (retired; a dead connection hangs the full 30s httpx
    # timeout) nor pull 4096-d vectors. Real semantic is a future gpu-swap task
    # on the 8B/4096-d embedder — see the note in /coach/chat.
    student_citations: list[dict] = []
    student_context = ""
    grounding_mode = "lexical"
    if chunks:
        import re as _re
        terms = _re.findall(r"[a-z]{3,}", question.lower())
        scored = [
            {**dict(c),
             "score": float(sum((c.get("text") or "").lower().count(t) for t in terms))}
            for c in chunks
        ]
        scored.sort(key=lambda x: x["score"], reverse=True)
        top = scored[: int(body.top_k)]
        student_citations = [
            {
                "chunk_id": t["id"],
                "material_title": t["material_title"],
                "source": t["source"],
                "score": round(t["score"], 4),
                "preview": (t["text"] or "")[:200],
            }
            for t in top
        ]
        student_context = "\n\n".join(
            f"[Source: {t['material_title']}]\n{t['text']}"
            for t in top
        )

    # ── Patristic grounding (HARD RULE: the Fathers are always in context) ────
    from app.patristics.coach_grounding import (
        patristic_grounding, patristic_citations, judge_faithfulness,
    )
    pat_block, pat_passages = await patristic_grounding(question, k=4)
    pat_cites = patristic_citations(pat_passages)

    # ── Real abstention (N12) — no "explain from first principles" ────────────
    # If neither the student's own materials nor the shared corpus surface
    # anything for this question, we say so honestly instead of inventing.
    if not student_context and not pat_block:
        return {
            "ok": True,
            "answer": (
                f"I don't have any indexed material for “{concept['name']}” that "
                f"speaks to this question yet. Once the course readings for this "
                f"concept are processed I can ground an answer in them — for now "
                f"I'd rather not guess."
            ),
            "citations": [],
            "concept": concept["name"],
            "grounded": False,
            "abstained": True,
            "faithfulness": {"verdict": "abstained", "unsupported": []},
        }

    context_blocks = "\n\n".join(b for b in (student_context, pat_block) if b)
    citations = student_citations + pat_cites

    system = (
        "You are a study coach helping a college student master one specific "
        "concept.  Use ONLY the retrieved context below — course materials and "
        "the shared patristic passages.  NEVER invent a fact, quotation, Father, "
        "or citation not present in the context.  Be pedagogical: explain the "
        "underlying idea, then give a concrete example.  When you cite, name the "
        "source by its title/label exactly as shown.  If the context only "
        "partially covers the question, answer what it supports and say plainly "
        "what remains unanswered and what to read.\n\n"
        "Output ONLY a JSON object with key \"answer\" (string).  No reasoning, "
        "no preamble, no code fences."
    )

    try:
        from app.grounding.performance import performance_block
        PERF = await performance_block(email)
    except Exception:
        PERF = ""

    def _build_messages(extra: str = "") -> list[dict]:
        user_payload = (
            f"Concept: {concept['name']}\n\n"
            f"Retrieved context:\n---\n{context_blocks}\n---\n"
            f"{_agency_block(email)}"
            f"{PERF}\n"
            f"Student question: {question}\n"
            f"{extra}\n"
            f"Respond with ONLY a JSON object: {{\"answer\": \"...\"}}"
        )
        msgs = [{"role": "system", "content": system}]
        for h in (body.history or [])[-6:]:
            if h.get("role") in ("user", "assistant") and h.get("content"):
                msgs.append({"role": h["role"], "content": h["content"]})
        msgs.append({"role": "user", "content": user_payload})
        return msgs

    async def _generate(extra: str = "") -> str:
        try:
            bundle = await qwen_chat_json(_build_messages(extra), max_tokens=1500, temperature=0.3)
        except QwenError as e:
            raise HTTPException(503, f"Qwen unavailable: {e}")
        return ((bundle.get("answer") if isinstance(bundle, dict) else "") or "").strip()

    # ── Generate → faithfulness gate (N9) → one stricter retry → downgrade ────
    answer = await _generate()
    verdict = await judge_faithfulness(answer, context_blocks + "\n" + PERF)

    if verdict["verdict"] == "unfaithful":
        drop = "; ".join(verdict["unsupported"]) or "any claim not directly supported by the context"
        answer = await _generate(
            f"\nYour previous draft asserted claims the context does not support "
            f"({drop}). Rewrite grounding EVERY claim strictly in the context; "
            f"drop or explicitly flag anything you cannot support."
        )
        verdict = await judge_faithfulness(answer, context_blocks + "\n" + PERF)

    if verdict["verdict"] == "unfaithful":
        # Downgrade, never commit unsupported prose. Hand back what we *can*
        # ground: the sources, and an honest note.
        answer = (
            f"I can point you to the material on “{concept['name']}”, but I "
            f"couldn't ground a full answer to this specific question without "
            f"overstating what the sources say. See the cited passages below and "
            f"tell me which part you'd like to go into."
        )

    return {
        "ok": True,
        "answer": answer,
        "citations": citations,
        "concept": concept["name"],
        "grounded": True,
        "abstained": False,
        "grounding": grounding_mode if student_context else "patristic-only",
        "faithfulness": {"verdict": verdict["verdict"], "unsupported": verdict["unsupported"]},
    }


class _CoachChatBody(_BaseModel):
    question: str
    history: list[dict] | None = None
    top_k: int = 8


@router.post("/coach/chat")
async def coach_chat(body: _CoachChatBody, request: Request):
    """Concept-agnostic study-coach chat — the PRIMARY Coach surface.

    A single GPT-style chat window: the student asks anything, and the Coach
    LangGraph (app.grounding.coach_graph) grounds the answer across the student's
    ACTIVE sources only — their course materials plus whichever reference corpora
    they've enabled via the source checkboxes (GET/PUT /coach/config). A student
    who unchecks the Eastern Fathers gets no Orthodox grounding or citations.

    Discipline lives in the graph: source-scoped retrieval, real abstention when
    nothing grounds, an LLM-judge faithfulness gate with one stricter retry then
    downgrade-never-commit, and per-source citations. The per-concept endpoints
    remain for deep-dives built on top of this.
    """
    from app.grounding.coach_graph import run_coach

    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    question = (body.question or "").strip()
    if not question:
        raise HTTPException(400, "Empty question")

    return await run_coach(email, question, history=body.history, top_k=int(body.top_k))


class _CoachConfigBody(_BaseModel):
    enabled: list[str]


@router.get("/coach/config")
async def coach_config(request: Request):
    """The source checkboxes for this student: every source their institution
    makes available, with current checked/locked state + the resolved institution."""
    from app.grounding.institution import coach_config_view
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return await coach_config_view(email)


@router.put("/coach/config")
async def set_coach_config(body: _CoachConfigBody, request: Request):
    """Persist the student's source selection. Only institution-available keys are
    stored; locked sources (their own coursework) are always forced on."""
    from app.grounding.institution import set_student_enabled_sources, coach_config_view
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    await set_student_enabled_sources(email, body.enabled or [])
    return await coach_config_view(email)


class _FeedbackBody(_BaseModel):
    qa_id: str | None = None
    rating: str          # 'up' | 'down'


@router.post("/coach/feedback")
async def coach_feedback(body: _FeedbackBody, request: Request):
    """Record a 👍/👎 on a Coach answer. A 👎 marks the cached Q/A so the next ask
    regenerates instead of serving the disliked answer; every event is logged."""
    email = _student_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    if body.rating not in ("up", "down"):
        raise HTTPException(400, "rating must be 'up' or 'down'")
    from app.grounding.coach_cache import record_feedback
    await record_feedback(body.qa_id or "", body.rating, email)
    return {"ok": True, "rating": body.rating}