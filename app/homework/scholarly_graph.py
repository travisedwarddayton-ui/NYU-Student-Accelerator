"""The scholarly writing process, as a LangGraph.

A graduate writer does not "answer requests" — they advance an ARGUMENT.
This graph makes that the spine: a persistent argument model (the research
question, the thesis and its stakes, the claim structure, a tiered evidence
ledger, counterarguments, the gap in the scholarly conversation, and a
critique log) that every move reads and updates. The point is coherence
across the whole project, not turn-by-turn reactions.

Per turn:

    load_project → interpret ─move─┬ thesis     → develop_thesis ─────────────┐
                                   ├ argument   → map_argument ───────────────┤
                                   ├ evidence   → gather_evidence ────────────┤
                                   ├ draft      → retrieve → draft_argued →    │
                                   │             interrogate → revise ────────┤
                                   ├ counter    → counterargument ────────────┤
                                   ├ situate    → situate ────────────────────┤
                                   ├ critique   → interrogate_existing ───────┤
                                   ├ coherence  → coherence ──────────────────┤
                                   ├ operation  → operation ──────────────────┤
                                   ├ coach      → coach_turn ─────────────────┤
                                   └ discuss    → discuss ────────────────────┘
                                                       ↓
                                            assess_state → persist_project → END

The scholarly moves (each a real intellectual operation):
  · develop_thesis  — forge an ARGUABLE thesis with stakes, not a topic/fact.
  · map_argument    — decompose the thesis into claims + the warrant each needs.
  · gather_evidence — TIERED retrieval (coursework → scholarly → web), assess
                      each source's relevance/credibility, map to claims.
  · draft_argued    — draft a section AS AN ARGUMENT: claim → cited evidence →
                      explicit warrant → significance.
  · interrogate     — adversarial self-critique: evidence sufficiency, warrant
                      explicitness, counterargument, critical use of sources,
                      logical gaps, originality.
  · revise          — apply the critique.
  · counterargument — surface the strongest objection and rebut it.
  · situate         — position the thesis in the scholarly conversation (the gap).
  · coherence       — thesis ↔ claims ↔ evidence; orphan claims/evidence,
                      through-line, transitions.

assess_state recomputes the next scholarly moves deterministically (claims
with no evidence, sections undrafted, unaddressed objections, unresolved
critiques) so Dio leads the writer to the next real move.

Returns the dict the API consumes: {reply, staged_commit, coursework_sources,
coach_state, project, next_moves, trace}.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.homework.cite_finder import find_citations
from app.homework.doc_graph import (_coursework_sources, _doc_to_text,
                                     _normalise_blocks, _normalise_ops)
from app.homework.retrieval import ground
from app.neo4j_driver import get_student_graph
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────
# The argument model (persisted on the doc as project_json)
# ─────────────────────────────────────────────────────────────────────────
def _empty_project() -> dict:
    return {
        "research_question": "",
        "thesis": "",
        "significance": "",          # the stakes / "so what" / contribution
        "claims": [],                # [{id, claim, warrant, evidence:[eid], status, section}]
        "evidence": [],              # [{id, source_id, tier, citation, what_it_shows, supports:[cid], credibility}]
        "counterarguments": [],      # [{objection, response, addressed}]
        "conversation": "",          # how the thesis sits in the scholarly field (the gap)
        "section_plan": [],          # [{title, purpose, claim_ids, drafted}]
        "critique_log": [],          # [{dimension, finding, section, resolved}]
        "next_moves": [],
        "turns": 0,
    }


def _norm(s) -> str:
    return " ".join(str(s or "").lower().split())


# Idempotent merge-by-key helpers — the argument model must converge, not
# accumulate, when a move is re-run (10k students, retries, refinements).
def _merge_claims(existing: list[dict], new: list[dict]) -> list[dict]:
    """Union by claim text; existing claims keep their id + evidence."""
    out = list(existing or [])
    seen = {_norm(c.get("claim")) for c in out}
    for c in new or []:
        k = _norm(c.get("claim"))
        if k and k not in seen:
            out.append(c); seen.add(k)
    return out


def _merge_evidence(existing: list[dict], new: list[dict]) -> list[dict]:
    """Dedupe by source id (or citation text) so re-gathering can't duplicate."""
    out = list(existing or [])
    seen = {e.get("source_id") for e in out if e.get("source_id")} | \
           {_norm(e.get("citation")) for e in out}
    added = []
    for e in new or []:
        k = e.get("source_id") or _norm(e.get("citation"))
        if k and k not in seen:
            out.append(e); added.append(e)
            seen.add(e.get("source_id")); seen.add(_norm(e.get("citation")))
    return out, added


def _merge_unique(existing: list[dict], item: dict, key_fields: tuple) -> list[dict]:
    out = list(existing or [])
    key = tuple(_norm(item.get(f)) for f in key_fields)
    if key not in {tuple(_norm(x.get(f)) for f in key_fields) for x in out}:
        out.append(item)
    return out


def _load_project(email: str, doc_id: str) -> dict:
    try:
        rows = get_student_graph(email).query(
            "MATCH (d:HomeworkDoc {doc_id:$id}) RETURN d.project_json", {"id": doc_id}
        ).result_set or []
        if rows and rows[0][0]:
            p = json.loads(rows[0][0])
            if isinstance(p, dict):
                return {**_empty_project(), **p}
    except Exception as e:
        logger.debug("project load failed: %s", e)
    return _empty_project()


