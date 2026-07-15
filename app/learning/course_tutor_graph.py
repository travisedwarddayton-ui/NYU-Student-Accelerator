"""Adaptive course-tutor LangGraph — engineered for the course chat.

Built first for **Introduction to Song Analysis** (lms_id 536899), but the
graph is course-agnostic: it works off whatever :LMSConcept / :LMSChunk /
:LMSAssignment the course actually has.  A small per-course FRAME supplies
the stance + the deliverables to anchor "what to work on" against.

Three jobs, on every chat turn:

  1. OPTIMISE THE LEARNING EXPERIENCE — the reply is not a flat RAG answer.
     A pedagogical *move* is chosen deterministically in Python from the
     student's intent + their current mastery (correct-and-check,
     teach-grounded, active-recall, stretch, plan-to-deliverable,
     answer-grounded).  Qwen only renders the chosen move.

  2. SURFACE FACTS — every substantive turn retrieves from the course's own
     materials (Voyage-grounded) and answers from those passages, with
     citations.  No ungrounded lecturing.

  3. AREAS TO WORK ON — a persistent learner model (concept -> mastery 0..3,
     with evidence) is updated each turn from what the message *reveals*
     (demonstrated / shaky / misconception / just-asked), diagnosed against
     the retrieved ground truth.  This course carries no numeric grades, so
     the gap picture is built conversationally, not from scores.

Pipeline (each node = one trace step):

    load_model -> interpret -> retrieve -> diagnose -> respond -> persist

State keys are all declared on LearnState (LangGraph drops undeclared keys),
and no node name collides with a state key.
"""

from __future__ import annotations

import json
import logging
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from app.homework.retrieval import ground
from app.learning.course_frame import frame_for_course
from app.neo4j_driver import get_student_graph
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

# Mastery scale (per concept):
#   0 unknown · 1 exposed · 2 developing · 3 solid
_M_UNKNOWN, _M_EXPOSED, _M_DEVELOPING, _M_SOLID = 0, 1, 2, 3
_MASTERY_LABEL = {0: "unknown", 1: "exposed", 2: "developing", 3: "solid"}


# Frames are data-derived per course (app/learning/course_frame.py) — no
# hardcoded per-course frames here.  See frame_for_course().


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------
class LearnState(TypedDict, total=False):
    # inputs
    email: str
    course_lms_id: str
    course_title: str
    message: str
    history: list[dict]
    frame: dict

    # persistent learner model {concepts:{name:{mastery,evidence,touched}},
    #                            focus:[...], strengths:[...], summary, turns}
    model: dict

    # per-turn working memory
    intent: dict          # {kind, concepts:[...], attempting:bool}
    context_block: str
    citations: list[dict]
    facts: list[dict]     # surfaced grounded facts [{text, source}]
    diagnosis: dict       # {touched:[{concept,signal,note,correction}]}
    move: str             # chosen pedagogical move
    move_target: str      # the concept the move centres on

    # outputs
    reply: str
    focus_areas: list[dict]
    trace: list[str]


def _seed_model(email: str, course_lms_id: str) -> dict:
    """Build a fresh learner model from the course's own concept map."""
    concepts: dict[str, dict] = {}
    try:
        g = get_student_graph(email)
        rows = g.query(
            "MATCH (c:LMSCourse {lms_id:$cid})-[:COVERS]->(k:LMSConcept) "
            "RETURN k.name AS name, coalesce(k.mention_count,1) AS mc "
            "ORDER BY mc DESC",
            {"cid": course_lms_id}).result_set or []
        for name, mc in rows:
            if name:
                concepts[name] = {"mastery": _M_UNKNOWN, "evidence": "",
                                  "touched": 0, "centrality": int(mc or 1)}
    except Exception as e:
        logger.warning("seed_model concept pull failed: %s", e)
    return {"concepts": concepts, "focus": [], "strengths": [],
            "summary": "", "turns": 0}


def _load_persisted(email: str, course_lms_id: str) -> dict | None:
    try:
        g = get_student_graph(email)
        rows = g.query(
            "MATCH (m:CourseLearnerModel {student_email:$e, course_lms_id:$c}) "
            "RETURN m.model_json AS j LIMIT 1",
            {"e": email, "c": course_lms_id}).result_set or []
    except Exception as e:
        logger.warning("learner model load failed: %s", e)
        return None
    if not rows or not rows[0][0]:
        return None
    try:
        return json.loads(rows[0][0])
    except (TypeError, json.JSONDecodeError):
        return None


