"""paper_segment_graph — write ONE section of a paper, well.

The paper is built segment by segment, with the student approving each section
before the next is written (human-in-the-loop). This graph writes a single
section as real academic PROSE (not an outline), grounded in the student's
Populi course material across all their courses.

Graph:  retrieve ─▶ write ─▶ critique ─▶ (refine ─▶ critique)? ─▶ END

  retrieve  keyword grounding over the student's chunks (Populi-native,
            cross-course) for this section's topic.
  write     generate substantive prose for the section, grounded in the
            retrieved passages, cited [#n], in the student's developing voice.
            Honours revision `feedback` and a summary of prior sections for
            continuity.
  critique  judge: substantive prose? on-topic? grounded (no fabrication)?
  refine    if the critique fails (and we have budget), rewrite addressing the
            issues, then re-critique. Bounded at MAX_REFINE.

Returns the section as uniform blocks so it renders/assembles with every other
segment: [{type:'heading',level:2,text}, {type:'paragraph',text}, ...].
"""
from __future__ import annotations

import logging
import re as _re
from typing import Optional, TypedDict

from langgraph.graph import END, StateGraph

from app.homework.paper_grounding import context_block, retrieve_grounding

logger = logging.getLogger(__name__)

MAX_REFINE = 1          # write → critique → (refine → critique) ; ≤2 generations
K_PASSAGES = 8


class SegmentState(TypedDict):
    email: str
    assignment_title: str
    requirements: str
    section_title: str
    section_intent: str
    prior_summary: str
    scope: str                 # 'all' | 'course'
    course_lms_id: Optional[str]
    feedback: str              # revision guidance (empty on first pass)
    passages: list
    context: str
    draft: str
    critique: dict
    iters: int
    grounding: str             # grounded | thin


def _paragraphs(text: str) -> list[str]:
    text = (text or "").strip()
    # strip a leading markdown/heading echo if the model added one
    text = _re.sub(r"^\s*#{1,6}\s.*\n", "", text)
    parts = [p.strip() for p in _re.split(r"\n\s*\n", text) if p.strip()]
    return parts


async def _retrieve(state: SegmentState, config) -> dict:
    query = " ".join([state.get("section_title", ""), state.get("section_intent", ""),
                      state.get("assignment_title", "")]).strip()
    passages = retrieve_grounding(
        state["email"], query, scope=state.get("scope", "all"),
        course_lms_id=state.get("course_lms_id"), k=K_PASSAGES)
    return {"passages": passages, "context": context_block(passages),
            "grounding": "grounded" if passages else "thin"}


def _write_messages(state: SegmentState) -> list[dict]:
    ctx = state.get("context") or ""
    sys = (
        "/no_think\n"
        "You are helping a student draft ONE section of an academic paper. Write "
        "substantive academic PROSE organised into 2–4 distinct paragraphs, each "
        "SEPARATED BY A BLANK LINE and developing a single idea — never an outline, "
        "bullet list, or one undivided block. Ground every claim in the SOURCE "
        "PASSAGES. Cite sources inline in parentheses using the EXACT label given "
        "with each passage, e.g. '(Ignatius of Antioch, Epistle to the Ephesians 5.2)'. "
        "Use the label EXACTLY — do not add bracketed numbers like [#1] or file "
        "extensions. Cite ONLY those sources and NEVER invent citations, facts, or quotations; "
        "where the passages are thin, write a careful, modest treatment and keep claims "
        "measured. Advance a clear argument in a scholarly voice the student can develop "
        "further. Aim for 350–550 words. Output ONLY the section's paragraphs — no "
        "heading line, no preamble."
    )
    user = [f'Paper: "{state["assignment_title"]}"']
    if (state.get("requirements") or "").strip():
        user.append(f'Assignment requirements: {state["requirements"][:1500]}')
    if (state.get("prior_summary") or "").strip():
        user.append(f'The paper has so far covered: {state["prior_summary"][:800]}')
    user.append(f'Write the section titled: "{state["section_title"]}"')
    if (state.get("section_intent") or "").strip():
        user.append(f'This section should: {state["section_intent"]}')
    if (state.get("feedback") or "").strip():
        user.append(f'Revise according to this feedback: {state["feedback"][:600]}')
    if (state.get("critique") or {}).get("issues"):
        user.append("Fix these problems from the last attempt: "
                    + "; ".join(state["critique"]["issues"][:4]))
    user.append("\nSOURCE PASSAGES (your only factual sources; cite as [#n]):\n"
                + (ctx or "(no course passages were retrieved — write a careful, modest "
                          "treatment from the section intent; do NOT fabricate citations.)"))
    user.append("\nWrite the section prose now.")
    return [{"role": "system", "content": sys}, {"role": "user", "content": "\n".join(user)}]