def _save_project(email: str, doc_id: str, project: dict) -> None:
    try:
        get_student_graph(email).query(
            "MATCH (d:HomeworkDoc {doc_id:$id}) SET d.project_json = $j, d.updated_at = timestamp()",
            {"id": doc_id, "j": json.dumps(project)[:400000]})
    except Exception as e:
        logger.debug("project save failed: %s", e)


# ─────────────────────────────────────────────────────────────────────────
# State
# ─────────────────────────────────────────────────────────────────────────
class ScholarState(TypedDict, total=False):
    # inputs
    email: str
    doc_id: str
    message: str
    title: str
    blocks: list[dict]
    history: list[dict]
    assignment_lms_id: Optional[str]
    assignment_title: Optional[str]
    course_lms_id: Optional[str]
    framework: Optional[dict]
    sources: list[dict]
    citation_style: str
    coach_spec: Optional[dict]
    coach_state: Optional[dict]
    suppress_commit: bool

    # the argument model
    project: dict

    # working
    move: str
    target_section: str
    evidence_ctx: str
    coursework: list[dict]
    draft_blocks: list[dict]
    critique: dict

    # outputs
    reply: str
    staged_commit: Optional[dict]
    coursework_sources: list[dict]
    coach_state_out: Optional[dict]
    trace: list[str]


def _sections(state: ScholarState) -> list[str]:
    fw = state.get("framework") or {}
    plan = (state.get("project") or {}).get("section_plan") or []
    titles = [s.get("title") for s in (fw.get("sections") or []) if isinstance(s, dict) and s.get("title")]
    titles += [s.get("title") for s in plan if isinstance(s, dict) and s.get("title") and s.get("title") not in titles]
    return titles


def _project_digest(p: dict) -> str:
    """A compact view of the argument model for prompts."""
    lines = []
    if p.get("research_question"):
        lines.append(f"Research question: {p['research_question']}")
    lines.append(f"Thesis: {p.get('thesis') or '(not yet forged)'}")
    if p.get("significance"):
        lines.append(f"Stakes: {p['significance']}")
    if p.get("conversation"):
        lines.append(f"Scholarly gap: {p['conversation']}")
    if p.get("claims"):
        lines.append("Claims:")
        for c in p["claims"][:8]:
            ev = len(c.get("evidence") or [])
            lines.append(f"  - [{c.get('status','?')}] {c.get('claim','')[:90]} (evidence: {ev})")
    if p.get("evidence"):
        lines.append("Evidence ledger:")
        for e in p["evidence"][:8]:
            lines.append(f"  - (tier {e.get('tier','?')}) {e.get('what_it_shows','')[:80]} [{e.get('citation','')[:40]}]")
    if p.get("counterarguments"):
        lines.append("Counterarguments: " + "; ".join(
            f"{co.get('objection','')[:60]}{'✓' if co.get('addressed') else '✗'}" for co in p["counterarguments"][:4]))
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────
# load + interpret
# ─────────────────────────────────────────────────────────────────────────
async def load_project_node(state: ScholarState) -> dict:
    return {"project": _load_project(state["email"], state["doc_id"]),
            "trace": ["load_project"]}


_MOVES = ("advance", "thesis", "argument", "evidence", "draft", "counter",
          "situate", "critique", "coherence", "operation", "coach", "discuss")


def _next_move_key(p: dict) -> str:
    """The next scholarly move to PERFORM, derived from the project's gaps.
    This is the proactive spine — 'advance' routes here, and the graph then
    executes whatever the argument still needs."""
    if not p.get("thesis"):
        return "thesis"
    if not p.get("claims"):
        return "argument"
    if any(len(c.get("evidence") or []) < 2 for c in p["claims"]):
        return "evidence"
    if not p.get("conversation"):
        return "situate"
    if not any(co.get("addressed") for co in p.get("counterarguments", [])):
        return "counter"
    undrafted = [s for s in p.get("section_plan", []) if not s.get("drafted")]
    if undrafted:
        return "draft"
    return "coherence"


