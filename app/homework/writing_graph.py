"""Autonomous whole-paper writing graph (map-reduce + reflection).

Topology (after the molding graph has produced the framework that serves
as the plan):

PARENT:
    START -> prepare --(Send: one per section)--> [section subgraph]
    [section subgraph] -> compose -> global_critique
    global_critique --(approve | budget spent)--> END
    global_critique --(rework)--(Send: only flagged sections)--> [section subgraph] ...

SECTION SUBGRAPH (one instance per section; parallel where the LLM
backend allows concurrency):
    START -> retrieve -> grade
    grade --(insufficient & budget)--> refine_query -> retrieve   # relevance loop
    grade --(sufficient | rounds spent | nothing to retrieve)--> draft
    draft -> critique
    critique --(under-supported & budget)--> retrieve             # relevance loop
    critique --(revise & budget)--> draft                         # reflection loop
    critique --(approve | revisions spent)--> finalize -> END

Three loops, three budgets — the budgets are what keep a reflective graph
from running forever on a single-threaded LLM:
    retrieval_rounds  <= max_retrieval_rounds
    revisions         <= max_revisions
    compose_revisions <= max_compose_revisions

The run is autonomous, but its OUTPUT is one reviewable package per
section (`finalize`), so the parent endpoint can stage each as a commit
the student approves — autonomous power, commit-integrity preserved.

NOTE: `call_llm`/`search` are wired to the local Qwen client and the
homework retrieval helper.  With QWEN_CONCURRENCY=1 the Send fan-out
serialises on the inflight semaphore; the topology is already shaped to
run sections genuinely in parallel the moment batched concurrency (a 2nd
GPU) is available.
"""

from __future__ import annotations

import logging
import operator
import re
import uuid
from typing import Annotated, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

try:                                  # langgraph >= 0.2
    from langgraph.types import Send
except ImportError:                   # older
    from langgraph.constants import Send

from app.homework.doc_graph import _coursework_sources, _normalise_blocks
from app.homework.retrieval import ground
from app.qwen import QwenError, chat, chat_json

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# State                                                                        #
# --------------------------------------------------------------------------- #

class Section(TypedDict, total=False):
    id: str
    title: str
    goal: str            # what this section must accomplish (purpose + acceptance)
    queries: list[str]   # seed retrieval queries (from framework grounding)


class OverallState(TypedDict, total=False):
    email: str
    title: str
    assignment_lms_id: Optional[str]
    course_lms_id: Optional[str]
    constraints: dict
    sections: list[Section]
    existing_sources: list[dict]
    completed_sections: Annotated[list, operator.add]
    document: list[dict]                 # composed block list
    doc_new_sources: list[dict]          # works the final cite pass introduced
    global_critique: dict
    compose_revisions: int
    max_compose_revisions: int
    trace: Annotated[list, operator.add]


class SectionState(TypedDict, total=False):
    email: str
    title: str
    assignment_lms_id: Optional[str]
    course_lms_id: Optional[str]
    section: Section
    constraints: dict
    existing_sources: list[dict]
    # relevance loop
    sources: Annotated[list, operator.add]
    query: str
    relevance: dict
    retrieval_rounds: int
    max_retrieval_rounds: int
    # reflection loop
    draft_blocks: list[dict]
    new_sources: list[dict]
    critique: dict
    revisions: int
    max_revisions: int
    # output (shared key flows back to the parent)
    completed_sections: Annotated[list, operator.add]
    trace: Annotated[list, operator.add]


def _section_payload(section: Section, parent: OverallState) -> dict:
    """Fresh section-worker state for a Send dispatch."""
    queries = section.get("queries") or [section.get("goal") or section.get("title") or ""]
    return {
        "email": parent["email"],
        "title": parent.get("title") or "",
        "assignment_lms_id": parent.get("assignment_lms_id"),
        "course_lms_id": parent.get("course_lms_id"),
        "section": section,
        "constraints": parent.get("constraints") or {},
        "existing_sources": parent.get("existing_sources") or [],
        "sources": [],
        "query": queries[0] or section.get("title") or "",
        "retrieval_rounds": 0,
        "max_retrieval_rounds": 2,
        "revisions": 0,
        "max_revisions": 2,   # draft (1) + one revision (2)
        "draft_blocks": [],
        "new_sources": [],
        "trace": [],
    }