def _persist_model(email: str, course_lms_id: str, model: dict) -> None:
    try:
        g = get_student_graph(email)
        g.query(
            "MERGE (m:CourseLearnerModel {student_email:$e, course_lms_id:$c}) "
            "SET m.model_json = $j, m.updated_at = timestamp()",
            {"e": email, "c": course_lms_id,
             "j": json.dumps(model)[:200000]})
    except Exception as e:
        logger.warning("learner model persist failed: %s", e)


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------
async def load_model_node(state: LearnState) -> dict:
    email = state["email"]
    cid = state["course_lms_id"]
    model = _load_persisted(email, cid)
    if model is None:
        model = _seed_model(email, cid)
        note = f"seeded model: {len(model['concepts'])} concepts"
    else:
        # Backfill any concepts that appeared since the model was seeded.
        seed = _seed_model(email, cid)
        for name, c in seed["concepts"].items():
            model.setdefault("concepts", {}).setdefault(name, c)
        note = f"loaded model: {len(model.get('concepts', {}))} concepts, turn {model.get('turns', 0)+1}"
    return {"model": model, "trace": [f"load_model · {note}"]}


async def interpret_node(state: LearnState) -> dict:
    concept_names = list((state["model"].get("concepts") or {}).keys())
    catalogue = ", ".join(concept_names[:40]) or "(none yet)"
    system = (
        "/no_think\n"
        "You classify one message a student sent in a course-tutor chat. "
        "Return ONLY JSON: {\"kind\": one of "
        "[\"ask\",\"explain_request\",\"practice\",\"reflect\",\"plan\",\"smalltalk\"], "
        "\"concepts\": [course-concept names this message touches, chosen "
        "ONLY from the catalogue], \"attempting\": bool (true if the student "
        "is asserting/answering something assessable, not just asking)}.\n"
        "kind guide: ask=wants a fact/answer; explain_request=wants a concept "
        "taught; practice=wants to be quizzed/drilled; reflect=processing "
        "their own work/feelings; plan=what-to-do-next/logistics; "
        "smalltalk=greeting/none."
    )
    user = (f"Concept catalogue: {catalogue}\n\n"
            f"Student message: {state['message']}\n\nReturn ONLY the JSON.")
    intent = {"kind": "ask", "concepts": [], "attempting": False}
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=200, temperature=0.1)
        if isinstance(b, dict):
            kind = b.get("kind")
            if kind in ("ask", "explain_request", "practice", "reflect", "plan", "smalltalk"):
                intent["kind"] = kind
            cs = b.get("concepts")
            if isinstance(cs, list):
                # keep only real catalogue concepts (case-insensitive)
                lc = {n.lower(): n for n in concept_names}
                intent["concepts"] = [lc[c.lower()] for c in cs
                                      if isinstance(c, str) and c.lower() in lc]
            intent["attempting"] = bool(b.get("attempting"))
    except QwenError as e:
        logger.debug("interpret failed: %s", e)
    return {"intent": intent, "trace": [f"interpret · {intent['kind']} concepts={intent['concepts']}"]}


async def retrieve_node(state: LearnState) -> dict:
    intent = state.get("intent") or {}
    if intent.get("kind") == "smalltalk":
        return {"context_block": "", "citations": [], "facts": [],
                "trace": ["retrieve · skipped (smalltalk)"]}
    # Bias the retrieval query toward the concepts in play so facts land on
    # what the student is actually working on.
    concepts = intent.get("concepts") or []
    query = state["message"]
    if concepts:
        query = f"{query}\n(topics: {', '.join(concepts)})"
    try:
        ctx, cites = await ground(
            email=state["email"], query=query, assignment_lms_id=None,
            course_lms_id=state["course_lms_id"], top_k=6)
    except Exception as e:
        logger.warning("retrieve failed: %s", e)
        ctx, cites = "", []
    facts = [{"text": (c.get("preview") or "").strip(),
              "source": c.get("material_title") or "course material",
              "score": c.get("score")}
             for c in cites if (c.get("preview") or "").strip()]
    return {"context_block": ctx, "citations": cites, "facts": facts,
            "trace": [f"retrieve · {len(cites)} grounded fact(s)"]}


