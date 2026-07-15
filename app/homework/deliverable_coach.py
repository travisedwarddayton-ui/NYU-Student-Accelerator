"""Deliverable Coach — a configurable coaching LangGraph for course
deliverables that are best *built with* the student rather than written for
them.

One engine, ANY deliverable.  A spec defines a deliverable's coaching
identity: its persona, its mode (reflective vs analytical), the ordered
checklist of dimensions to work through, how to judge a "good enough"
answer, and how to assemble the final artifact.  Specs are NOT hardcoded —
they are derived per (deliverable, course) from data by
app/homework/deliverable_spec.coaching_spec_for() and passed in.  The graph
is the verb layer; the data-derived spec is the noun.

Per chat turn:

    orient → interpret ─answer?─▶ do_coach ─▶ END
                       ─ask?────▶ answer  ─▶ END
                       ─assemble▶ synthesize ─▶ END

Engagement lives in the nodes: it works one focused question at a time,
captures the student's own articulation, refuses weak answers (reflective:
push for the performable; analytical: correct the inaccurate and teach the
right structure), grounds in the student's course materials, and assembles
the artifact from what they discovered.  State persists as coach_json.
"""

from __future__ import annotations

import logging
import uuid
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.homework.doc_graph import _coursework_sources, _normalise_blocks
from app.homework.retrieval import ground
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

# Appended after every spec persona so the coach always speaks AS the student's
# partner — never impersonates the instructor or talks about "students".
_TUTOR_GUARD = (
    "\n\nYou are THE STUDENT'S coach, working alongside them — speak TO them as "
    "'you'. You are NOT the professor and never impersonate the instructor; "
    "never refer to 'students' in the third person or give instructor / "
    "prompt-design advice. When the student asks whether an idea is good or for "
    "a better one, give a concrete, grounded better idea — never just tell them "
    "to 'refine it' or 'be more specific'.\n\n"
)


# ─────────────────────────────────────────────────────────────────────────
# Deliverable specs
# ─────────────────────────────────────────────────────────────────────────

# No hardcoded per-deliverable specs.  Specs are derived per (deliverable,
# course) by app/homework/deliverable_spec.coaching_spec_for().  This generic
# spec is only the absolute fallback if run_coach is ever called without one.
_GENERIC_SPEC: dict = {
    "name": "Deliverable",
    "mode": "reflective",
    "ground": True,
    "persona": (
        "You are a coach helping the student build this deliverable from their "
        "own work and the course materials, dimension by dimension. You draw "
        "out their thinking and never write it for them."
    ),
    "good": "specific, grounded, and in the student's own voice",
    "dimensions": [
        ("focus", "Your focus", "what exactly this deliverable is about and the angle you are taking"),
        ("material", "Your material", "the specific examples, experiences, or sources this draws on"),
        ("analysis", "Your thinking", "what you make of it — your argument, insight, or discovery"),
        ("significance", "Why it matters", "the stakes and the takeaway"),
    ],
    "assemble": "Organise the captured dimensions into clear sections in the student's own words.",
    "bridge": "Review it and refine.",
}


def _new_state_for(spec: dict) -> dict:
    return {
        "piece": {},
        "current": spec["dimensions"][0][0],
        "dimensions": [
            {"key": k, "label": l, "hint": h,
             "captured": False, "student_words": "", "depth": 0}
            for k, l, h in spec["dimensions"]
        ],
    }


def _first_open(dims: list[dict]) -> str:
    for d in dims:
        if not d.get("captured"):
            return d["key"]
    return ""


# ─────────────────────────────────────────────────────────────────────────
# State
# ─────────────────────────────────────────────────────────────────────────

class CoachState(TypedDict, total=False):
    email: str
    assignment_lms_id: Optional[str]
    course_lms_id: Optional[str]
    message: str
    history: list[dict]
    spec: dict
    coach: dict
    # working
    current: str
    coursework: list[dict]
    cw_excerpt: str
    intent: str
    depth: int
    # outputs
    reply: str
    staged_commit: Optional[dict]
    trace: list[str]