# --------------------------------------------------------------------------- #
# Section subgraph nodes                                                       #
# --------------------------------------------------------------------------- #

async def retrieve_node(state: SectionState) -> dict:
    _ctx, citations = await ground(
        email=state["email"], query=state.get("query") or state["section"].get("title") or "",
        assignment_lms_id=state.get("assignment_lms_id"),
        course_lms_id=state.get("course_lms_id"), top_k=6)
    cw = _coursework_sources(citations)
    return {"sources": cw, "retrieval_rounds": state.get("retrieval_rounds", 0) + 1,
            "trace": [f"[{state['section']['id']}] retrieve: {len(cw)} materials"]}


async def grade_node(state: SectionState) -> dict:
    sources = state.get("sources") or []
    if not sources:
        # Nothing in the corpus to retrieve — proceed and let the model write
        # from its own knowledge (it can still cite known works).
        return {"relevance": {"sufficient": True, "gaps": ""}}
    blob = "\n".join(f"- {s['title']}: {s.get('excerpt','')[:200]}" for s in sources[:8])
    system = ("/no_think\nYou judge whether a corpus covers a section's goal. "
              'Output ONLY {"sufficient": bool, "gaps": "<what is missing, short>"}.')
    user = (f"Section goal: {state['section'].get('goal','')}\n\n"
            f"Retrieved material:\n{blob}\n\nReturn ONLY the JSON.")
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=300, temperature=0.1)
        rel = {"sufficient": bool(b.get("sufficient", True)),
               "gaps": str(b.get("gaps") or "")} if isinstance(b, dict) else {"sufficient": True, "gaps": ""}
    except QwenError:
        rel = {"sufficient": True, "gaps": ""}
    return {"relevance": rel}


async def refine_query_node(state: SectionState) -> dict:
    gaps = (state.get("relevance") or {}).get("gaps", "")
    try:
        q = await chat(
            [{"role": "system", "content": "/no_think\nRewrite the search query to close the gaps. Return ONLY the query."},
             {"role": "user", "content": f"Goal: {state['section'].get('goal','')}\nCurrent query: {state.get('query','')}\nGaps: {gaps}"}],
            max_tokens=60, temperature=0.3)
        q = (q or "").strip().splitlines()[0][:200] if q else state.get("query", "")
    except QwenError:
        q = state.get("query", "")
    return {"query": q or state.get("query", ""), "trace": [f"[{state['section']['id']}] refine_query"]}