async def interpret_node(state: ScholarState) -> dict:
    if state.get("suppress_commit"):
        return {"move": "discuss", "trace": ["interpret · discuss (suppress)"]}
    coached = bool(state.get("coach_spec"))
    p = state.get("project") or {}
    system = (
        "/no_think\n"
        "You route ONE turn in a graduate-level scholarly writing session and "
        "name the scholarly MOVE it calls for. Output ONLY JSON: "
        '{"move": "<one of '
        'advance|thesis|argument|evidence|draft|counter|situate|critique|'
        'coherence|operation|coach|discuss>", "section": "<section title if the '
        'move targets one, else empty>"}.\n'
        "Moves:\n"
        " • advance   — the student wants to MOVE THE PAPER FORWARD: 'what's "
        "next', 'keep going', 'do the next step', 'continue', 'help me make "
        "progress'. You will pick and PERFORM the next scholarly move.\n"
        " • thesis    — forge/sharpen the research question or central thesis.\n"
        " • argument  — map or refine the structure of claims supporting the thesis.\n"
        " • evidence  — find/assess sources for a claim or the topic.\n"
        " • draft     — write a section as an argument (claim+evidence+warrant).\n"
        " • counter   — surface or answer a counterargument/objection.\n"
        " • situate   — position the thesis in the scholarly conversation.\n"
        " • critique  — interrogate/critique existing draft for rigor.\n"
        " • coherence — check the whole argument hangs together.\n"
        " • operation — an explicit command to set the title/style/sections.\n"
        + ("  • coach    — the student is giving their OWN reflection/experience "
           "(reflective deliverable).\n" if coached else "")
        + " • discuss   — a question or chat with no change to the paper.\n"
        "An explicit command (set/create the title, switch style, add a section) "
        "is operation. A request to 'write/draft' a section is draft. A vague "
        "'help me start' with no thesis yet is thesis."
    )
    user = (
        f"Deliverable: {'reflective (coached)' if coached else 'scholarly paper'}\n"
        f"Thesis so far: {p.get('thesis') or '(none)'}\n"
        f"Sections: {_sections(state) or '(none)'}\n"
        f"Student says: {state.get('message')}\n\nReturn ONLY the JSON."
    )
    move = "thesis" if not p.get("thesis") and not coached else ("coach" if coached else "discuss")
    section = ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=60, temperature=0)
        if isinstance(b, dict):
            if b.get("move") in _MOVES:
                move = b["move"]
            section = str(b.get("section") or "").strip()
    except QwenError as e:
        logger.debug("interpret failed: %s", e)
    if move == "coach" and not coached:
        move = "draft"
    return {"move": move, "target_section": section,
            "trace": [f"interpret · {move}" + (f" → {section}" if section else "")]}


def _route(state: ScholarState) -> str:
    move = state.get("move") or "discuss"
    # 'advance' is the proactive spine: perform whatever the argument needs next.
    if move == "advance":
        return _next_move_key(state.get("project") or {})
    return move


# ─────────────────────────────────────────────────────────────────────────
# scholarly moves
# ─────────────────────────────────────────────────────────────────────────
async def _ground(state: ScholarState, query: str, k: int = 6):
    try:
        return await ground(email=state["email"], query=query,
                            assignment_lms_id=state.get("assignment_lms_id"),
                            course_lms_id=state.get("course_lms_id"), top_k=k)
    except Exception:
        return "", []


def _topic(state: ScholarState) -> str:
    """What the student is actually writing about — from the (student-set)
    title, the assignment, their thesis, and the conversation — so moves
    anchor on the real topic, not a generic course theme."""
    bits: list[str] = []
    t = (state.get("title") or "").strip()
    if t and t.lower() not in ("untitled document", "untitled", ""):
        bits.append(t)
    if (state.get("assignment_title") or "").strip():
        bits.append(state["assignment_title"].strip())
    if (state.get("project") or {}).get("thesis"):
        bits.append(state["project"]["thesis"])
    for h in reversed(state.get("history") or []):
        if h.get("role") == "user" and h.get("content"):
            bits.append(str(h["content"])[:140])
        if len(bits) >= 5:
            break
    if state.get("message"):
        bits.append(state["message"])
    return " — ".join(dict.fromkeys(b for b in bits if b))[:400]


def _recent(state: ScholarState, n: int = 4) -> str:
    out = []
    for h in (state.get("history") or [])[-n:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            out.append(f"{h['role']}: {str(h['content'])[:160]}")
    return "\n".join(out)


async def develop_thesis_node(state: ScholarState) -> dict:
    p = dict(state["project"])
    topic = _topic(state)
    ctx, _ = await _ground(state, topic, k=6)
    system = (
        "/no_think\n"
        "You are the student's scholarly writing partner. PROACTIVELY forge a "
        "strong, ARGUABLE thesis for THEIR paper — one contestable claim with "
        "clear stakes — ON THE TOPIC THEY ARE WRITING ABOUT (use the title, the "
        "conversation, and the course material; do NOT drift to a generic "
        "course theme). Do not ask them to forge one and do not hand back a "
        "question — GIVE them a committed thesis they can use or push back on. "
        "State it as ONE declarative sentence, grounded in the material, then "
        "one line on why it's arguable and what's at stake. Speak to 'you'.\n"
        "Output ONLY JSON: {\"thesis\": \"<REQUIRED: the committed arguable "
        "claim, one declarative sentence — never a question>\", "
        "\"research_question\": \"<the underlying inquiry>\", \"significance\": "
        "\"<the stakes>\", \"reply\": \"<present the thesis to them + why it's "
        "arguable, 2-3 sentences>\"}"
    )
    user = (f"Paper topic: {topic}\n"
            f"Recent conversation:\n{_recent(state) or '(none)'}\n\n"
            f"Course material:\n{ctx[:2000]}\n\n"
            f"Current thesis: {p.get('thesis') or '(none yet)'}\n"
            f"Student says: {state.get('message')}\n\nReturn ONLY the JSON.")
    reply, thesis = "", ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=500, temperature=0.4)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
            thesis = str(b.get("thesis") or "").strip()
            if thesis and not thesis.endswith("?"):
                p["thesis"] = thesis
            for k in ("research_question", "significance"):
                if str(b.get(k) or "").strip():
                    p[k] = str(b[k]).strip()
    except QwenError as e:
        logger.warning("develop_thesis failed: %s", e)
    # Proactive: the move is to PRODUCE a thesis — make sure one is committed so
    # the project advances (and the next move isn't 'forge a thesis' again).
    if not p.get("thesis"):
        p["thesis"] = thesis or (reply.split(".")[0].strip() if reply else "")
    if not reply and p.get("thesis"):
        reply = f"Here's a thesis to work from: {p['thesis']}"
    return {"project": p, "reply": reply or "Let's forge your thesis.",
            "staged_commit": None, "coursework_sources": [], "trace": ["develop_thesis · committed"]}