# ─────────────────────────────────────────────────────────────────────────
# nodes
# ─────────────────────────────────────────────────────────────────────────

async def orient_node(state: CoachState) -> dict:
    spec = state["spec"]
    coach = state.get("coach") or _new_state_for(spec)
    dims = coach.get("dimensions") or _new_state_for(spec)["dimensions"]
    current = _first_open(dims)
    coach["current"] = current
    cw = []
    if spec.get("ground"):
        cur_hint = next((d["hint"] for d in dims if d["key"] == current), "")
        query = (coach.get("piece", {}).get("topic") or "") + " " + (cur_hint or spec["name"])
        try:
            _ctx, cites = await ground(
                email=state["email"], query=query.strip(),
                assignment_lms_id=state.get("assignment_lms_id"),
                course_lms_id=state.get("course_lms_id"), top_k=3)
            cw = _coursework_sources(cites)
        except Exception:
            cw = []
    excerpt = "\n".join(f'- "{c["title"]}": {c.get("excerpt", "")[:200]}' for c in cw)
    return {"coach": coach, "current": current, "coursework": cw,
            "cw_excerpt": excerpt,
            "trace": (state.get("trace") or []) + [f"orient: {current or 'all-captured'}"]}


async def interpret_node(state: CoachState) -> dict:
    coach = state["coach"]
    cur = state.get("current")
    cur_d = next((d for d in coach["dimensions"] if d["key"] == cur), None)
    cur_label = cur_d["label"] if cur_d else ""
    cur_hint = cur_d["hint"] if cur_d else ""
    system = (
        "/no_think\n"
        "You route one message in a coaching session building a course "
        "deliverable. Output ONLY JSON: {\"intent\": \"answer|ask|assemble\", "
        "\"depth\": 0|1|2}.\n"
        " intent=answer: responding to the current coaching question.\n"
        " intent=ask: asking you a question / wants guidance.\n"
        " intent=assemble: wants you to compile/write up the deliverable now.\n"
        f" depth (only for answer): how {state['spec']['good']} their answer is "
        "for the current focus — 0 weak/vague, 1 workable, 2 strong."
    )
    user = (f"Current focus: {cur_label} — {cur_hint}\n\n"
            f"Student says: {state.get('message') or ''}\n\nReturn ONLY the JSON.")
    intent, depth = "answer", 1
    if not cur:
        intent = "assemble"
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=120, temperature=0.1)
        if isinstance(b, dict):
            iv = str(b.get("intent") or "").lower()
            if iv in ("answer", "ask", "assemble"):
                intent = iv
            try:
                depth = max(0, min(2, int(b.get("depth", 1))))
            except (TypeError, ValueError):
                depth = 1
    except QwenError:
        pass
    return {"intent": intent, "depth": depth,
            "trace": (state.get("trace") or []) + [f"interpret: {intent} d={depth}"]}