async def draft_node(state: SectionState) -> dict:
    sec = state["section"]
    sources = state.get("sources") or []
    crit = state.get("critique")
    src_lines = "\n".join(
        f"  - id={s['id']} | \"{s['title']}\"\n      excerpt: {s.get('excerpt','')}"
        for s in sources) or "  (no course materials — write from your own knowledge)"
    style = (state.get("constraints") or {}).get("citation_style", "MLA")
    has_cw = bool(sources)
    system = (
        "/no_think\n"
        "You write ONE section of an academic paper, grounded in and CITED to "
        "the student's own course materials. Block types: paragraph, bullet, "
        "number, quote. Inline: **bold**, *italic*, and citation tokens.\n\n"
        "CITATIONS — REQUIRED AND DENSE:\n"
        " • The course materials below are your evidence. Build the section "
        "FROM them: every substantive claim must be supported by a citation to "
        "one of them by its id — [[cite:ID|locator]] (locator = page/section "
        "if known). Use the EXACT ids given.\n"
        " • Aim for at least one citation in EVERY paragraph; quote the "
        "material directly in \"quotation marks\" where it makes the point.\n"
        + (" • Course materials ARE provided — cite THEM. Do NOT substitute "
           "outside or canonical works, and do NOT write from generic "
           "knowledge; stay on the topic the materials are about.\n"
           if has_cw else
           " • No course materials were retrieved for this section. Write from "
           "canonical works you genuinely know, give each a short ref id, cite "
           "it [[cite:ref|loc]], and record it in new_sources.\n")
        + " • Never invent a source.\n"
        "Output ONLY JSON: {\"blocks\":[{\"type\":string,\"text\":string}], "
        "\"new_sources\":[{\"ref\":string,\"type\":string,\"authors\":[{\"family\",\"given\"}],"
        "\"title\":string,\"container\":string,\"publisher\":string,\"place\":string,"
        "\"year\":string,\"url\":string}]}. No section heading. No code fences."
    )
    revise = ""
    if crit:
        revise = (f"\nThis is a REVISION. Address the critique while staying faithful "
                  f"to sources:\n{crit.get('notes','')}\n")
    cite_rule = ("These course materials are the ONLY sources you may cite — "
                 "cite them by their exact ids, densely (≥1 per paragraph).\n"
                 if has_cw else "")
    user = (
        f"Section: {sec.get('title','')}\nGoal: {sec.get('goal','')}\n"
        f"Citation style: {style}\nConstraints: {state.get('constraints') or {}}\n"
        f"{revise}\n"
        f"Course materials (quote + cite by id):\n{src_lines}\n\n"
        f"{cite_rule}"
        "Write the section now, grounded in and citing those materials. "
        "Return ONLY the JSON object.")
    blocks, new_sources = state.get("draft_blocks") or [], state.get("new_sources") or []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=1800, temperature=0.4)
        if isinstance(b, dict):
            nb = _normalise_blocks(b.get("blocks"))
            if nb:
                blocks = nb
            ns = [s for s in (b.get("new_sources") or [])
                  if isinstance(s, dict) and (s.get("title") or s.get("ref"))]
            new_sources = ns
    except QwenError as e:
        logger.warning("writing draft failed: %s", e)
    return {"draft_blocks": blocks, "new_sources": new_sources,
            "revisions": state.get("revisions", 0) + 1,
            "trace": [f"[{sec['id']}] draft: {len(blocks)} blocks"]}


async def critique_node(state: SectionState) -> dict:
    blocks = state.get("draft_blocks") or []
    text = "\n".join(b.get("text", "") for b in blocks)[:2400]
    system = ("/no_think\nYou grade a draft section on coherence, voice, and SOURCE "
              "FIDELITY (claims supported by cited sources). Output ONLY "
              '{"verdict":"approve|revise","under_supported":bool,"notes":"<short>"}.')
    user = (f"Section goal: {state['section'].get('goal','')}\n\nDraft:\n{text}\n\nReturn ONLY the JSON.")
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=300, temperature=0.2)
        crit = ({"verdict": str(b.get("verdict") or "approve"),
                 "under_supported": bool(b.get("under_supported")),
                 "notes": str(b.get("notes") or "")} if isinstance(b, dict)
                else {"verdict": "approve", "under_supported": False, "notes": ""})
    except QwenError:
        crit = {"verdict": "approve", "under_supported": False, "notes": ""}
    # Deterministic citation-density floor: if coursework WAS available but the
    # draft barely cites it, force a revision regardless of the LLM's verdict —
    # this is exactly the failure that produced an off-topic, uncited draft.
    cw_ids = {s.get("id") for s in (state.get("sources") or []) if s.get("id")}
    if cw_ids:
        cited = set(re.findall(r"\[\[cite:([^\|\]]+)", text))
        cw_cites = len(cited & cw_ids)
        paragraphs = max(1, sum(1 for b in blocks if (b.get("text") or "").strip()))
        if cw_cites < max(2, paragraphs):
            crit["verdict"] = "revise"
            crit["under_supported"] = True
            crit["notes"] = (crit.get("notes", "") + " UNDER-CITED: only "
                             f"{cw_cites} citation(s) to the provided course "
                             "materials across " + str(paragraphs) + " paragraphs. "
                             "Cite the course materials by their exact ids, at "
                             "least once per paragraph, quoting where it helps.").strip()
    return {"critique": crit, "trace": [f"[{state['section']['id']}] critique: {crit['verdict']}"]}