async def map_argument_node(state: ScholarState) -> dict:
    p = dict(state["project"])
    system = (
        "/no_think\n"
        "Decompose the thesis into the ORDERED claims a reader must accept to "
        "be persuaded. For each claim give the WARRANT (the reasoning that "
        "links evidence to the claim) and what KIND of evidence it needs. Don't "
        "invent evidence. Output ONLY JSON: {\"reply\": \"<2-4 sentences "
        "explaining the argument's spine>\", \"claims\": [{\"claim\": str, "
        "\"warrant\": str, \"needs\": \"<evidence this claim requires>\"}]}"
    )
    user = (f"Thesis: {p.get('thesis')}\nStakes: {p.get('significance')}\n"
            f"Existing claims: {[c.get('claim') for c in p.get('claims',[])]}\n"
            f"Student says: {state.get('message')}\n\nReturn ONLY the JSON.")
    reply = ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=900, temperature=0.4)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
            claims = []
            for c in (b.get("claims") or []):
                if isinstance(c, dict) and c.get("claim"):
                    claims.append({"id": f"c-{uuid.uuid4().hex[:6]}", "claim": str(c["claim"]),
                                   "warrant": str(c.get("warrant") or ""),
                                   "needs": str(c.get("needs") or ""),
                                   "evidence": [], "status": "unsupported", "section": ""})
            # Idempotent: union by claim text, preserving any existing claim's
            # id + evidence — re-mapping converges instead of orphaning evidence.
            p["claims"] = _merge_claims(p.get("claims"), claims)
    except QwenError as e:
        logger.warning("map_argument failed: %s", e)
    return {"project": p, "reply": reply or "Here's the argument's spine.",
            "staged_commit": None, "coursework_sources": [], "trace": ["map_argument"]}


async def gather_evidence_node(state: ScholarState) -> dict:
    """TIERED evidence: coursework (1) → scholarly (2) → web (3), assessed and
    mapped to the claims."""
    p = dict(state["project"])
    # Convergence (idempotency): only gather for claims that still NEED
    # evidence, and stop once the ledger is full enough — so re-running this
    # move reaches a fixed point instead of accumulating (web search is
    # inherently non-deterministic; this bounds it).
    claims = p.get("claims", [])
    under = [c for c in claims if len(c.get("evidence") or []) < 2]
    cap = max(8, 2 * len(claims))
    if claims and (not under or len(p.get("evidence", [])) >= cap):
        return {"project": p,
                "reply": "You have enough sources gathered for the claims that "
                         "need them — let's put them to work in a draft, or "
                         "pressure-test the argument.",
                "staged_commit": None, "coursework_sources": [],
                "trace": ["gather_evidence · converged (no-op)"]}
    query = state.get("message") or p.get("thesis") or ""
    try:
        cands = await find_citations(email=state["email"], text=query,
                                     course_lms_id=state.get("course_lms_id"),
                                     assignment_lms_id=state.get("assignment_lms_id"))
    except Exception as e:
        logger.debug("evidence gather failed: %s", e); cands = []
    # Assess each candidate against the claims (what does it show, which claim).
    claim_list = [{"id": c["id"], "claim": c["claim"]} for c in p.get("claims", [])]
    cand_lines = "\n".join(
        f'{i}: (tier {c.get("tier")}) "{c.get("label","")}" — {c.get("snippet","")[:160]}'
        for i, c in enumerate(cands[:8]))
    system = (
        "/no_think\n"
        "You assess sources as evidence for a paper's claims. For each source, "
        "say in one line WHAT IT SHOWS and which claim id(s) it supports (or "
        "'none'). Prefer course materials (tier 1). Output ONLY JSON: "
        "{\"reply\": \"<2-3 sentences on what the strongest evidence gives you "
        "and what's still missing>\", \"assess\": [{\"i\": int, \"what_it_shows\": "
        "str, \"supports\": [claim_id...], \"credibility\": str}]}"
    )
    user = (f"Claims: {json.dumps(claim_list)}\n\nCandidate sources:\n{cand_lines or '(none found)'}\n\n"
            "Return ONLY the JSON.")
    reply, ledger_add = "", []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=800, temperature=0.2)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
            for a in (b.get("assess") or []):
                i = a.get("i")
                if not isinstance(i, int) or i >= len(cands):
                    continue
                c = cands[i]
                eid = f"e-{uuid.uuid4().hex[:6]}"
                ledger_add.append({"id": eid, "source_id": (c.get("source") or {}).get("id"),
                                   "tier": c.get("tier"), "citation": c.get("label", ""),
                                   "what_it_shows": str(a.get("what_it_shows") or ""),
                                   "supports": [s for s in (a.get("supports") or []) if s != "none"],
                                   "credibility": str(a.get("credibility") or "")})
    except QwenError as e:
        logger.warning("evidence assess failed: %s", e)
    # Idempotent: dedupe by source id (re-gathering the same source is a no-op).
    p["evidence"], added = _merge_evidence(p.get("evidence"), ledger_add)
    by_id = {c["id"]: c for c in p.get("claims", [])}
    for e in added:
        for cid in e["supports"]:
            if cid in by_id and e["id"] not in by_id[cid]["evidence"]:
                by_id[cid]["evidence"].append(e["id"])
                by_id[cid]["status"] = "supported" if len(by_id[cid]["evidence"]) >= 2 else "thin"
    return {"project": p, "reply": reply or "Gathered and assessed the evidence.",
            "staged_commit": None,
            "coursework_sources": [_clean_src(c) for c in cands if c.get("tier") == 1],
            "trace": [f"gather_evidence · {len(ledger_add)} assessed"]}