async def coach_node(state: CoachState) -> dict:
    spec = state["spec"]
    coach = state["coach"]
    dims = coach["dimensions"]
    cur = state.get("current")
    cur_d = next((d for d in dims if d["key"] == cur), None)
    keys = [d["key"] for d in dims]
    nxt = None
    if cur in keys:
        for k in keys[keys.index(cur) + 1:]:
            d = next(x for x in dims if x["key"] == k)
            if not d.get("captured"):
                nxt = d
                break
    captured_block = "\n".join(
        f"  - {d['label']}: {d['student_words']}" for d in dims
        if d.get("captured") and d.get("student_words"))

    if spec["mode"] == "analytical":
        judge = (
            " • If their answer is accurate and specific, CAPTURE it (tightened, "
            "in their words) and move on — reply with a one-line confirmation, "
            "then ONE focused question about the next focus.\n"
            " • If it is vague OR INACCURATE, do NOT capture — briefly TEACH the "
            "correct structure (grounded in the course material and real figures) "
            "and ask them to refine it.\n")
    else:
        judge = (
            " • If it is specific and performable, CAPTURE it (in their own "
            "words, tightened) and move on — reply with a one-line reflection of "
            "what they found, then ONE focused question about the next focus.\n"
            " • If it is vague or generic, do NOT capture — reply with ONE "
            "pointed follow-up that pushes for the concrete and playable.\n")

    system = (
        "/no_think\n" + spec["persona"] + _TUTOR_GUARD +
        "Work ONE thing at a time. Judge the student's answer to the current "
        "focus:\n" + judge +
        "Keep it to 2-4 sentences. Output ONLY JSON: {\"captured\": bool, "
        "\"student_words\": \"<their point, tightened, accurate>\", "
        "\"reply\": \"<your response + the single next question>\"}."
    )
    user = (
        f"Deliverable: {spec['name']}\n"
        f"Current focus: {cur_d['label'] if cur_d else ''} — {cur_d['hint'] if cur_d else ''}\n"
        f"Their answer's strength (0 weak, 2 strong): {state.get('depth', 1)}\n"
        f"Next focus if captured: {(nxt['label'] + ' — ' + nxt['hint']) if nxt else 'none left (suggest assembling)'}\n\n"
        + (f"Course material to ground/check against:\n{state.get('cw_excerpt')}\n\n"
           if state.get("cw_excerpt") else "")
        + (f"Already captured:\n{captured_block}\n\n" if captured_block else "")
        + f"Student's answer: {state.get('message') or ''}\n\nReturn ONLY the JSON."
    )
    reply, captured, words = "", False, ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=600, temperature=0.45)
        if isinstance(b, dict):
            captured = bool(b.get("captured"))
            words = str(b.get("student_words") or "").strip()
            reply = str(b.get("reply") or "").strip()
    except QwenError as e:
        logger.warning("coach failed: %s", e)
        reply = "Let's stay with this — tell me more, as specifically as you can."

    if captured and cur_d is not None and words:
        cur_d["captured"] = True
        cur_d["student_words"] = words
        cur_d["depth"] = state.get("depth", 1)
        if cur in ("piece", "scope"):
            coach.setdefault("piece", {})["topic"] = words[:120]
        coach["current"] = _first_open(dims)
    if not reply:
        reply = "Tell me more — be as specific and concrete as you can."
    return {"coach": coach, "reply": reply, "staged_commit": None,
            "trace": (state.get("trace") or []) + [f"coach: {'capture' if captured else 'deepen'} {cur}"]}


async def answer_node(state: CoachState) -> dict:
    spec = state["spec"]
    coach = state["coach"]
    cur = state.get("current")
    cur_d = next((d for d in coach["dimensions"] if d["key"] == cur), None)
    system = (
        "/no_think\n" + spec["persona"] + _TUTOR_GUARD +
        "Answer the student's question helpfully and concretely, grounded in "
        "the course material and the method — then gently return them to the "
        "work with the current question. Do NOT write their deliverable for "
        "them. 2-5 sentences. Output ONLY JSON: {\"reply\": \"...\"}."
    )
    user = (
        f"Current focus: {(cur_d['label'] + ' — ' + cur_d['hint']) if cur_d else 'assembling'}\n"
        + (f"Course material:\n{state.get('cw_excerpt')}\n\n" if state.get("cw_excerpt") else "")
        + f"Student asks: {state.get('message') or ''}\n\nReturn ONLY {{\"reply\": \"...\"}}."
    )
    reply = ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=500, temperature=0.4)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
    except QwenError:
        reply = "Good question — let's work it through. Stay with the focus and tell me what you find."
    return {"reply": reply, "staged_commit": None,
            "trace": (state.get("trace") or []) + ["answer"]}