async def diagnose_node(state: LearnState) -> dict:
    """Update the learner model from what THIS message reveals, judged
    against the retrieved ground truth.  Only assesses concepts the message
    touched (or asserted), so the model moves on evidence, not guesses."""
    model = state["model"]
    intent = state.get("intent") or {}
    touched = intent.get("concepts") or []
    diagnosis: dict = {"touched": []}

    if touched and (intent.get("attempting") or intent.get("kind") in
                    ("ask", "explain_request", "reflect", "practice")):
        cur = {c: _MASTERY_LABEL[model["concepts"].get(c, {}).get("mastery", 0)]
               for c in touched}
        system = (
            "/no_think\n"
            "You are assessing a student's grasp of specific course concepts "
            "from one message, judged against the course material provided. "
            "For EACH listed concept, decide a signal: \"demonstrated\" "
            "(shows correct understanding), \"shaky\" (partial/uncertain), "
            "\"misconception\" (states something wrong), or \"just_asked\" "
            "(only asked about it, no understanding shown yet). "
            "Return ONLY JSON: {\"touched\":[{\"concept\":str,\"signal\":str,"
            "\"note\":short str,\"correction\":str-or-empty}]}. "
            "Put the corrected fact in \"correction\" ONLY for misconceptions."
        )
        user = (
            f"Course material (ground truth):\n---\n{(state.get('context_block') or '(none retrieved)')[:2500]}\n---\n\n"
            f"Concepts to assess (with current level): {json.dumps(cur)}\n\n"
            f"Student message: {state['message']}\n\nReturn ONLY the JSON.")
        try:
            b = await chat_json([{"role": "system", "content": system},
                                 {"role": "user", "content": user}],
                                max_tokens=500, temperature=0.1)
            if isinstance(b, dict) and isinstance(b.get("touched"), list):
                diagnosis["touched"] = [t for t in b["touched"]
                                        if isinstance(t, dict) and t.get("concept")]
        except QwenError as e:
            logger.debug("diagnose failed: %s", e)

    # Apply the diagnosis to the model (deterministic mastery transitions).
    concepts = model.setdefault("concepts", {})
    for t in diagnosis["touched"]:
        name = t.get("concept")
        if name not in concepts:
            # tolerate a concept the model didn't seed
            concepts[name] = {"mastery": 0, "evidence": "", "touched": 0,
                              "centrality": 1}
        c = concepts[name]
        c["touched"] = int(c.get("touched", 0)) + 1
        sig = (t.get("signal") or "").lower()
        old = int(c.get("mastery", 0))
        if sig == "demonstrated":
            c["mastery"] = min(_M_SOLID, max(old, old + 1, _M_DEVELOPING))
        elif sig == "shaky":
            c["mastery"] = max(_M_EXPOSED, min(old or _M_DEVELOPING, _M_DEVELOPING))
        elif sig == "misconception":
            c["mastery"] = _M_EXPOSED  # a wrong belief is not "developing"
        elif sig == "just_asked":
            c["mastery"] = max(old, _M_EXPOSED)
        if t.get("note"):
            c["evidence"] = str(t["note"])[:240]

    # Recompute focus areas: misconceptions first, then low-mastery touched /
    # central concepts.  Anchored against the course's deliverables.
    focus = _recompute_focus(model, diagnosis, state.get("frame") or {})
    model["focus"] = focus
    model["strengths"] = sorted(
        [n for n, c in concepts.items() if c.get("mastery", 0) >= _M_SOLID])[:8]
    model["turns"] = int(model.get("turns", 0)) + 1
    return {"model": model, "diagnosis": diagnosis, "focus_areas": focus,
            "trace": [f"diagnose · {len(diagnosis['touched'])} concept signal(s); "
                      f"{len(focus)} focus area(s)"]}


def _recompute_focus(model: dict, diagnosis: dict, frame: dict) -> list[dict]:
    concepts = model.get("concepts") or {}
    deliverables = frame.get("deliverables") or ["the upcoming work"]
    anchor = deliverables[0]
    focus: list[dict] = []
    seen: set[str] = set()

    # 1) live misconceptions from this turn — highest priority
    for t in diagnosis.get("touched", []):
        if (t.get("signal") or "").lower() == "misconception" and t.get("concept"):
            focus.append({
                "concept": t["concept"],
                "why": f"a misconception surfaced: {t.get('note') or 'needs correcting'}",
                "suggestion": t.get("correction") or f"re-read the relevant passage, then apply it to {anchor}",
            })
            seen.add(t["concept"])

    # 2) low-mastery concepts that have been touched (engaged but not solid)
    ranked = sorted(
        ((n, c) for n, c in concepts.items()
         if n not in seen and c.get("touched", 0) > 0 and c.get("mastery", 0) <= _M_DEVELOPING),
        key=lambda kc: (kc[1].get("mastery", 0), -kc[1].get("centrality", 1)))
    for n, c in ranked[:3]:
        lvl = _MASTERY_LABEL[c.get("mastery", 0)]
        focus.append({
            "concept": n,
            "why": f"{lvl} after {c.get('touched',0)} exchange(s)",
            "suggestion": f"practise applying '{n}' to {anchor}",
        })
        seen.add(n)
    return focus[:4]