def finalize_node(state: SectionState) -> dict:
    sec = state["section"]
    pkg = {
        "id": sec["id"],
        "title": sec.get("title", ""),
        "goal": sec.get("goal", ""),
        "blocks": state.get("draft_blocks") or [],
        "new_sources": state.get("new_sources") or [],
        "coursework": state.get("sources") or [],   # cw-* records cited in this section
        "message": f"Draft {sec.get('title', 'section')}",
    }
    return {"completed_sections": [pkg]}


def _route_after_grade(state: SectionState):
    rel = state.get("relevance") or {}
    if rel.get("sufficient") or state.get("retrieval_rounds", 0) >= state.get("max_retrieval_rounds", 2):
        return "draft"
    return "refine"


def _route_after_critique(state: SectionState):
    if state.get("revisions", 0) >= state.get("max_revisions", 1):
        return "done"
    crit = state.get("critique") or {}
    if crit.get("under_supported") and state.get("retrieval_rounds", 0) < state.get("max_retrieval_rounds", 2):
        return "more_sources"
    if crit.get("verdict") == "approve":
        return "done"
    return "revise"


def _build_section_subgraph():
    s = StateGraph(SectionState)
    s.add_node("retrieve", retrieve_node)
    s.add_node("grade", grade_node)
    s.add_node("refine_query", refine_query_node)
    s.add_node("draft", draft_node)
    s.add_node("reflect", critique_node)
    s.add_node("finalize", finalize_node)
    s.add_edge(START, "retrieve")
    s.add_edge("retrieve", "grade")
    s.add_conditional_edges("grade", _route_after_grade,
                            {"draft": "draft", "refine": "refine_query"})
    s.add_edge("refine_query", "retrieve")
    s.add_edge("draft", "reflect")
    s.add_conditional_edges("reflect", _route_after_critique,
                            {"revise": "draft", "more_sources": "retrieve", "done": "finalize"})
    s.add_edge("finalize", END)
    return s.compile()


_SECTION_APP = _build_section_subgraph()


async def write_section_node(state: SectionState) -> dict:
    """Parent node wrapping the section subgraph.  Receives a Send payload
    (one section's worker state) and returns ONLY the parent's reducer keys
    — so fanned-out sections never collide on shared scalar keys."""
    try:
        result = await _SECTION_APP.ainvoke(dict(state), {"recursion_limit": 50})
    except Exception as e:
        logger.warning("write_section failed for %s: %s",
                       (state.get("section") or {}).get("id"), e)
        return {"completed_sections": [], "trace": [f"section error: {e}"]}
    return {"completed_sections": result.get("completed_sections") or [],
            "trace": result.get("trace") or []}


# --------------------------------------------------------------------------- #
# Parent nodes                                                                 #
# --------------------------------------------------------------------------- #

def prepare_node(state: OverallState) -> dict:
    return {"compose_revisions": 0, "max_compose_revisions": 2,  # compose (1) + one rework (2)
            "trace": [f"prepare: {len(state.get('sections') or [])} sections"]}


def compose_node(state: OverallState) -> dict:
    # Deterministic assembly (no rewrite) — preserves section fidelity; the
    # global critique flags coherence issues for targeted rework.
    latest = {}
    for sec in state.get("completed_sections") or []:
        latest[sec["id"]] = sec
    order = [s["id"] for s in state.get("sections") or []]
    document: list[dict] = []
    for sid in order:
        sec = latest.get(sid)
        if not sec:
            continue
        document.append({"id": f"b-{uuid.uuid4().hex[:8]}", "type": "heading",
                         "level": 2, "text": sec["title"]})
        document.extend(sec.get("blocks") or [])
    return {"document": document,
            "compose_revisions": state.get("compose_revisions", 0) + 1,
            "trace": [f"compose: {len(document)} blocks from {len(latest)} sections"]}


