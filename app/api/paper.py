"""Socratic paper-builder API (Travis, 2026-07-10: no AI-written prose, ever).

The student writes every word. Accelerator builds the framework, asks stimulating
questions grounded in the course material, and points at the readings — a
writing tutor colleges can inspect end-to-end without finding a paper mill.

Flow (the student authors each section against its brief):
  POST /paper/{aid}/start                → ensure a paper draft + generate the framework
  POST /paper/{aid}/outline              → (re)generate the framework
  POST /paper/{aid}/segment/{idx}        → build the section's Socratic BRIEF
                                           (purpose + questions + readings);
                                           body {feedback?} for a different angle
  PUT  /paper/{aid}/segment/{idx}/blocks → save the STUDENT's own writing
  POST /paper/{aid}/segment/{idx}/approve→ student marks their section done
  GET  /paper/{aid}                      → full paper state (framework + segments)
  GET  /paper/{aid}/export.docx          → assemble the student's sections → .docx

Every read/write is Student-anchored (see paper_store). Grounding is Populi-
native and spans all the student's courses by default.
"""
from __future__ import annotations

import io
import logging

from fastapi import APIRouter, HTTPException, Request, Response

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph
from app.homework.paper_grounding import build_bibliography, cite_label, context_block, retrieve_grounding
from app.homework import paper_store as store

logger = logging.getLogger(__name__)
router = APIRouter()


def _email(request: Request) -> str:
    email = get_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


def _assignment(email: str, aid: str) -> dict | None:
    g = get_student_graph(email)
    r = g.query(
        """
        MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse)
              -[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id:$aid})
        RETURN a.title, coalesce(coalesce(a.description_clean, a.description),''), c.lms_id, c.code
        """, {"e": email, "aid": aid})
    if not r.result_set:
        return None
    t, d, cid, code = r.result_set[0]
    return {"title": t or "Assignment", "requirements": d or "",
            "course_lms_id": cid, "course_code": code or ""}


async def derive_requirements(email: str, aid: str, asg: dict) -> list:
    """Distill the assignment's NEEDS into explicit, numbered criteria the
    student can see — with honest provenance. Reuses the mold graph's
    requirements gathering (assignment text, ingested prompt chunks, learning
    objectives, course concepts); when the LMS captured no written prompt the
    criteria are derived from the course itself and say so."""
    from app.homework.mold_graph import load_requirements_node
    from app.qwen import chat_json, QwenError
    try:
        loaded = await load_requirements_node(
            {"email": email, "assignment_lms_id": aid,
             "course_lms_id": asg.get("course_lms_id")})
    except Exception as e:
        logger.warning("requirements load failed: %s", e)
        loaded = {}
    req_text = loaded.get("req_text") or (
        f'Assignment title: {asg["title"]}\nRequirements: {asg["requirements"] or "(none)"}')
    has_material = bool(loaded.get("has_material")) or bool(asg.get("requirements"))
    sys = ('/no_think Output ONLY JSON {"criteria":[{"text":"...","source":"..."}]}. '
           "Distill this assignment's requirements into 4-7 explicit, checkable "
           "criteria the finished paper must meet — what the professor is actually "
           "asking for. Each criterion: text = one concrete sentence; source = "
           "exactly one of: assignment (stated in the prompt/description), "
           "objectives (from stated learning objectives), inferred (deduced from "
           "the course's subject and materials because no prompt was captured). "
           "Never invent page counts, citation styles, or due-date rules that are "
           "not in the material — those belong to the professor.")
    user = f"{req_text}\n\nDistill the criteria JSON now."
    criteria = []
    try:
        out = await chat_json([{"role": "system", "content": sys},
                               {"role": "user", "content": user}],
                              max_tokens=900, temperature=0.2)
        for c in (out.get("criteria") or []) if isinstance(out, dict) else []:
            t = str(c.get("text") or "").strip()
            src = str(c.get("source") or "").strip().lower()
            if t:
                criteria.append({"text": t,
                                 "source": src if src in ("assignment", "objectives", "inferred")
                                 else ("assignment" if has_material else "inferred")})
    except QwenError as e:
        logger.warning("criteria distillation failed: %s", e)
    return criteria[:7]