def _clean_src(cand: dict) -> dict:
    s = dict(cand.get("source") or {})
    s["id"] = s.get("id") or cand.get("source", {}).get("id")
    return s


# ── draft sub-loop: retrieve → draft_argued → interrogate → revise ──────────
async def retrieve_evidence_node(state: ScholarState) -> dict:
    sec = state.get("target_section") or state.get("message") or ""
    ctx, cites = await _ground(state, sec + " " + (state["project"].get("thesis") or ""))
    return {"evidence_ctx": ctx, "coursework": _coursework_sources(cites),
            "trace": [f"retrieve · {len(cites)} sources"]}


async def draft_argued_node(state: ScholarState) -> dict:
    p = state["project"]
    sec = state.get("target_section") or "this section"
    src_lines = "\n".join(
        f"  - id={s['id']} | \"{s.get('title','')}\"\n      {s.get('excerpt','')[:200]}"
        for s in (state.get("coursework") or [])) or "  (no course materials retrieved)"
    system = (
        "/no_think\n"
        "Draft ONE section as a graduate-level ARGUMENT — not summary, not "
        "prose-for-its-own-sake. Each paragraph: a CLAIM (topic sentence) → "
        "EVIDENCE quoted/cited from the course materials by id "
        "[[cite:ID|loc]] → an explicit WARRANT (the reasoning linking the "
        "evidence to the claim) → its significance to the thesis. Engage the "
        "sources critically (analyse, don't just quote). Do not fabricate "
        "sources. Output ONLY JSON: {\"reply\": \"<one sentence: what you "
        "drafted>\", \"section_title\": str, \"blocks\": [{\"type\":"
        "\"paragraph|bullet|number|quote\",\"text\":str}], \"new_sources\":[...]}"
    )
    user = (
        f"Thesis: {p.get('thesis')}\nStakes: {p.get('significance')}\n"
        f"This section: {sec}\n"
        f"Claims it should carry: {[c.get('claim') for c in p.get('claims',[]) if c.get('section') in ('', sec)][:4]}\n"
        f"Course materials (cite by id):\n{src_lines}\n\n"
        f"Student asked: {state.get('message')}\n\nReturn ONLY the JSON."
    )
    reply, blocks, sec_title, new_sources = "", [], sec, []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=1700, temperature=0.4)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
            blocks = _normalise_blocks(b.get("blocks"))
            sec_title = str(b.get("section_title") or sec).strip()
            new_sources = [s for s in (b.get("new_sources") or [])
                           if isinstance(s, dict) and (s.get("title") or s.get("ref"))]
    except QwenError as e:
        logger.warning("draft_argued failed: %s", e)
    return {"draft_blocks": blocks, "target_section": sec_title, "reply": reply,
            "staged_commit": {"message": reply or f"Draft {sec_title}", "section_title": sec_title,
                              "blocks": blocks, "ops": [], "new_sources": new_sources} if blocks else None,
            "coursework_sources": state.get("coursework") or [], "trace": ["draft_argued"]}


async def interrogate_node(state: ScholarState) -> dict:
    """Adversarial self-critique of the just-drafted section."""
    blocks = state.get("draft_blocks") or []
    if not blocks:
        return {"critique": {}, "trace": ["interrogate · nothing to critique"]}
    text = "\n".join(b.get("text", "") for b in blocks)[:2600]
    p = state["project"]
    system = (
        "/no_think\n"
        "Interrogate this draft section like a tough committee member. Judge, "
        "concretely: (1) is every claim supported by SUFFICIENT cited evidence; "
        "(2) are warrants EXPLICIT (evidence→claim reasoning stated, not "
        "assumed); (3) is the strongest COUNTERARGUMENT acknowledged; (4) are "
        "sources used CRITICALLY (analysed, not just quoted); (5) logical gaps; "
        "(6) does it advance the THESIS. Output ONLY JSON: {\"verdict\":"
        "\"strong|revise\", \"findings\":[{\"dimension\":str,\"issue\":str}]}"
    )
    user = (f"Thesis: {p.get('thesis')}\n\nDraft:\n{text}\n\nReturn ONLY the JSON.")
    crit = {"verdict": "strong", "findings": []}
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=600, temperature=0.2)
        if isinstance(b, dict):
            crit = {"verdict": str(b.get("verdict") or "strong"),
                    "findings": [f for f in (b.get("findings") or []) if isinstance(f, dict) and f.get("issue")]}
    except QwenError as e:
        logger.warning("interrogate failed: %s", e)
    return {"critique": crit, "trace": [f"interrogate · {crit['verdict']} ({len(crit['findings'])} findings)"]}