async def global_critique_node(state: OverallState) -> dict:
    blocks = state.get("document") or []
    text = "\n".join(f"[{b.get('type')}] {b.get('text','')}" for b in blocks)[:4000]
    titles = [s["title"] for s in state.get("sections") or []]
    system = ("/no_think\nYou review a full draft for coherence, voice consistency, "
              "and argument flow across sections. Identify sections that need "
              "rework. Output ONLY {\"verdict\":\"approve|rework\",\"rework_ids\":"
              "[\"<section title>\",...],\"notes\":\"<short>\"}.")
    user = (f"Section titles: {titles}\n\nDocument:\n{text}\n\nReturn ONLY the JSON.")
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=400, temperature=0.2)
        crit = ({"verdict": str(b.get("verdict") or "approve"),
                 "rework_ids": [str(x) for x in (b.get("rework_ids") or [])],
                 "notes": str(b.get("notes") or "")} if isinstance(b, dict)
                else {"verdict": "approve", "rework_ids": [], "notes": ""})
    except QwenError:
        crit = {"verdict": "approve", "rework_ids": [], "notes": ""}
    return {"global_critique": crit, "trace": [f"global_critique: {crit['verdict']}"]}


async def cite_node(state: OverallState) -> dict:
    """Final whole-document citation pass — inserts citation tokens for works
    the prose names/quotes (the model's own knowledge + any existing sources)
    and records new works.  One call over the assembled draft."""
    blocks = state.get("document") or []
    existing = state.get("existing_sources") or []
    existing_lines = "\n".join(
        f"  - id={s.get('id')} | {s.get('title') or ''}" for s in existing if s.get("id")) or "  (none)"
    numbered = "\n".join(
        f"[{i}] ({b.get('type','paragraph')}) {b.get('text','')}"
        for i, b in enumerate(blocks))
    system = (
        "/no_think\n"
        "You add citations to a drafted paper. Return the SAME blocks with "
        "citation tokens inserted where a source is used — do not otherwise "
        "rewrite the prose. For any canonical work the text names, discusses, "
        "or quotes that is not already a listed source, cite it from your "
        "knowledge: pick a short ref id, add [[cite:ref|loc]], and record it in "
        "new_sources. Reuse an existing source id when it fits. Never invent a "
        "source that does not exist.\n"
        "Output ONLY JSON: {\"blocks\":[{\"type\":string,\"level\":int?,\"text\":string}],"
        "\"new_sources\":[{\"ref\":string,\"type\":string,\"authors\":[{\"family\",\"given\"}],"
        "\"title\":string,\"container\":string,\"publisher\":string,\"place\":string,"
        "\"year\":string,\"url\":string}]}. No code fences."
    )
    user = (f"Existing sources:\n{existing_lines}\n\nDraft blocks:\n{numbered}\n\n"
            "Return the blocks with citation tokens + any new_sources.")
    cited, new_sources = blocks, []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=2600, temperature=0.2)
        if isinstance(b, dict):
            nb = _normalise_blocks(b.get("blocks"))
            if nb and len(nb) == len(blocks):
                cited = nb
            new_sources = [s for s in (b.get("new_sources") or [])
                           if isinstance(s, dict) and (s.get("title") or s.get("ref"))]
    except QwenError as e:
        logger.warning("writing cite pass failed: %s", e)
    return {"document": cited, "doc_new_sources": new_sources,
            "trace": [f"cite: {len(new_sources)} works"]}


def _dispatch_sections(state: OverallState):
    return [Send("write_section", _section_payload(s, state)) for s in state.get("sections") or []]


def _route_after_global(state: OverallState):
    crit = state.get("global_critique") or {}
    if (state.get("compose_revisions", 0) >= state.get("max_compose_revisions", 2)
            or crit.get("verdict") == "approve"):
        return "cite"
    # Map rework titles back to section objects and re-dispatch only those.
    by_title = {s["title"].strip().lower(): s for s in state.get("sections") or []}
    rework = [by_title[t.strip().lower()] for t in crit.get("rework_ids", [])
              if t.strip().lower() in by_title]
    if not rework:
        return "cite"
    return [Send("write_section", _section_payload(s, state)) for s in rework]