async def generate_outline(email: str, asg: dict, scope: str,
                           criteria: list | None = None, note: str = "") -> list:
    from app.qwen import chat_json, QwenError
    q = f'{asg["title"]} {asg["requirements"]}'.strip()
    passages = retrieve_grounding(email, q, scope=scope,
                                  course_lms_id=asg["course_lms_id"], k=6)
    ctx = context_block(passages)
    crit_lines = "\n".join(f"  R{i+1}. {c['text']}" for i, c in enumerate(criteria or []))
    sys = ('/no_think Output ONLY a JSON object '
           '{"sections":[{"title":"...","intent":"...","questions":["..."],"serves":[1]}]}. '
           "Design a focused academic paper framework for the assignment: 5–7 sections "
           "including an introduction and a conclusion. Each section needs a specific "
           "title, a one-sentence intent describing what it argues or covers, 2-3 "
           "stimulating questions drawn from the course passages themselves (name the "
           "concept, author, or source in the question) — answering them in the "
           "student's own words IS writing the section — and serves: the numbers of "
           "the requirement criteria that section satisfies. EVERY criterion must be "
           "served by at least one section. Base everything "
           "on the assignment and the course passages; do not invent sources.")
    user = (f'Assignment: "{asg["title"]}"\nRequirements: {asg["requirements"] or "(none provided)"}'
            + (f'\n\nRequirement criteria the paper must meet (cover ALL of them):\n{crit_lines}'
               if crit_lines else '')
            + (f'\n\nThe student asked to replan with this direction: {note}' if note else '')
            + f'\n\nCourse passages (for grounding the topics):\n{ctx or "(none retrieved)"}'
            + '\n\nProduce the outline JSON.')
    try:
        out = await chat_json([{"role": "system", "content": sys},
                               {"role": "user", "content": user}],
                              max_tokens=2000, temperature=0.3)
    except QwenError as e:
        raise HTTPException(503, f"outline model unavailable: {e}")
    n_crit = len(criteria or [])
    sections = [{"title": (s.get("title") or "").strip(),
                 "intent": (s.get("intent") or "").strip(),
                 "questions": [str(q).strip() for q in (s.get("questions") or [])
                               if str(q).strip()][:3],
                 "serves": sorted({int(x) for x in (s.get("serves") or [])
                                   if str(x).isdigit() and 1 <= int(x) <= n_crit})}
                for s in (out.get("sections") or []) if (s.get("title") or "").strip()]
    if not sections:
        raise HTTPException(502, "outline generation returned no sections")
    return sections[:8]


def _prior_summary(paper: dict, idx: int) -> str:
    bits = []
    for s in paper["segments"][:idx]:
        if s.get("status") == "approved" and s.get("blocks"):
            first = next((b["text"] for b in s["blocks"] if b.get("type") == "paragraph"), "")
            bits.append(f'{s["title"]}: {first[:160]}')
    return " | ".join(bits)


def _desc_hash(asg: dict) -> str:
    import hashlib
    return hashlib.sha256(((asg or {}).get("description") or "").encode()).hexdigest()[:16]


async def _current_criteria(email: str, aid: str, asg: dict, paper: dict) -> list:
    """Cached criteria if they were derived from the CURRENT assignment text;
    re-derive when the prompt changed underneath them (e.g. the requirements
    distiller cleaned a chrome-laden capture after the paper was planned)."""
    if paper.get("criteria") and paper.get("criteria_src_hash") == _desc_hash(asg):
        return paper["criteria"]
    criteria = await derive_requirements(email, aid, asg)
    await store.save_criteria(email, aid, criteria, src_hash=_desc_hash(asg))
    return criteria