async def revise_node(state: ScholarState) -> dict:
    """Revise the section if the interrogation flagged real issues (one pass)."""
    crit = state.get("critique") or {}
    p = dict(state["project"])
    findings = crit.get("findings") or []
    if crit.get("verdict") != "revise" or not findings:
        # log a clean pass; commit the draft as-is
        for f in findings:
            p["critique_log"] = _merge_unique(p.get("critique_log"),
                {"dimension": f.get("dimension"), "finding": f.get("issue"),
                 "section": state.get("target_section"), "resolved": True},
                ("dimension", "finding", "section"))
        return {"project": p, "trace": ["revise · none needed"]}
    blocks = state.get("draft_blocks") or []
    text = "\n".join(b.get("text", "") for b in blocks)
    src_lines = "\n".join(f"  - id={s['id']} \"{s.get('title','')}\""
                          for s in (state.get("coursework") or []))
    system = (
        "/no_think\n"
        "Revise this section to fix the critique while staying faithful to the "
        "cited sources — add explicit warrants, shore up under-evidenced "
        "claims (cite by id), acknowledge the counterargument. Output ONLY "
        "JSON: {\"reply\": str, \"blocks\":[{\"type\":str,\"text\":str}], "
        "\"new_sources\":[...]}"
    )
    user = (f"Critique to fix:\n{json.dumps(findings)}\n\nSources:\n{src_lines}\n\n"
            f"Current draft:\n{text}\n\nReturn ONLY the JSON.")
    reply, new_blocks, new_sources = "", blocks, []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=1700, temperature=0.4)
        if isinstance(b, dict):
            nb = _normalise_blocks(b.get("blocks"))
            if nb:
                new_blocks = nb
            reply = str(b.get("reply") or "").strip()
            new_sources = [s for s in (b.get("new_sources") or [])
                           if isinstance(s, dict) and (s.get("title") or s.get("ref"))]
    except QwenError as e:
        logger.warning("revise failed: %s", e)
    for f in findings:
        p["critique_log"] = _merge_unique(p.get("critique_log"),
            {"dimension": f.get("dimension"), "finding": f.get("issue"),
             "section": state.get("target_section"), "resolved": True},
            ("dimension", "finding", "section"))
    sec = state.get("target_section") or "section"
    return {"project": p,
            "reply": (state.get("reply") or "") + " Then I pressure-tested it and revised: "
                     + (reply or "tightened the warrants and evidence."),
            "staged_commit": {"message": f"Draft {sec} (revised)", "section_title": sec,
                              "blocks": new_blocks, "ops": [],
                              "new_sources": new_sources} if new_blocks else None,
            "coursework_sources": state.get("coursework") or [], "trace": ["revise · applied"]}


async def counterargument_node(state: ScholarState) -> dict:
    p = dict(state["project"])
    ctx, _ = await _ground(state, p.get("thesis", "") + " counterargument objection")
    system = (
        "/no_think\n"
        "Steelman the STRONGEST scholarly objection to the thesis, then give "
        "the most honest rebuttal (concede what's fair, then defend). Ground "
        "in the material where possible. Output ONLY JSON: {\"reply\": str, "
        "\"objection\": str, \"response\": str}"
    )
    user = (f"Thesis: {p.get('thesis')}\nMaterial:\n{ctx[:1500]}\n"
            f"Student says: {state.get('message')}\n\nReturn ONLY the JSON.")
    reply = ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=600, temperature=0.4)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
            if b.get("objection"):
                p["counterarguments"] = _merge_unique(
                    p.get("counterarguments"),
                    {"objection": str(b["objection"]), "response": str(b.get("response") or ""),
                     "addressed": bool(b.get("response"))}, ("objection",))
    except QwenError as e:
        logger.warning("counterargument failed: %s", e)
    return {"project": p, "reply": reply or "Here's the strongest objection and the rebuttal.",
            "staged_commit": None, "coursework_sources": [], "trace": ["counterargument"]}


async def situate_node(state: ScholarState) -> dict:
    p = dict(state["project"])
    ctx, _ = await _ground(state, p.get("thesis", "") + " " + state.get("message", ""))
    system = (
        "/no_think\n"
        "Position the thesis in the scholarly conversation: what do the sources/"
        "field already establish, and what TENSION or GAP does this paper "
        "address? Be specific; name the move the paper makes. Output ONLY JSON: "
        "{\"reply\": str, \"conversation\": \"<the gap/contribution, one sentence>\"}"
    )
    user = (f"Thesis: {p.get('thesis')}\nMaterial:\n{ctx[:1800]}\n\nReturn ONLY the JSON.")
    reply = ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=500, temperature=0.4)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
            if str(b.get("conversation") or "").strip():
                p["conversation"] = str(b["conversation"]).strip()
    except QwenError as e:
        logger.warning("situate failed: %s", e)
    return {"project": p, "reply": reply or "Here's where your argument enters the conversation.",
            "staged_commit": None, "coursework_sources": [], "trace": ["situate"]}