def _choose_move(state: LearnState) -> tuple[str, str]:
    """Deterministic pedagogical move + the concept it centres on.  This is
    the learning logic — kept in code, not buried in a prompt."""
    intent = state.get("intent") or {}
    diagnosis = state.get("diagnosis") or {}
    concepts = (state.get("model") or {}).get("concepts") or {}
    touched = intent.get("concepts") or []

    # 1) a wrong belief this turn → correct it first
    for t in diagnosis.get("touched", []):
        if (t.get("signal") or "").lower() == "misconception":
            return "correct_and_check", t.get("concept") or (touched[0] if touched else "")

    kind = intent.get("kind")
    if kind == "smalltalk":
        return "welcome", ""
    if kind == "plan":
        return "plan_to_deliverable", (touched[0] if touched else "")
    if kind == "practice":
        # quiz the weakest touched concept, else the weakest central one
        target = _weakest(concepts, touched) or _weakest_central(concepts)
        return "active_recall", target

    # teach when a touched concept is weak; stretch when it's already solid
    if touched:
        tgt = _weakest(concepts, touched)
        m = concepts.get(tgt, {}).get("mastery", 0) if tgt else 0
        if m <= _M_EXPOSED:
            return "teach_grounded", tgt
        if m >= _M_SOLID:
            return "stretch", tgt
    return "answer_grounded", (touched[0] if touched else "")


def _weakest(concepts: dict, names: list[str]) -> str:
    cand = [(n, concepts.get(n, {}).get("mastery", 0)) for n in names if n]
    if not cand:
        return ""
    return min(cand, key=lambda x: x[1])[0]


def _weakest_central(concepts: dict) -> str:
    cand = [(n, c.get("mastery", 0), -c.get("centrality", 1))
            for n, c in concepts.items()]
    if not cand:
        return ""
    return min(cand, key=lambda x: (x[1], x[2]))[0]


_MOVE_DIRECTIVE = {
    "welcome": "Greet briefly and offer two concrete ways you can help with this course's material. One short paragraph.",
    "correct_and_check": "The student stated something incorrect about '{target}'. Gently name the misconception, give the correct version grounded in the course material, then ask ONE short question to confirm they've got it.",
    "teach_grounded": "Teach '{target}' from the course material at a first-pass level: one clear idea, one concrete example from the passages, then ONE checking question. Do not dump everything.",
    "active_recall": "Do NOT explain. Pose ONE focused recall/application question about '{target}', grounded in the course material, and invite the student's answer. Keep it short.",
    "stretch": "The student already grasps '{target}'. Affirm briefly, then push deeper: connect it to a performable choice or another concept, and pose a harder application question.",
    "plan_to_deliverable": "Give a short, concrete plan that ties the student's request to {deliverable}. 2-4 actionable steps, grounded where possible.",
    "answer_grounded": "Answer the question directly from the course material, cite the passage, then end with one forward step toward {deliverable}.",
}


async def respond_node(state: LearnState) -> dict:
    move, target = _choose_move(state)
    frame = state.get("frame") or {}
    deliverable = (frame.get("deliverables") or ["the upcoming work"])[0]
    directive = _MOVE_DIRECTIVE.get(move, _MOVE_DIRECTIVE["answer_grounded"])
    directive = directive.format(target=target or "this idea", deliverable=deliverable)

    focus = state.get("focus_areas") or []
    focus_line = ""
    if focus:
        f0 = focus[0]
        focus_line = (f"\n\nAfter the main reply, append exactly one line:\n"
                      f"**Where to focus next:** {f0['concept']} — {f0['suggestion']}")

    system = (
        "/no_think\n"
        f"Your tutoring lens: {frame.get('persona', 'a course tutor')} "
        f"{frame.get('stance', '')}\n\n"
        "STANCE — non-negotiable: you are THE STUDENT'S tutor, working "
        "alongside them. Speak TO them as 'you'. You are NOT the professor and "
        "you do NOT impersonate the instructor; never refer to 'students' in "
        "the third person and never give instructor- or prompt-design advice. "
        "When the student asks whether an idea is good or for a better one, "
        "answer concretely and grounded in their material — give the better "
        "idea itself (a real, specific one), don't just tell them to 'refine "
        "it' or 'be more specific'.\n\n"
        "Use ONLY the course material provided as your factual ground; if it "
        "doesn't cover something, say so rather than inventing. Be warm, "
        "concrete, and brief (2-4 short paragraphs, blank line between).\n\n"
        f"YOUR MOVE THIS TURN: {directive}{focus_line}\n\n"
        "Output ONLY JSON: {\"reply\": \"...\"} with \\n\\n between paragraphs. "
        "No preamble, no code fences."
    )
    convo = ""
    for h in (state.get("history") or [])[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            convo += f"\n{h['role']}: {h['content']}"
    user = (
        f"Course material:\n---\n{(state.get('context_block') or '(no passages retrieved)')[:3000]}\n---\n"
        f"{('Recent conversation:' + convo) if convo else ''}\n\n"
        f"Student message: {state['message']}\n\nReturn ONLY {{\"reply\": \"...\"}}.")
    reply = ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=700, temperature=0.3)
        if isinstance(b, dict):
            reply = (b.get("reply") or "").strip()
    except QwenError as e:
        logger.warning("respond failed: %s", e)
        reply = "I hit a snag generating that — can you rephrase?"
    return {"reply": reply, "move": move, "move_target": target,
            "trace": [f"respond · move={move} target={target!r}"]}