@router.post("/paper/{aid}/start")
async def start_paper(aid: str, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    if not asg:
        raise HTTPException(404, "Assignment not found")
    try:
        body = await request.json()
    except Exception:
        body = {}
    scope = (body or {}).get("scope", "all")
    paper = await store.get_or_create_paper(email, aid, asg["course_lms_id"], asg["title"])
    if not paper.get("outline"):
        criteria = await _current_criteria(email, aid, asg, paper)
        outline = await generate_outline(email, asg, scope, criteria)
        paper = await store.save_outline(email, aid, outline, scope=scope)
        paper["criteria"] = criteria
    return {"assignment": asg, **paper}


@router.post("/paper/{aid}/outline")
async def regen_outline(aid: str, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    if not asg:
        raise HTTPException(404, "Assignment not found")
    try:
        body = await request.json()
    except Exception:
        body = {}
    scope = (body or {}).get("scope", "all")
    note = str((body or {}).get("note") or "").strip()
    paper = await store.get_or_create_paper(email, aid, asg["course_lms_id"], asg["title"])
    criteria = await _current_criteria(email, aid, asg, paper)
    outline = await generate_outline(email, asg, scope, criteria, note=note)
    paper = await store.save_outline(email, aid, outline, scope=scope)
    paper["criteria"] = criteria
    return {"assignment": asg, **paper}


@router.post("/paper/{aid}/parked/clear")
async def clear_parked(aid: str, request: Request):
    """Dismiss the parked writing panel (writing rescued from a replan)."""
    email = _email(request)
    await store.clear_parked(email, aid)
    return {"ok": True}


@router.post("/paper/{aid}/segment/{idx}")
async def write_segment(aid: str, idx: int, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    if not asg:
        raise HTTPException(404, "Assignment not found")
    paper = await store.load_paper(email, aid)
    if not paper or idx < 0 or idx >= len(paper["outline"]):
        raise HTTPException(400, "Bad section index")
    try:
        body = await request.json()
    except Exception:
        body = {}
    feedback = (body or {}).get("feedback", "")
    section = paper["outline"][idx]
    served = [{"n": n, "text": paper["criteria"][n - 1]["text"]}
              for n in (section.get("serves") or [])
              if isinstance(paper.get("criteria"), list) and 0 < n <= len(paper["criteria"])]
    brief = await build_section_brief(
        email=email, asg=asg, section=section,
        prior_summary=_prior_summary(paper, idx),
        scope=paper.get("scope", "all"), feedback=feedback, served=served)
    paper = await store.save_segment_brief(email, aid, idx, brief, status="draft")
    return {"index": idx, "segment": paper["segments"][idx]}


@router.post("/paper/{aid}/segment/{idx}/approve")
async def approve_segment(aid: str, idx: int, request: Request):
    email = _email(request)
    try:
        paper = await store.set_segment_status(email, aid, idx, "approved")
    except ValueError:
        raise HTTPException(400, "Bad section index")
    return {"index": idx, "segments": paper["segments"]}


async def build_section_brief(*, email: str, asg: dict, section: dict,
                              prior_summary: str, scope: str, feedback: str,
                              served: list | None = None) -> dict:
    """The Socratic replacement for prose generation: purpose, stimulating
    questions grounded in the course material, and the readings to wrestle
    with. The student writes the section against this brief."""
    from app.qwen import chat_json, QwenError
    q = f'{section["title"]} {section.get("intent","")} {asg["title"]}'.strip()
    passages = retrieve_grounding(email, q, scope=scope,
                                  course_lms_id=asg["course_lms_id"], k=6)
    ctx = context_block(passages)
    served_lines = "\n".join(f"  R{c['n']}. {c['text']}" for c in (served or []))
    sys = ('/no_think Output ONLY JSON {"purpose":"...","questions":["..."],'
           '"look_for":["..."]}. You are a Socratic writing tutor preparing a '
           "student to write ONE section of their paper THEMSELVES — you never "
           "write their prose. purpose: 1-2 sentences on the job this section "
           "does in the argument"
           + (", explicitly tied to the requirement criteria it serves"
              if served_lines else "")
           + ". questions: 3-4 sharp, stimulating questions "
           "drawn directly from the course passages below (name the author, "
           "concept, or source in each) — answering them in the student's own "
           "words IS the section"
           + (", and together they must cover the served criteria"
              if served_lines else "")
           + ". look_for: 2-3 concrete things worth noticing "
           "in the readings (a tension, a term, a claim) that a strong answer "
           "would engage. Never generic writing advice.")
    user = (f'Assignment: "{asg["title"]}"\nSection: "{section["title"]}" — '
            f'{section.get("intent","")}\n'
            + (f"Requirement criteria this section must serve:\n{served_lines}\n"
               if served_lines else "")
            + (f"Approved sections so far: {prior_summary}\n" if prior_summary else "")
            + (f"The student asked for a different angle: {feedback}\n" if feedback else "")
            + f"\nCourse passages:\n{ctx or '(none retrieved)'}\n\nProduce the brief JSON.")
    purpose, questions, look_for = section.get("intent", ""), list(section.get("questions") or []), []
    try:
        out = await chat_json([{"role": "system", "content": sys},
                               {"role": "user", "content": user}],
                              max_tokens=900, temperature=0.4)
        if isinstance(out, dict):
            purpose = str(out.get("purpose") or purpose).strip()
            qs = [str(x).strip() for x in (out.get("questions") or []) if str(x).strip()]
            if qs:
                questions = qs[:4]
            look_for = [str(x).strip() for x in (out.get("look_for") or []) if str(x).strip()][:3]
    except QwenError as e:
        logger.warning("section brief generation failed: %s", e)
    readings = [{"label": cite_label(p),
                 "excerpt": (p.get("text") or "")[:400]}
                for p in (passages or [])[:4]]
    return {"purpose": purpose, "questions": questions,
            "look_for": look_for, "readings": readings,
            "serves": served or []}


_SPAN_ACTIONS = {
    "probe": "Ask 2-3 sharp Socratic questions about the SELECTED TEXT — question its "
             "precision, its evidence, and what it assumes; anchor each question in the "
             "reference context where possible (name the source or concept). The student "
             "will revise their own sentence in response. Do NOT rewrite it for them.",
    "sources": "Point the student at 1-2 specific sources from the reference context that "
               "bear on the SELECTED TEXT. For each: name it with its EXACT label, and say "
               "in one sentence what it contributes and where it pushes back. Do NOT write "
               "the sentence for them; never invent a source.",
}


@router.post("/paper/{aid}/rewrite-span")
async def rewrite_span(aid: str, request: Request):
    """Right-click Socratic coaching on a selection: probe | sources.
    Returns coaching TEXT for the side panel — never replacement prose.
    The patristic corpus is ALWAYS folded into the model's context (hard rule);
    for 'sources' the student's course material + Fathers are the pool."""
    email = _email(request)
    asg = _assignment(email, aid)
    try:
        body = await request.json()
    except Exception:
        body = {}
    action = (body.get("action") or "").strip()
    span = (body.get("span") or "").strip()
    paragraph = (body.get("paragraph") or "").strip()
    if action not in _SPAN_ACTIONS:
        raise HTTPException(400, "unknown action")
    if not span:
        raise HTTPException(400, "no text selected")
    from app.qwen import chat, QwenError
    from app.patristics.context import patristic_overlay
    pquery = f"{span} {(asg or {}).get('title','')}".strip()
    # HARD RULE: patristic_data is contextualised into every generation.
    pat_block, _pat = await patristic_overlay(pquery, k=4)
    src_block = pat_block
    if action == "sources":
        passages = retrieve_grounding(email, pquery, scope="all",
                                      course_lms_id=(asg or {}).get("course_lms_id"), k=6)
        course_ctx = context_block(passages)
        src_block = "\n\n".join(b for b in (course_ctx, pat_block) if b)
    sys = ("/no_think You are a Socratic writing tutor looking at part of a student's "
           "paper. You never write or rewrite their prose. " + _SPAN_ACTIONS[action] +
           " Return ONLY your coaching text — short, direct, to-the-student. Never fabricate "
           "facts or citations."
           " FORMAT: use **bold** only for the few words that carry the point; refer to requirements as R1, R2...; short - bullet lists where a list helps. No double-bracket tags, no headings, no tables, no other markdown.")
    user = [f'SELECTED TEXT:\n"""{span[:1500]}"""']
    if paragraph and paragraph != span:
        user.append(f"\nIt sits inside this paragraph (context only — do not rewrite the rest):\n{paragraph[:1800]}")
    if action == "sources":
        user.append("\nSOURCES to point the student at (use the exact label):\n"
                     + (src_block[:2600] or "(no sources retrieved — say so honestly; "
                        "do NOT invent one)"))
    elif src_block:
        user.append(f"\nReference context you may draw on if genuinely relevant (cite with its exact label if used):\n{src_block[:1400]}")
    user.append("\nReturn your coaching text now.")
    sys += (' Return ONLY JSON: {"answer": "<your coaching, with the FORMAT above>", '
            '"concepts": ["2-4 key concept phrases, each an EXACT substring of answer"]}.')
    from app.qwen import chat_json
    result, concepts = "", []
    try:
        out = await chat_json([{"role": "system", "content": sys},
                               {"role": "user", "content": "\n".join(user)}],
                              max_tokens=620, temperature=0.4)
        if isinstance(out, dict):
            result = str(out.get("answer") or "").strip()
            concepts = [str(c).strip() for c in (out.get("concepts") or [])
                        if str(c).strip()][:4]
    except QwenError:
        pass
    if not result:
        try:
            out = await chat([{"role": "system", "content": sys},
                              {"role": "user", "content": "\n".join(user)}],
                             max_tokens=520, temperature=0.4)
            result = (out or "").strip().strip('"').strip()
        except QwenError as e:
            raise HTTPException(503, f"editor model unavailable: {e}")
    return {"action": action, "span": span, "result": result, "concepts": concepts}


@router.post("/paper/{aid}/ask")
async def ask_coach(aid: str, request: Request):
    """Free-form Socratic chat for the studio's left rail: the student probes
    the requirements, the section questions, or the sources. Answers are
    COACHING ONLY — the system prompt forbids drafting paper prose, and the
    Socratic invariant holds because the reply renders in the chat panel and
    has no path into the writing canvas."""
    email = _email(request)
    asg = _assignment(email, aid)
    try:
        body = await request.json()
    except Exception:
        body = {}
    q = str(body.get("message") or "").strip()[:2000]
    if not q:
        raise HTTPException(400, "message required")
    idx = body.get("section")
    paper = await store.load_paper(email, aid) or {}

    crits = paper.get("criteria") or []
    crit_txt = "\n".join(f"R{i+1}: {str(c.get('text') or '').strip()}"
                          for i, c in enumerate(crits))
    sec_txt = ""
    segs = paper.get("segments") or []
    outline = paper.get("outline") or []
    if isinstance(idx, int) and 0 <= idx < len(segs):
        seg = segs[idx]
        brief = seg.get("brief") or {}
        qs = brief.get("questions") or (outline[idx].get("questions")
                                        if idx < len(outline) else []) or []
        sec_txt = (f"THE SECTION THE STUDENT IS WRITING NOW — "
                   f"section {idx+1}: {seg.get('title','')}\n"
                   f"Purpose: {brief.get('purpose','')}\n"
                   + "\n".join(f"- {x}" for x in qs))

    from app.qwen import QwenError, chat
    from app.patristics.context import patristic_overlay

    # Follow-ups arrive as fragments ("but does that imply...?") whose subject
    # lives in the prior turns. Retrieval is lexical while the chat model owns
    # the GPU, so the query must carry the subject explicitly or retrieval
    # fetches generic chunks and the grounded answer drifts to whatever THEY
    # support (question-substitution). Rewrite against history; fail open to
    # the raw message.
    search_q = q
    history = [h for h in (body.get("history") or [])[-6:]
               if h.get("role") in ("user", "assistant") and h.get("content")]
    if history:
        try:
            from app.qwen import chat_json as _cj
            convo = "\n".join(f"{h['role']}: {str(h['content'])[:600]}"
                              for h in history)
            r = await _cj([
                {"role": "system", "content":
                 "/no_think Rewrite the student's latest message as ONE standalone "
                 "search query: resolve pronouns and references from the "
                 "conversation, keep every named entity and distinctive term, add "
                 "nothing new. Return ONLY JSON: {\"query\": \"...\"}."},
                {"role": "user", "content": f"CONVERSATION:\n{convo}\n\n"
                                            f"LATEST MESSAGE:\n{q}"}],
                max_tokens=120, temperature=0.0)
            if isinstance(r, dict) and str(r.get("query") or "").strip():
                search_q = str(r["query"]).strip()[:500]
        except Exception:
            pass

    pat_block, _p = await patristic_overlay(f"{search_q} {(asg or {}).get('title','')}"[:1200], k=4)
    from app.homework.paper_grounding import retrieve_with_coverage
    passages, coverage = retrieve_with_coverage(
        email, search_q, scope="all",
        course_lms_id=(asg or {}).get("course_lms_id"), k=14)
    course_ctx = context_block(passages)

    # The paper's STRUCTURE already tracks the requirements (the outline is
    # molded from R1..Rn) — chat is the student's space to EXPLORE ideas
    # (Travis 2026-07-13). The rubric appears here as background only, and the
    # coach must never re-map an exploratory question back onto a requirement.
    sys = ("/no_think You are a Socratic thinking companion beside a student who is "
           "writing their own paper. Their question is the agenda — answer THE "
           "QUESTION THEY ASKED, including its premise, even when it wanders beyond "
           "the assignment; never steer them back to a requirement unless they ask "
           "what is expected or graded (then cite it parenthetically like (R2) — "
           "never narrate what a requirement 'asks you to do'). "
           "COMPLETENESS AND PRECISION — answer with scholastic discipline, in the "
           "manner of a Summa article: (1) DEFINE the terms the question turns on, "
           "distinguishing senses when a word is used in more than one way; "
           "(2) state the strongest form of EACH side or reading, not a caricature; "
           "(3) give your response, drawing the distinctions that resolve the "
           "tension; (4) answer the considerations you raised. Long answers are "
           "welcome when the question warrants them — completeness is required, "
           "padding is not: every sentence must do work. "
           "EVIDENCE DISCIPLINE — every factual claim is either (a) tied to a "
           "provided source label that GENUINELY supports it, cited with the exact "
           "label, or (b) explicitly marked '(general knowledge — verify)'. NEVER "
           "attach a source label to a claim the excerpt does not support: a wrong "
           "citation is worse than none. Quote only text that appears verbatim in "
           "the excerpts. "
           "HONESTY FIRST: if the provided sources do not actually speak to the "
           "question's subject, SAY SO in your first sentence — then think it "
           "through with them anyway under rule (b), and end with one sharp "
           "question or one thing worth looking up. You NEVER "
           "write, draft, rephrase, or dictate any sentence of their paper — if asked "
           "to, decline in one line and turn it back into a question they can answer. "
           "FORMAT: use **bold** for the few words that carry each step's point; "
           "short - bullet lists where a list helps. No double-bracket tags, no "
           "headings, no tables, no other markdown.")
    user = [f"ASSIGNMENT: {(asg or {}).get('title','')}"]
    if crit_txt:
        user.append("BACKGROUND — grading requirements (mention only if the student "
                    f"asks what's expected):\n{crit_txt}")
    if sec_txt:
        user.append(sec_txt)
    ctx = "\n\n".join(b for b in (course_ctx, pat_block) if b)
    if ctx:
        user.append(f"SOURCES you may point to (exact labels only):\n{ctx[:9000]}")
    user.append(f"STUDENT'S QUESTION:\n{q}")

    sys += (' Return ONLY JSON: {"answer": "<your coaching, with the FORMAT above>", '
            '"concepts": ["2-5 key concept phrases, each an EXACT substring of answer"]}.')
    msgs = [{"role": "system", "content": sys}]
    for h in (body.get("history") or [])[-6:]:
        role, content = h.get("role"), h.get("content")
        if role in ("user", "assistant") and content:
            msgs.append({"role": role, "content": str(content)[:1500]})
    msgs.append({"role": "user", "content": "\n\n".join(user)})
    from app.qwen import chat_json
    answer, concepts = "", []
    try:
        out = await chat_json(msgs, max_tokens=1800, temperature=0.4)
        if isinstance(out, dict):
            answer = str(out.get("answer") or "").strip()
            concepts = [str(c).strip() for c in (out.get("concepts") or [])
                        if str(c).strip()][:5]
    except QwenError:
        pass
    if not answer:
        try:
            answer = (await chat(msgs, max_tokens=1600, temperature=0.4) or "").strip()
        except QwenError as e:
            raise HTTPException(503, f"coach model unavailable: {e}")

    # Per-citation support gate: a claim may only carry a source label its
    # retrieved excerpts support; fabricated attributions are stripped and
    # honestly re-labeled. (The true-content/fake-citation class that
    # whole-answer faithfulness scoring cannot see.)
    from app.grounding.citation_gate import apply_citation_gate
    answer, cite_report = apply_citation_gate(answer, passages)
    concepts = [c for c in concepts if c in answer]

    return {"answer": answer, "concepts": concepts,
            "grounding": {**coverage, "citations": cite_report}}


@router.put("/paper/{aid}/segment/{idx}/blocks")
async def save_segment_blocks(aid: str, idx: int, request: Request):
    """Persist student-edited prose for a section (after a right-click edit)."""
    email = _email(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    blocks = body.get("blocks")
    if not isinstance(blocks, list):
        raise HTTPException(400, "blocks (list) required")
    try:
        paper = await store.save_segment_blocks(email, aid, idx, blocks)
    except ValueError:
        raise HTTPException(400, "bad section index")
    return {"index": idx, "segment": paper["segments"][idx]}


@router.get("/paper/{aid}")
async def get_paper(aid: str, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    paper = await store.load_paper(email, aid)
    if not paper:
        raise HTTPException(404, "No paper started for this assignment")
    stale = bool(paper.get("criteria")) and paper.get("criteria_src_hash") != _desc_hash(asg)
    return {"assignment": asg, "criteria_stale": stale,
            "bibliography": build_bibliography(paper["segments"]), **paper}


@router.get("/paper/{aid}/history")
async def paper_history(aid: str, request: Request):
    """The append-only version trail (newest first) — every committed write,
    nothing ever rewritten. Pair with /history/{v} to inspect a snapshot."""
    email = _email(request)
    if not await store.load_paper(email, aid):
        raise HTTPException(404, "No paper started for this assignment")
    return {"assignment_lms_id": aid,
            "versions": await store.list_versions(email, aid)}


@router.get("/paper/{aid}/history/{version}")
async def paper_version(aid: str, version: int, request: Request):
    email = _email(request)
    snap = await store.get_version(email, aid, version)
    if not snap:
        raise HTTPException(404, "No such version")
    return snap


@router.post("/paper/{aid}/history/{version}/restore")
async def restore_version(aid: str, version: int, request: Request):
    """Non-destructive restore: appends a new version copying the old snapshot.
    The trail keeps everything, including the state being replaced."""
    email = _email(request)
    try:
        paper = await store.revert_to_version(email, aid, version)
    except ValueError:
        raise HTTPException(404, "No such version")
    return paper


_INLINE_TAG = None  # compiled lazily below


def _runs_from_block(b: dict):
    """[(text, bold, italic, underline)] from a block — uses the canvas's
    sanitized inline html when present so the student's formatting survives
    into the exported file; plain text otherwise."""
    import re as _re
    from html import unescape as _unesc
    global _INLINE_TAG
    if _INLINE_TAG is None:
        _INLINE_TAG = _re.compile(r"</?(?:b|strong|i|em|u|br)\s*/?>", _re.I)
    raw = b.get("html") or ""
    if not raw:
        txt = (b.get("text") or "").strip()
        return [(txt, False, False, False)] if txt else []
    out, bold, ital, und, pos = [], 0, 0, 0, 0
    for m in _INLINE_TAG.finditer(raw):
        if m.start() > pos:
            out.append((_unesc(raw[pos:m.start()]), bold > 0, ital > 0, und > 0))
        t = m.group(0).lower()
        closing = t.startswith("</")
        name = t.strip("</> ").rstrip("/").strip()
        if name in ("b", "strong"):
            bold += -1 if closing else 1
        elif name in ("i", "em"):
            ital += -1 if closing else 1
        elif name == "u":
            und += -1 if closing else 1
        elif name == "br":
            out.append(("\n", bold > 0, ital > 0, und > 0))
        pos = m.end()
    if pos < len(raw):
        out.append((_unesc(raw[pos:]), bold > 0, ital > 0, und > 0))
    return [(t, b_, i_, u_) for (t, b_, i_, u_) in out if t]


def _exportable_segments(paper: dict):
    """Every section the student has actually written (draft or approved) —
    with its title, so the document reads as the paper, not loose paragraphs.
    A leading block-heading that duplicates the section title is dropped
    (older drafts stored the title as their first block)."""
    for seg in paper.get("segments") or []:
        blocks = seg.get("blocks") or []
        if not blocks:
            continue
        first = blocks[0]
        if (first.get("type") == "heading" and (first.get("text") or "").strip().lower()
                == (seg.get("title") or "").strip().lower()):
            blocks = blocks[1:]
        if blocks:
            yield {**seg, "blocks": blocks}


@router.get("/paper/{aid}/export.docx")
async def export_paper(aid: str, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    paper = await store.load_paper(email, aid)
    if not paper:
        raise HTTPException(404, "No paper to export")
    from docx import Document
    doc = Document()
    doc.add_heading(asg["title"] if asg else (paper.get("title") or "Paper"), level=0)
    any_content = False
    for seg in _exportable_segments(paper):
        doc.add_heading((seg.get("title") or "").strip() or "Section", level=1)
        for b in seg["blocks"]:
            txt = (b.get("text") or "").strip()
            if not txt:
                continue
            if b.get("type") == "heading":
                doc.add_heading(txt, level=min(3, max(2, b.get("level", 2))))
            else:
                para = doc.add_paragraph()
                for t, b_, i_, u_ in _runs_from_block(b):
                    run = para.add_run(t)
                    run.bold, run.italic, run.underline = b_, i_, u_
            any_content = True
    if not any_content:
        raise HTTPException(400, "Nothing written yet — the export carries your own words only")
    bib = build_bibliography(paper["segments"])
    if bib:
        doc.add_heading("Bibliography", level=1)
        for entry in bib:
            doc.add_paragraph(entry)
    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    fname = ((asg or {}).get("title") or "paper").replace('"', "")[:80] + ".docx"
    return Response(
        content=buf.read(),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@router.get("/paper/{aid}/export.pdf")
async def export_paper_pdf(aid: str, request: Request):
    email = _email(request)
    asg = _assignment(email, aid)
    paper = await store.load_paper(email, aid)
    if not paper:
        raise HTTPException(404, "No paper to export")
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.lib.enums import TA_JUSTIFY
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from xml.sax.saxutils import escape as _esc

    styles = getSampleStyleSheet()
    title_st = ParagraphStyle("PTitle", parent=styles["Title"], fontName="Times-Bold", fontSize=17, spaceAfter=18)
    h_st = ParagraphStyle("PH", parent=styles["Heading2"], fontName="Times-Bold", fontSize=13, spaceBefore=14, spaceAfter=6)
    body_st = ParagraphStyle("PBody", parent=styles["BodyText"], fontName="Times-Roman", fontSize=11.5,
                             leading=17, alignment=TA_JUSTIFY, spaceAfter=10, firstLineIndent=22)
    bib_st = ParagraphStyle("PBib", parent=body_st, firstLineIndent=0, leftIndent=22, spaceAfter=7)

    story = [Paragraph(_esc((asg or {}).get("title") or paper.get("title") or "Paper"), title_st)]
    any_content = False
    sec_st = ParagraphStyle("PSec", parent=h_st, fontSize=14, spaceBefore=18)

    def _markup(b: dict) -> str:
        parts = []
        for t, b_, i_, u_ in _runs_from_block(b):
            t = _esc(t).replace("\n", "<br/>")
            if u_:
                t = f"<u>{t}</u>"
            if i_:
                t = f"<i>{t}</i>"
            if b_:
                t = f"<b>{t}</b>"
            parts.append(t)
        return "".join(parts)

    for seg in _exportable_segments(paper):
        story.append(Paragraph(_esc((seg.get("title") or "").strip() or "Section"), sec_st))
        for b in seg["blocks"]:
            txt = (b.get("text") or "").strip()
            if not txt:
                continue
            story.append(Paragraph(_markup(b) or _esc(txt),
                                   h_st if b.get("type") == "heading" else body_st))
            any_content = True
    if not any_content:
        raise HTTPException(400, "Nothing written yet — the export carries your own words only")
    bib = build_bibliography(paper["segments"])
    if bib:
        story.append(Spacer(1, 12))
        story.append(Paragraph("Bibliography", h_st))
        for entry in bib:
            story.append(Paragraph(_esc(entry), bib_st))

    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=letter, topMargin=1 * inch, bottomMargin=1 * inch,
                      leftMargin=1 * inch, rightMargin=1 * inch).build(story)
    buf.seek(0)
    fname = ((asg or {}).get("title") or "paper").replace('"', "")[:80] + ".pdf"
    return Response(content=buf.read(), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})