async def interrogate_existing_node(state: ScholarState) -> dict:
    """Critique an EXISTING drafted section the student points at."""
    text = _doc_to_text(state.get("blocks") or [])[:2600]
    p = state["project"]
    system = (
        "/no_think\n"
        "Critique the student's CURRENT draft like a committee member across: "
        "evidence sufficiency, explicit warrants, counterargument, critical "
        "(not decorative) use of sources, logical coherence, and whether it "
        "advances the thesis. Be specific and actionable; speak to them as "
        "'you'. Output ONLY JSON: {\"reply\": \"<the critique, 3-5 sentences, "
        "concrete>\", \"findings\":[{\"dimension\":str,\"issue\":str}]}"
    )
    user = (f"Thesis: {p.get('thesis')}\n\nDraft:\n{text or '(empty)'}\n\nReturn ONLY the JSON.")
    reply, findings = "", []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=700, temperature=0.3)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
            findings = [f for f in (b.get("findings") or []) if isinstance(f, dict) and f.get("issue")]
    except QwenError as e:
        logger.warning("interrogate_existing failed: %s", e)
    p = dict(p)
    for f in findings:
        p["critique_log"] = _merge_unique(p.get("critique_log"),
            {"dimension": f.get("dimension"), "finding": f.get("issue"),
             "section": state.get("target_section"), "resolved": False},
            ("dimension", "finding", "section"))
    return {"project": p, "reply": reply or "Here's where the argument needs work.",
            "staged_commit": None, "coursework_sources": [], "trace": [f"critique · {len(findings)} findings"]}


async def coherence_node(state: ScholarState) -> dict:
    """Check the whole argument coheres — deterministic gaps + a synthesis read."""
    p = state["project"]
    orphan_claims = [c["claim"] for c in p.get("claims", []) if not c.get("evidence")]
    orphan_ev = [e["what_it_shows"] for e in p.get("evidence", []) if not e.get("supports")]
    undrafted = [s.get("title") for s in p.get("section_plan", []) if not s.get("drafted")]
    unaddressed = [co["objection"] for co in p.get("counterarguments", []) if not co.get("addressed")]
    system = (
        "/no_think\n"
        "Read the argument model and tell the writer, concretely, where the "
        "argument does and does NOT yet hang together — the through-line from "
        "thesis to claims to evidence, missing links, and the single most "
        "important next move. Speak to them as 'you'. Output ONLY JSON: "
        "{\"reply\": \"<3-5 sentences>\"}"
    )
    user = (f"{_project_digest(p)}\n\nClaims with no evidence: {orphan_claims}\n"
            f"Evidence supporting no claim: {orphan_ev}\nUnaddressed objections: {unaddressed}\n\n"
            "Return ONLY the JSON.")
    reply = ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=600, temperature=0.3)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
    except QwenError as e:
        logger.warning("coherence failed: %s", e)
    return {"reply": reply or "Here's how the argument hangs together so far.",
            "staged_commit": None, "coursework_sources": [], "trace": ["coherence"]}


# ── utility moves ───────────────────────────────────────────────────────
async def operation_node(state: ScholarState) -> dict:
    system = (
        "/no_think\n"
        "The student dictated a STRUCTURAL/METADATA change. Produce ONLY the "
        "op(s). Use their literal value; if they ask you to create/build a "
        "title with none given, choose a strong specific one from the thesis. "
        "Output ONLY JSON: {\"reply\": str, \"ops\": [ {\"type\":\"set_title\","
        "\"title\":str} | {\"type\":\"set_style\",\"style\":\"mla|apa|chicago|"
        "harvard\"} | {\"type\":\"rename_section\",\"from\":str,\"to\":str} | "
        "{\"type\":\"add_section\",\"title\":str,\"after\":str} | "
        "{\"type\":\"remove_section\",\"title\":str} | {\"type\":\"reorder\","
        "\"order\":[str]} ] }"
    )
    user = (f"Thesis (for title ideas): {state['project'].get('thesis')}\n"
            f"Current title: {state.get('title')}\nSections: {_sections(state)}\n"
            f"Student says: {state.get('message')}\n\nReturn ONLY the JSON.")
    reply, ops = "", []
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=300, temperature=0.2)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
            ops = _normalise_ops(b.get("ops"))
    except QwenError as e:
        logger.warning("operation failed: %s", e)
    return {"reply": reply or "Done.",
            "staged_commit": {"message": reply or "Update", "section_title": "", "blocks": [],
                              "ops": ops, "new_sources": []} if ops else None,
            "coursework_sources": [], "trace": ["operation"]}


async def coach_node(state: ScholarState) -> dict:
    from app.homework.deliverable_coach import run_coach
    res = await run_coach(spec=state["coach_spec"], email=state["email"], message=state["message"],
                          history=state.get("history") or [], coach_state=state.get("coach_state"),
                          assignment_lms_id=state.get("assignment_lms_id"),
                          course_lms_id=state.get("course_lms_id"))
    return {"reply": res.get("reply") or "", "staged_commit": res.get("staged_commit"),
            "coursework_sources": res.get("coursework_sources") or [],
            "coach_state_out": res.get("coach_state"), "trace": ["coach"]}


async def discuss_node(state: ScholarState) -> dict:
    ctx, _ = await _ground(state, state.get("message", ""), k=4)
    system = (
        "/no_think\n"
        "You are the student's scholarly writing partner. Answer concretely, "
        "grounded in the material and the paper's argument model below. If they "
        "ask whether an idea is good, GIVE a specific better one. Speak to them "
        "as 'you'. Don't change the document. Output ONLY JSON: {\"reply\": str}."
    )
    user = (f"Argument so far:\n{_project_digest(state['project'])}\n\n"
            f"Material:\n{ctx[:1500]}\nStudent asks: {state.get('message')}\n\nReturn ONLY the JSON.")
    reply = ""
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}], max_tokens=500, temperature=0.4)
        if isinstance(b, dict):
            reply = str(b.get("reply") or "").strip()
    except QwenError as e:
        logger.warning("discuss failed: %s", e)
    return {"reply": reply or "What would you like to work on next?",
            "staged_commit": None, "coursework_sources": [], "trace": ["discuss"]}