async def persist_node(state: LearnState) -> dict:
    _persist_model(state["email"], state["course_lms_id"], state["model"])
    return {"trace": ["persist · learner model saved"]}


# ---------------------------------------------------------------------------
# Build + entry point
# ---------------------------------------------------------------------------
def _build():
    g = StateGraph(LearnState)
    g.add_node("load_model", load_model_node)
    g.add_node("interpret", interpret_node)
    g.add_node("retrieve", retrieve_node)
    g.add_node("diagnose", diagnose_node)
    g.add_node("respond", respond_node)
    g.add_node("persist", persist_node)
    g.add_edge(START, "load_model")
    g.add_edge("load_model", "interpret")
    g.add_edge("interpret", "retrieve")
    g.add_edge("retrieve", "diagnose")
    g.add_edge("diagnose", "respond")
    g.add_edge("respond", "persist")
    g.add_edge("persist", END)
    return g.compile()


_GRAPH = None


def _graph():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = _build()
    return _GRAPH


async def run_learning_turn(*, email: str, course_lms_id: str,
                            course_title: str, message: str,
                            history: list[dict] | None = None) -> dict:
    """One adaptive tutor turn for the course chat.

    Returns {reply, facts, focus_areas, citations, learner, trace}.
    `learner` is a compact snapshot (turns, strengths, focus, touched-count)
    so the caller/UI can show progress without the full model."""
    out = await _graph().ainvoke({
        "email": email,
        "course_lms_id": course_lms_id,
        "course_title": course_title,
        "message": message,
        "history": history or [],
        # Data-derived, course-specific frame so EVERY course gets a
        # Song-Analysis-calibre stance, not a generic default.
        "frame": await frame_for_course(email, course_lms_id, course_title),
        "trace": [],
    })
    model = out.get("model") or {}
    concepts = model.get("concepts") or {}
    learner = {
        "turns": model.get("turns", 0),
        "concepts_engaged": sum(1 for c in concepts.values() if c.get("touched", 0) > 0),
        "strengths": model.get("strengths", []),
        "focus": model.get("focus", []),
    }
    return {
        "reply": out.get("reply") or "",
        "facts": out.get("facts") or [],
        "focus_areas": out.get("focus_areas") or [],
        "citations": out.get("citations") or [],
        "learner": learner,
        "trace": out.get("trace") or [],
    }


def tutor_ready(email: str, course_lms_id: str,
                *, min_chunks: int = 5, min_concepts: int = 3) -> bool:
    """Whether this course has enough indexed substance for the adaptive
    tutor to add value over the flat RAG.  Needs chunks (so it can surface
    grounded facts) AND a concept map (so the learner model has something to
    track).  Courses below the bar keep the flat course-RAG path, which also
    handles announcement/grade/assignment-only courses gracefully."""
    try:
        g = get_student_graph(email)
        rows = g.query(
            "MATCH (c:LMSCourse {lms_id:$cid}) "
            "OPTIONAL MATCH (c)-[*1..4]->(ch:LMSChunk) "
            "WITH c, count(DISTINCT ch) AS chunks "
            "OPTIONAL MATCH (c)-[:COVERS]->(k:LMSConcept) "
            "RETURN chunks, count(DISTINCT k) AS concepts",
            {"cid": course_lms_id}).result_set or []
    except Exception as e:
        logger.warning("tutor_ready check failed: %s", e)
        return False
    if not rows:
        return False
    chunks, concepts = int(rows[0][0] or 0), int(rows[0][1] or 0)
    return chunks >= min_chunks and concepts >= min_concepts