async def synthesize_node(state: CoachState) -> dict:
    spec = state["spec"]
    coach = state["coach"]
    dims = coach["dimensions"]
    found = [(d["label"], d["student_words"]) for d in dims
             if d.get("captured") and d.get("student_words")]
    if not found:
        return {"reply": "We haven't built enough yet — let's work through a few "
                "more first, then I'll assemble it.", "staged_commit": None,
                "trace": (state.get("trace") or []) + ["synthesize: empty"]}

    discoveries = "\n".join(f"- {label}: {words}" for label, words in found)
    system = (
        "/no_think\n"
        f"Assemble the student's {spec['name']} from THEIR OWN work below. "
        + spec["assemble"] +
        " Output ONLY JSON with key blocks: array of {\"type\":\"heading|"
        "paragraph\",\"level\":2,\"text\":string} in order. Headings name each "
        "section; paragraphs are the content. No code fences."
    )
    user = (f"The student's work:\n{discoveries}\n\nAssemble the deliverable as JSON blocks.")
    blocks = []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=2400, temperature=0.4)
        if isinstance(b, dict):
            blocks = _normalise_blocks(b.get("blocks"))
    except QwenError as e:
        logger.warning("synthesize failed: %s", e)
    if not blocks:
        blocks = []
        for label, words in found:
            blocks.append({"id": f"b-{uuid.uuid4().hex[:8]}", "type": "heading",
                           "level": 2, "text": label})
            blocks.append({"id": f"b-{uuid.uuid4().hex[:8]}", "type": "paragraph",
                           "text": words})
    staged = {
        "message": f"Assemble {spec['name']} from your work",
        "section_title": "", "blocks": blocks, "ops": [], "new_sources": [],
    }
    reply = (f"I've assembled your {spec['name']} from the work we did — it's staged "
             f"on the right in your own words. {spec['bridge']}")
    return {"reply": reply, "staged_commit": staged,
            "trace": (state.get("trace") or []) + [f"synthesize: {len(blocks)} blocks"]}


def _route(state: CoachState) -> str:
    intent = state.get("intent") or "answer"
    if intent == "assemble" or not state.get("current"):
        return "synthesize"
    if intent == "ask":
        return "answer"
    return "do_coach"


def _build():
    g = StateGraph(CoachState)
    g.add_node("orient", orient_node)
    g.add_node("interpret", interpret_node)
    g.add_node("do_coach", coach_node)   # name must differ from the 'coach' state key
    g.add_node("answer", answer_node)
    g.add_node("synthesize", synthesize_node)
    g.add_edge(START, "orient")
    g.add_edge("orient", "interpret")
    g.add_conditional_edges("interpret", _route,
                            {"do_coach": "do_coach", "answer": "answer", "synthesize": "synthesize"})
    g.add_edge("do_coach", END)
    g.add_edge("answer", END)
    g.add_edge("synthesize", END)
    return g.compile()


_GRAPH = _build()


async def run_coach(*, email: str, message: str,
                    history: list[dict], coach_state: dict | None,
                    assignment_lms_id: str | None, course_lms_id: str | None,
                    spec: dict | None = None) -> dict:
    """Run one coaching turn.  Pass the derived `spec` dict (from
    deliverable_spec.coaching_spec_for).  Falls back to a generic,
    deliverable-agnostic spec if none is given.  Returns a run_turn-compatible
    dict plus the updated coach_state to persist."""
    if not isinstance(spec, dict):
        spec = _GENERIC_SPEC
    final: CoachState = await _GRAPH.ainvoke({
        "email": email,
        "assignment_lms_id": assignment_lms_id,
        "course_lms_id": course_lms_id,
        "message": message,
        "history": history or [],
        "spec": spec,
        "coach": coach_state or _new_state_for(spec),
        "trace": [],
    })
    return {
        "reply": final.get("reply") or "",
        "staged_commit": final.get("staged_commit"),
        "coursework_sources": final.get("coursework") or [],
        "citations": [],
        "coach_state": final.get("coach"),
        "trace": final.get("trace") or [],
    }