def _build_parent():
    g = StateGraph(OverallState)
    g.add_node("prepare", prepare_node)
    g.add_node("write_section", write_section_node)
    g.add_node("compose", compose_node)
    g.add_node("review", global_critique_node)
    g.add_node("cite", cite_node)
    g.add_edge(START, "prepare")
    g.add_conditional_edges("prepare", _dispatch_sections, ["write_section"])
    g.add_edge("write_section", "compose")
    g.add_edge("compose", "review")
    g.add_conditional_edges("review", _route_after_global, ["write_section", "cite"])
    g.add_edge("cite", END)
    return g.compile()


_GRAPH = _build_parent()


# --------------------------------------------------------------------------- #
# Public entry point                                                           #
# --------------------------------------------------------------------------- #

def _sections_from_framework(framework: dict) -> list[Section]:
    out: list[Section] = []
    for s in (framework or {}).get("sections", []):
        goal_bits = [s.get("purpose", "")]
        if s.get("must_include"):
            goal_bits.append("Must include: " + "; ".join(s["must_include"]))
        if s.get("acceptance"):
            goal_bits.append("Done when: " + "; ".join(s["acceptance"]))
        out.append({
            "id": s.get("id") or f"sec-{uuid.uuid4().hex[:6]}",
            "title": s.get("title", ""),
            "goal": " ".join(b for b in goal_bits if b).strip(),
            "queries": (s.get("grounding") or []) + [s.get("title", "")],
        })
    return out


async def run_draft(*, email: str, title: str, framework: dict,
                    assignment_lms_id: str | None, course_lms_id: str | None,
                    existing_sources: list[dict], citation_style: str = "mla",
                    progress_cb=None) -> dict:
    """Autonomously draft the whole paper from its molded framework.

    Streams progress (the growing trace) to `progress_cb(list[str])` as the
    graph advances.  Returns {sections, new_sources, coursework_sources,
    document, global_critique, trace} — each section package is shaped to be
    staged as a reviewable commit by the caller."""
    sections = _sections_from_framework(framework)
    if not sections:
        return {"sections": [], "new_sources": [], "coursework_sources": [],
                "document": [], "global_critique": {}, "trace": ["no framework sections"]}
    final: OverallState = {}
    async for snap in _GRAPH.astream({
        "email": email, "title": title,
        "assignment_lms_id": assignment_lms_id, "course_lms_id": course_lms_id,
        "constraints": {"citation_style": citation_style.upper()},
        "sections": sections,
        "existing_sources": existing_sources or [],
        "completed_sections": [],
        "trace": [],
    }, {"recursion_limit": 100}, stream_mode="values"):
        final = snap
        if progress_cb and snap.get("trace"):
            try:
                progress_cb(list(snap["trace"]))
            except Exception:
                pass

    # Split the final (cited) document back into one package per section, by
    # heading — so the caller can stage each as a reviewable commit. new_sources
    # collected from per-section drafts + the whole-doc cite pass.
    document = final.get("document") or []
    per_section: list[dict] = []
    cur = None
    for b in document:
        if b.get("type") == "heading":
            if cur:
                per_section.append(cur)
            cur = {"title": b.get("text", ""), "blocks": [],
                   "message": f"Draft {b.get('text', 'section')}"}
        elif cur is not None:
            cur["blocks"].append(b)
    if cur:
        per_section.append(cur)

    new_sources: list[dict] = list(final.get("doc_new_sources") or [])
    coursework: dict[str, dict] = {}
    for sec in final.get("completed_sections") or []:
        new_sources.extend(sec.get("new_sources") or [])
        for cw in sec.get("coursework") or []:
            if cw.get("id"):
                coursework.setdefault(cw["id"], cw)

    return {
        "sections": per_section,
        "new_sources": new_sources,
        "coursework_sources": list(coursework.values()),
        "document": document,
        "global_critique": final.get("global_critique") or {},
        "trace": final.get("trace") or [],
    }