async def _write(state: SegmentState, config) -> dict:
    from app.qwen import chat, QwenError
    try:
        draft = await chat(_write_messages(state), max_tokens=900, temperature=0.4)
    except QwenError as e:
        logger.warning("[paper segment] write failed: %s", e)
        return {"draft": "", "critique": {"ok": False, "issues": ["writer_model_unavailable"]}}
    return {"draft": (draft or "").strip(), "iters": state.get("iters", 0) + 1}


async def _critique(state: SegmentState, config) -> dict:
    from app.qwen import chat_json, QwenError
    draft = state.get("draft") or ""
    if not draft:
        return {"critique": {"ok": False, "issues": ["empty draft"]}}
    sys = ('/no_think Output ONLY a JSON object {"ok": boolean, "issues": [strings]}. '
           "Judge the SECTION DRAFT on: (1) is it substantive academic prose organised "
           "into MULTIPLE paragraphs (not an outline/bullets/one sentence/one undivided "
           "block); (2) is it on-topic for the section; (3) is it consistent with the "
           "passages without obvious fabricated facts or citations; (4) does it cite "
           "sources inline in parentheses. ok=true only if all hold; otherwise list "
           "concrete issues.")
    user = (f'SECTION: {state["section_title"]}\n\nPASSAGES:\n{(state.get("context") or "(none)")[:3000]}'
            f'\n\nDRAFT:\n{draft[:3500]}')
    try:
        out = await chat_json([{"role": "system", "content": sys},
                               {"role": "user", "content": user}],
                              max_tokens=300, temperature=0.1)
        ok = bool(out.get("ok"))
        issues = [str(x) for x in (out.get("issues") or [])][:6]
    except QwenError as e:
        logger.warning("[paper segment] critique failed, accepting draft: %s", e)
        ok, issues = True, []
    return {"critique": {"ok": ok, "issues": issues}}


def _after_critique(state: SegmentState) -> str:
    crit = state.get("critique") or {}
    if crit.get("ok"):
        return "done"
    if state.get("iters", 0) > MAX_REFINE:
        return "done"          # out of budget — return best effort
    if "writer_model_unavailable" in (crit.get("issues") or []):
        return "done"
    return "refine"


def build_graph():
    g = StateGraph(SegmentState)
    g.add_node("retrieve", _retrieve)
    g.add_node("write", _write)
    g.add_node("critique_step", _critique)
    g.set_entry_point("retrieve")
    g.add_edge("retrieve", "write")
    g.add_edge("write", "critique_step")
    g.add_conditional_edges("critique_step", _after_critique, {"refine": "write", "done": END})
    return g.compile()


async def run_segment(*, email: str, assignment_title: str, requirements: str,
                      section_title: str, section_intent: str = "",
                      prior_summary: str = "", scope: str = "all",
                      course_lms_id: str | None = None, feedback: str = "") -> dict:
    """Write one section. Returns
    {blocks, citations, grounding, critique, word_count}."""
    final = await build_graph().ainvoke({
        "email": email, "assignment_title": assignment_title,
        "requirements": requirements or "", "section_title": section_title,
        "section_intent": section_intent or "", "prior_summary": prior_summary or "",
        "scope": scope, "course_lms_id": course_lms_id, "feedback": feedback or "",
        "passages": [], "context": "", "draft": "", "critique": {}, "iters": 0,
        "grounding": "thin",
    })
    paras = _paragraphs(final.get("draft") or "")
    blocks = [{"type": "heading", "level": 2, "text": section_title}]
    blocks += [{"type": "paragraph", "text": p} for p in paras]
    citations = [{"material": p.get("material"), "course": p.get("course"),
                  "kind": p.get("kind", "course"), "father": p.get("father", ""),
                  "work": p.get("work", ""), "ref": p.get("ref", "")}
                 for p in (final.get("passages") or [])]
    return {
        "blocks": blocks,
        "citations": citations,
        "grounding": final.get("grounding", "thin"),
        "critique": final.get("critique", {}),
        "word_count": sum(len(p.split()) for p in paras),
    }