# ─────────────────────────────────────────────────────────────────────────
# assess_state + persist — recompute the next scholarly moves
# ─────────────────────────────────────────────────────────────────────────
def _next_moves(p: dict) -> list[str]:
    moves = []
    if not p.get("thesis"):
        moves.append("Forge an arguable thesis (what's your contestable claim + the stakes?)")
        return moves
    if not p.get("claims"):
        moves.append("Map the argument: what claims must hold for the thesis to stand?")
    for c in p.get("claims", []):
        if not c.get("evidence"):
            moves.append(f"Find evidence for: \"{c.get('claim','')[:70]}\"")
    if p.get("claims") and not any(co.get("addressed") for co in p.get("counterarguments", [])):
        moves.append("Surface and answer the strongest counterargument")
    if p.get("thesis") and not p.get("conversation"):
        moves.append("Situate the thesis in the scholarly conversation (the gap)")
    for f in p.get("critique_log", []):
        if not f.get("resolved"):
            moves.append(f"Resolve critique: {str(f.get('finding',''))[:70]}")
    return moves[:6]


async def assess_state_node(state: ScholarState) -> dict:
    p = dict(state.get("project") or {})
    p["turns"] = int(p.get("turns", 0)) + 1
    p["next_moves"] = _next_moves(p)
    _save_project(state["email"], state["doc_id"], p)
    # Lead with the next scholarly move, unless the reply already ends with one.
    reply = state.get("reply") or ""
    nxt = p["next_moves"][0] if p.get("next_moves") else ""
    if nxt and state.get("move") not in ("operation", "discuss", "coach") \
            and nxt.lower()[:20] not in reply.lower():
        reply = f"{reply}\n\n**Next move:** {nxt}"
    return {"project": p, "reply": reply,
            "trace": [f"assess · turn {p['turns']}, {len(p['next_moves'])} next move(s)"]}


# ─────────────────────────────────────────────────────────────────────────
# build + entry
# ─────────────────────────────────────────────────────────────────────────
def _build():
    g: StateGraph = StateGraph(ScholarState)
    g.add_node("load_project", load_project_node)
    g.add_node("interpret", interpret_node)
    g.add_node("develop_thesis", develop_thesis_node)
    g.add_node("map_argument", map_argument_node)
    g.add_node("gather_evidence", gather_evidence_node)
    g.add_node("retrieve", retrieve_evidence_node)
    g.add_node("draft_argued", draft_argued_node)
    g.add_node("interrogate", interrogate_node)
    g.add_node("revise", revise_node)
    g.add_node("counterargument", counterargument_node)
    g.add_node("situate", situate_node)
    g.add_node("interrogate_existing", interrogate_existing_node)
    g.add_node("coherence", coherence_node)
    g.add_node("operation", operation_node)
    g.add_node("coach_turn", coach_node)
    g.add_node("discuss", discuss_node)
    g.add_node("assess_state", assess_state_node)

    g.add_edge(START, "load_project")
    g.add_edge("load_project", "interpret")
    g.add_conditional_edges("interpret", _route, {
        "thesis": "develop_thesis", "argument": "map_argument",
        "evidence": "gather_evidence", "draft": "retrieve",
        "counter": "counterargument", "situate": "situate",
        "critique": "interrogate_existing", "coherence": "coherence",
        "operation": "operation", "coach": "coach_turn", "discuss": "discuss",
    })
    # the draft sub-loop
    g.add_edge("retrieve", "draft_argued")
    g.add_edge("draft_argued", "interrogate")
    g.add_edge("interrogate", "revise")
    # every move funnels into state assessment + persistence
    for n in ("develop_thesis", "map_argument", "gather_evidence", "revise",
              "counterargument", "situate", "interrogate_existing", "coherence",
              "operation", "coach_turn", "discuss"):
        g.add_edge(n, "assess_state")
    g.add_edge("assess_state", END)
    return g.compile()


_GRAPH = None


def _graph():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = _build()
    return _GRAPH


async def run_scholarly_turn(*, email: str, doc_id: str, title: str, message: str,
                             blocks: list[dict], history: list[dict],
                             assignment_lms_id: str | None, assignment_title: str | None,
                             course_lms_id: str | None, framework: dict | None,
                             sources: list[dict], citation_style: str,
                             coach_spec: dict | None = None,
                             coach_state: dict | None = None,
                             suppress_commit: bool = False) -> dict:
    out = await _graph().ainvoke({
        "email": email, "doc_id": doc_id, "title": title, "message": message,
        "blocks": blocks or [], "history": history or [],
        "assignment_lms_id": assignment_lms_id, "assignment_title": assignment_title,
        "course_lms_id": course_lms_id, "framework": framework,
        "sources": sources or [], "citation_style": citation_style or "mla",
        "coach_spec": coach_spec, "coach_state": coach_state,
        "suppress_commit": bool(suppress_commit), "trace": [],
    })
    return {
        "reply": out.get("reply") or "",
        "staged_commit": out.get("staged_commit"),
        "coursework_sources": out.get("coursework_sources") or [],
        "coach_state": out.get("coach_state_out"),
        "project": out.get("project") or {},
        "next_moves": (out.get("project") or {}).get("next_moves") or [],
        "move": out.get("move"),
        "trace": out.get("trace") or [],
    }
