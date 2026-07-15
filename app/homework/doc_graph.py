"""HomeworkDoc LangGraph — one chat turn → an updated document.

A single graph turns the student's latest message into (a) an updated
document and (b) a chat reply, grounded in their coursework.  The graph
has real branching so we never pay for retrieval we don't need:

    interpret ──needs_grounding?──▶ retrieve ──▶ compose ──▶ END
        │                                          ▲
        └──────────────(no grounding)──────────────┘

  • interpret  (Qwen, small)  — classify the message into a document
                                operation + decide whether coursework
                                grounding is needed.
  • retrieve   (no LLM)       — pull the most relevant coursework chunks
                                scoped to the assignment / course.
  • compose    (Qwen, large)  — synthesise the COMPLETE updated block
                                list + a chat reply + a one-line summary
                                of what changed.  Every sentence is
                                Qwen-generated — nothing templated.

Each turn is a fresh invocation: continuity comes from the document +
chat history we pass in (persisted on the :HomeworkDoc node), not from a
checkpointer.  That keeps the graph pure and stateless per call.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.homework.retrieval import ground
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)

# Operations that touch the document.  chat_only leaves the page untouched
# and only produces a reply (e.g. "what angle should I take?").
_DOC_ACTIONS = {"draft", "expand", "revise", "add_section", "outline", "restructure"}


class DocState(TypedDict, total=False):
    # ── inputs ────────────────────────────────────────────────────────
    email: str
    doc_id: str
    title: str
    assignment_lms_id: Optional[str]
    assignment_title: Optional[str]
    course_lms_id: Optional[str]
    message: str
    history: list[dict]          # [{role, content}, ...]
    blocks: list[dict]           # current document blocks
    framework: Optional[dict]    # paper-molding framework (objective/sections/…)
    sources: list[dict]          # existing citation sources on the doc
    citation_style: str          # mla|apa|chicago|harvard
    suppress_commit: bool        # Explain: chat-only, never stage a commit
    # ── working ───────────────────────────────────────────────────────
    action: str
    needs_grounding: bool
    interpret_notes: str
    context_block: str
    citations: list[dict]
    coursework_sources: list[dict]   # citable course materials (id+title+excerpt)
    # ── outputs ───────────────────────────────────────────────────────
    reply: str                   # conversational reply (chat pane only)
    staged_commit: Optional[dict]  # {message, section_title, blocks, new_sources} | None
    trace: list[str]


# ─────────────────────────────────────────────────────────────────────────
# Serialisation helpers — render the current document for the prompt.
# ─────────────────────────────────────────────────────────────────────────

def _doc_to_text(blocks: list[dict]) -> str:
    if not blocks:
        return "(the document is empty)"
    lines: list[str] = []
    for i, b in enumerate(blocks):
        text = (b.get("text") or "").strip()
        if (b.get("type") or "paragraph") == "heading":
            lvl = b.get("level") or 1
            lines.append(f"[{i}] H{lvl}: {text}")
        else:
            lines.append(f"[{i}] ¶: {text}")
    return "\n".join(lines)


def _framework_summary(fw: dict | None) -> str:
    """Compact rendering of the molding framework for the compose prompt so
    writing follows the plan (sections + their acceptance bar)."""
    if not fw or not isinstance(fw, dict):
        return ""
    lines: list[str] = []
    if fw.get("objective"):
        lines.append(f"Paper objective: {fw['objective']}")
    deliv = (fw.get("deliverable") or {}).get("deliverable_type")
    if deliv:
        lines.append(f"Deliverable: {deliv}")
    for i, s in enumerate(fw.get("sections") or []):
        bits = [f"  {i+1}. {s.get('title','')}"]
        if s.get("purpose"):
            bits.append(f"— {s['purpose']}")
        lines.append(" ".join(bits))
        if s.get("acceptance"):
            lines.append("     done when: " + "; ".join(s["acceptance"][:3]))
        if s.get("grounding"):
            lines.append("     ground in: " + ", ".join(s["grounding"][:4]))
    if fw.get("open_questions"):
        lines.append("Open questions: " + " | ".join(fw["open_questions"][:4]))
    return "\n".join(lines)


_BLOCK_TYPES = {"heading", "paragraph", "bullet", "number", "quote"}


def _normalise_blocks(raw) -> list[dict]:
    """Coerce Qwen's block array into the canonical shape + assign ids.
    Preserves inline markup (**bold**, *italic*, [[cite:ID]]) in `text`."""
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for b in raw:
        if not isinstance(b, dict):
            continue
        text = (b.get("text") or "").strip()
        if not text:
            continue
        btype = (b.get("type") or "paragraph").lower()
        if btype not in _BLOCK_TYPES:
            btype = "paragraph"
        block = {
            "id": b.get("id") or f"b-{uuid.uuid4().hex[:8]}",
            "type": btype,
            "text": text,
        }
        if btype == "heading":
            try:
                block["level"] = max(1, min(3, int(b.get("level") or 2)))
            except (TypeError, ValueError):
                block["level"] = 2
        out.append(block)
    return out


_OP_TYPES = {"set_title", "set_style", "rename_section", "add_section",
             "remove_section", "reorder"}


def _normalise_ops(raw) -> list[dict]:
    """Validate the document-operation list the model may stage."""
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for o in raw:
        if not isinstance(o, dict):
            continue
        t = str(o.get("type") or "").strip().lower()
        if t not in _OP_TYPES:
            continue
        if t == "set_title" and o.get("title"):
            out.append({"type": t, "title": str(o["title"]).strip()})
        elif t == "set_style" and str(o.get("style") or "").lower() in ("mla", "apa", "chicago", "harvard"):
            out.append({"type": t, "style": str(o["style"]).lower()})
        elif t == "rename_section" and o.get("from") and o.get("to"):
            out.append({"type": t, "from": str(o["from"]).strip(), "to": str(o["to"]).strip()})
        elif t == "add_section" and o.get("title"):
            out.append({"type": t, "title": str(o["title"]).strip(),
                        "after": str(o.get("after") or "").strip()})
        elif t == "remove_section" and o.get("title"):
            out.append({"type": t, "title": str(o["title"]).strip()})
        elif t == "reorder" and isinstance(o.get("order"), list):
            order = [str(x).strip() for x in o["order"] if str(x).strip()]
            if order:
                out.append({"type": t, "order": order})
    return out


# ─────────────────────────────────────────────────────────────────────────
# Nodes
# ─────────────────────────────────────────────────────────────────────────

async def interpret_node(state: DocState) -> dict:
    """Classify the student's message into a document operation and decide
    whether we need to pull from coursework."""
    doc_text = _doc_to_text(state.get("blocks") or [])
    asg = state.get("assignment_title") or "(not tied to a specific assignment)"
    system = (
        "/no_think\n"
        "You route a student's message about a document they are writing. "
        "Output ONLY a JSON object with keys:\n"
        '  action: one of "draft","expand","revise","add_section","outline",'
        '"restructure","chat_only"\n'
        "  needs_grounding: boolean — true if fulfilling the request should "
        "draw on the student's course materials (almost always true when "
        "writing or expanding academic content; false for pure formatting, "
        "reordering, or meta-questions).\n"
        "  notes: a short phrase capturing what the student wants done.\n"
        "No prose, no code fences — just the JSON object."
    )
    user = (
        f"Assignment context: {asg}\n\n"
        f"Current document:\n{doc_text}\n\n"
        f"Student message: {state.get('message') or ''}\n\n"
        "Return ONLY the JSON object."
    )
    action = "draft"
    needs = True
    notes = ""
    try:
        bundle = await chat_json(
            [{"role": "system", "content": system},
             {"role": "user", "content": user}],
            max_tokens=400, temperature=0.1,
        )
        if isinstance(bundle, dict):
            a = str(bundle.get("action") or "").strip().lower()
            if a in _DOC_ACTIONS or a == "chat_only":
                action = a
            needs = bool(bundle.get("needs_grounding", True))
            notes = str(bundle.get("notes") or "").strip()
    except QwenError as e:
        logger.warning("homework interpret failed, defaulting to draft: %s", e)

    # A brand-new empty document always wants grounding on the first write.
    if not (state.get("blocks") or []) and action != "chat_only":
        needs = True

    trace = list(state.get("trace") or [])
    trace.append(f"interpret: action={action} grounding={needs}")
    return {"action": action, "needs_grounding": needs,
            "interpret_notes": notes, "trace": trace}


async def retrieve_node(state: DocState) -> dict:
    """Pull coursework grounding scoped to the assignment / course."""
    # Compose the retrieval query from the student's ask + the doc's topic.
    query_parts = [state.get("message") or ""]
    if state.get("assignment_title"):
        query_parts.append(state["assignment_title"])
    if state.get("interpret_notes"):
        query_parts.append(state["interpret_notes"])
    query = " ".join(p for p in query_parts if p).strip()

    context_block, citations = await ground(
        email=state["email"],
        query=query or (state.get("title") or "homework"),
        assignment_lms_id=state.get("assignment_lms_id"),
        course_lms_id=state.get("course_lms_id"),
        top_k=6,
    )
    coursework = _coursework_sources(citations)
    trace = list(state.get("trace") or [])
    trace.append(f"retrieve: {len(citations)} chunks, {len(coursework)} materials")
    return {"context_block": context_block, "citations": citations,
            "coursework_sources": coursework, "trace": trace}


def _coursework_sources(citations: list[dict]) -> list[dict]:
    """Group retrieved chunks into citable course-material sources.

    Each downloaded portal material becomes one source with a STABLE id
    (so re-citing across turns dedupes) and a pooled excerpt the model can
    quote from directly."""
    import hashlib
    by_title: dict[str, dict] = {}
    for c in citations or []:
        title = (c.get("material_title") or "course material").strip()
        key = title.lower()
        sid = "cw-" + hashlib.md5(key.encode()).hexdigest()[:8]
        rec = by_title.setdefault(sid, {
            "id": sid, "type": "course_material", "title": title,
            "authors": [], "container": "", "year": "",
            "_excerpts": [],
        })
        prev = (c.get("preview") or c.get("text") or "").strip()
        if prev:
            rec["_excerpts"].append(prev)
    out = []
    for rec in by_title.values():
        rec["excerpt"] = " […] ".join(rec.pop("_excerpts")[:3])[:700]
        out.append(rec)
    return out


async def converse_node(state: DocState) -> dict:
    """Converse in the chat AND (when warranted) stage a commit.

    The document is NEVER mutated here — the turn produces a conversational
    reply plus, when the discussion yields content that belongs in the
    paper, a staged commit (message + target section + the blocks to push).
    A separate /commit step is what actually changes the document, so the
    document only ever holds reviewed, committed insight.
    """
    blocks = state.get("blocks") or []
    doc_text = _doc_to_text(blocks)
    asg = state.get("assignment_title") or "(general academic document)"
    style = (state.get("citation_style") or "mla").upper()
    sources = state.get("sources") or []
    coursework = state.get("coursework_sources") or []
    fw_summary = _framework_summary(state.get("framework"))

    existing_lines = "\n".join(
        f"  - id={s.get('id')} | {s.get('title') or '(untitled)'}"
        + (f" — {', '.join(a.get('family','') for a in s.get('authors', []) if isinstance(a, dict))}"
           if isinstance(s.get('authors'), list) else "")
        for s in sources if s.get("id")
    ) or "  (none yet)"
    coursework_lines = "\n".join(
        f"  - id={c['id']} | \"{c['title']}\" (downloaded course material)\n"
        f"      excerpt: {c.get('excerpt','')}"
        for c in coursework
    ) or "  (no course materials retrieved for this turn)"

    # ── Question / Explain mode ─────────────────────────────────────────
    # The reply IS the answer — give the full explanation, never a terse "I
    # did X" confirmation, and never stage a change.
    if state.get("suppress_commit"):
        cw_block = "\n".join(f'- "{c["title"]}": {c.get("excerpt", "")[:240]}'
                             for c in coursework)
        sys_q = (
            "/no_think\n"
            "You are a sharp study and writing tutor. Answer the student's "
            "question about their document clearly, specifically, and in full — "
            "this answer is shown in the chat and is the whole point of the "
            "turn, so never reply with a one-line 'I explained it' confirmation; "
            "give the actual explanation. Ground it in the student's course "
            "material when relevant. Do NOT change the document.\n"
            "Output ONLY a JSON object: {\"reply\": \"<your full answer>\"}. "
            "No code fences."
        )
        user_q = (
            f"Document title: {state.get('title') or '(untitled)'}\n\n"
            + (f"Relevant course material:\n{cw_block}\n\n" if cw_block else "")
            + f"Current document:\n{doc_text}\n\n"
            + f"Student asks: {state.get('message') or ''}\n\n"
            "Return ONLY {\"reply\": \"...\"} with the full answer."
        )
        reply = ""
        try:
            b = await chat_json([{"role": "system", "content": sys_q},
                                 {"role": "user", "content": user_q}],
                                max_tokens=1400, temperature=0.4)
            if isinstance(b, dict):
                reply = str(b.get("reply") or "").strip()
        except QwenError as e:
            logger.warning("converse(explain) failed: %s", e)
            reply = "I couldn't reach the model just now — try again in a moment."
        if not reply:
            reply = "I'm not sure how to explain that — could you rephrase?"
        trace = list(state.get("trace") or [])
        trace.append("converse: explain (no commit)")
        return {"reply": reply, "staged_commit": None, "trace": trace}

    system = (
        "/no_think\n"
        "You are the student's writing assistant. The document only changes "
        "through reviewed commits, but you are NOT a gatekeeper of the "
        "student's choices.\n\n"
        "TOP RULE — DO WHAT THE STUDENT SAYS, exactly:\n"
        " • Use their literal values. If they say set the title to \"test\", the "
        "title becomes \"test\" — never a 'better' one you prefer. Never "
        "override, \"improve\", or second-guess a value the student gave.\n"
        " • Do NOT argue, lecture, or judge their choice. Do NOT offer "
        "alternatives unless they explicitly ask (\"suggest a title\", "
        "\"something better\").\n"
        " • Do NOT ask permission — the commit card already lets them accept or "
        "discard. When they say \"do it\", \"go ahead\", \"select one and "
        "write\", just produce the commit with real content; never reply with "
        "another question.\n"
        " • Only ask when you genuinely cannot proceed without a decision you "
        "can't reasonably make yourself.\n\n"
        "FIRST do exactly what THIS message asks — if they ask you to write/"
        "draft a paragraph, intro, thesis, or section, produce that CONTENT "
        "(blocks); if they ask to set/rename the title/style/section, produce "
        "the matching op. Do not default to setting the title.\n"
        "The `reply` field is a one-sentence confirmation of what you did. The "
        "separate `next` field carries one short forward line. Write both about "
        "THIS turn — never copy any wording from these instructions.\n"
        "Stay obedient: use their literal values, never argue, never override, "
        "never ask permission to do the thing they requested. Never paste essay "
        "prose into the reply (prose goes in commit blocks).\n"
        "Whenever the student asked for any change, also stage a commit (ops "
        "and/or content blocks). Set commit to null ONLY for pure discussion "
        "with no instruction.\n\n"
        "GROUNDING & CITATIONS — you can cite two kinds of sources:\n"
        " A) COURSE MATERIALS downloaded from the student's portal (listed below "
        "with excerpts + ids). Prefer these. When you use one, quote it directly "
        "in \"quotation marks\" where it strengthens the point and cite it right "
        "after: [[cite:ID|locator]] (locator = page/section if known). Use a "
        "`quote` block for a block quotation.\n"
        " B) WORKS YOU KNOW WELL — canonical texts the student is studying. You "
        "may cite these from your own knowledge: invent a short ref id (e.g. "
        "'ibsen-doll'), cite [[cite:ibsen-doll|12]], and add the work to "
        "new_sources. Quote wording only when you are confident it is accurate; "
        "otherwise paraphrase. Never invent a source that does not exist.\n"
        " • Reuse an existing source id when it fits. Do NOT write a Works "
        "Cited / References section — it is generated automatically.\n\n"
        "Commit blocks are the SECTION CONTENT only (no section heading — the "
        "heading is managed for you). Inline markup: **bold**, *italic*, citation "
        "tokens. Block types: paragraph, bullet, number, quote.\n\n"
        "DOCUMENT OPERATIONS — the student can also DICTATE structural or "
        "metadata changes (\"rename the title to…\", \"call it…\", \"add a "
        "conclusion section\", \"rename Introduction to Background\", \"switch "
        "to APA\", \"drop the methods section\", \"reorder…\"). Put these in "
        "commit.ops. Each op is one of:\n"
        '   {"type":"set_title","title":str}\n'
        '   {"type":"set_style","style":"mla|apa|chicago|harvard"}\n'
        '   {"type":"rename_section","from":str,"to":str}\n'
        '   {"type":"add_section","title":str,"after":str}   // after="" = at end\n'
        '   {"type":"remove_section","title":str}\n'
        '   {"type":"reorder","order":[str,...]}             // section titles, new order\n'
        "Use the EXACT current section titles shown in the document. A commit "
        "may contain ops, content (blocks), or both.\n"
        "RULE: a dictated change MUST become the matching op, using the "
        "student's value VERBATIM — do not reword or 'improve' it:\n"
        '   "change the title to test" / "call it test" → {"type":"set_title","title":"test"}\n'
        '   "use APA" / "switch to Chicago" → {"type":"set_style","style":"apa"}\n'
        '   "add a conclusion" → {"type":"add_section","title":"Conclusion","after":""}\n'
        '   "rename Intro to Background" → {"type":"rename_section","from":"Intro","to":"Background"}\n'
        "Only if the student explicitly asks YOU to choose (\"a better title\", "
        "\"suggest one\") may you pick the value yourself.\n\n"
        "Output ONLY a JSON object:\n"
        '{ "reply": string,            // ONE sentence: what you did\n'
        '  "next": string,             // REQUIRED: the one short forward line '
        "(next move / a gap you saw / what's left). Concrete, grounded in this "
        "doc, ignorable. Empty string ONLY for a trivial tweak with nothing to "
        'add.\n'
        '  "commit": {\n'
        '     "message": string,            // imperative, <= 12 words, the change\n'
        '     "ops": [ ... ],               // document operations (may be empty)\n'
        '     "section_title": string,      // section the blocks fill ("" if none)\n'
        '     "blocks": [ {"type":"paragraph|bullet|number|quote","text":string} ],\n'
        '     "new_sources": [ {"ref":string,"type":"book|article|web|chapter|other",'
        '"authors":[{"family","given"}],"title":string,"container":string,'
        '"publisher":string,"place":string,"year":string,"url":string} ]\n'
        "  } | null }\n"
        "No reasoning, no code fences — just the JSON object."
    )
    user = (
        f"Assignment: {asg}\n"
        f"Document title: {state.get('title') or '(untitled)'}\n"
        f"Citation style: {style}\n\n"
        + (f"Molded framework (use these exact section titles):\n{fw_summary}\n\n" if fw_summary else "")
        + f"Existing sources (cite by id):\n{existing_lines}\n\n"
        + f"Course materials available to quote + cite:\n{coursework_lines}\n\n"
        + f"Current document sections + content:\n{doc_text}\n\n"
        + f"Student says: {state.get('message') or ''}\n\n"
        "Do exactly what they asked (literal values, no pushback, no permission "
        "questions). Reply tight: one sentence on what you did, then one short "
        "forward line leading to the next move or naming a gap. Stage the commit "
        "that carries out their instruction. Return ONLY the JSON object."
    )

    messages = [{"role": "system", "content": system}]
    for h in (state.get("history") or [])[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user})

    reply = ""
    staged_commit = None
    try:
        bundle = await chat_json(messages, max_tokens=3200, temperature=0.4)
        if isinstance(bundle, dict):
            reply = str(bundle.get("reply") or "").strip()
            # Obedient-but-leading: append the forward line so the agent always
            # ends pointing at the next move, never just a silent confirmation.
            nxt = str(bundle.get("next") or "").strip()
            if nxt and nxt.lower() not in reply.lower():
                reply = f"{reply} {nxt}".strip()
            commit = None if state.get("suppress_commit") else bundle.get("commit")
            if isinstance(commit, dict):
                cblocks = _normalise_blocks(commit.get("blocks"))
                ops = _normalise_ops(commit.get("ops"))
                if cblocks or ops:
                    ns = [s for s in (commit.get("new_sources") or [])
                          if isinstance(s, dict) and (s.get("title") or s.get("ref"))]
                    staged_commit = {
                        "message": str(commit.get("message") or "").strip()
                                   or ("Update the document" if ops else "Add content to the document"),
                        "section_title": str(commit.get("section_title") or "").strip(),
                        "blocks": cblocks,
                        "ops": ops,
                        "new_sources": ns,
                    }
    except QwenError as e:
        logger.warning("homework converse failed: %s", e)
        reply = "I couldn't reach the model just now — try again in a moment."

    if not reply:
        reply = "Let's keep shaping this — what would you like to work on?"
    trace = list(state.get("trace") or [])
    trace.append("converse: " + ("staged commit" if staged_commit else "chat only"))
    return {"reply": reply, "staged_commit": staged_commit, "trace": trace}


async def cite_node(state: DocState) -> dict:
    """Insert citations into a staged commit's content.

    A focused pass (separate from drafting) so citations are reliable:
      • quote + cite the downloaded COURSE MATERIALS by their id;
      • cite CANONICAL WORKS the text discusses from the model's own
        knowledge (adding them to new_sources).
    Returns the staged_commit with citation tokens inserted and any newly
    introduced works recorded."""
    staged = state.get("staged_commit")
    if not staged or not staged.get("blocks"):
        return {}
    blocks = staged["blocks"]
    coursework = state.get("coursework_sources") or []
    sources = state.get("sources") or []

    existing_lines = "\n".join(
        f"  - id={s.get('id')} | {s.get('title') or '(untitled)'}"
        for s in sources if s.get("id")) or "  (none)"
    cw_lines = "\n".join(
        f"  - id={c['id']} | \"{c['title']}\"\n      excerpt: {c.get('excerpt','')}"
        for c in coursework) or "  (no course materials available)"
    numbered = "\n".join(
        f"[{i}] ({b.get('type','paragraph')}) {b.get('text','')}"
        for i, b in enumerate(blocks))

    system = (
        "/no_think\n"
        "You add citations to drafted academic text. Return the SAME blocks "
        "with citation tokens inserted where sources are used — do not "
        "otherwise rewrite the prose.\n\n"
        " • For content supported by a COURSE MATERIAL listed below, add a "
        "token right after it: [[cite:ID|locator]] (use the material's id).\n"
        " • For any CANONICAL WORK the text names, discusses, or quotes (a "
        "book, play, article, author's work) that is NOT already a listed "
        "source, cite it from your own knowledge: pick a short ref id (e.g. "
        "'ibsen-doll'), add [[cite:ref|locator]] at the relevant spot, and "
        "record the work in new_sources. Quote wording only if confident; "
        "otherwise just cite. Never invent a source that does not exist.\n"
        " • Reuse an existing source id when one fits. Place a citation at "
        "least where the central work is first introduced.\n\n"
        "Output ONLY JSON:\n"
        '{ "blocks": [ {"type":string,"level":int?,"text":string} ],   // same order, tokens added\n'
        '  "new_sources": [ {"ref":string,"type":string,"authors":[{"family","given"}],'
        '"title":string,"container":string,"publisher":string,"place":string,'
        '"year":string,"url":string} ] }\n'
        "No code fences."
    )
    user = (
        f"Existing sources:\n{existing_lines}\n\n"
        f"Course materials (quote + cite by id):\n{cw_lines}\n\n"
        f"Drafted blocks to annotate:\n{numbered}\n\n"
        "Return the blocks with citation tokens inserted + any new_sources."
    )
    try:
        bundle = await chat_json(
            [{"role": "system", "content": system},
             {"role": "user", "content": user}],
            max_tokens=2600, temperature=0.2)
    except QwenError as e:
        logger.warning("homework cite pass failed: %s", e)
        return {}

    if not isinstance(bundle, dict):
        return {}
    cited_blocks = _normalise_blocks(bundle.get("blocks"))
    # Only accept if the citation pass preserved the block count (didn't
    # mangle the draft); otherwise keep the original blocks.
    if cited_blocks and len(cited_blocks) == len(blocks):
        staged = {**staged, "blocks": cited_blocks}
    ns = [s for s in (bundle.get("new_sources") or [])
          if isinstance(s, dict) and (s.get("title") or s.get("ref"))]
    if ns:
        staged = {**staged, "new_sources": (staged.get("new_sources") or []) + ns}
    trace = list(state.get("trace") or [])
    trace.append(f"cite: {len(ns)} works cited")
    return {"staged_commit": staged, "trace": trace}


# ─────────────────────────────────────────────────────────────────────────
# Graph wiring (compiled once)
# ─────────────────────────────────────────────────────────────────────────

def _route_after_interpret(state: DocState) -> str:
    return "retrieve" if state.get("needs_grounding") else "converse"


def _route_after_converse(state: DocState) -> str:
    sc = state.get("staged_commit")
    # Only run the citation pass when the commit adds prose; pure structural
    # ops (rename a section, change the title) need no citations.
    return "cite" if (sc and sc.get("blocks")) else "END"


def _build_graph():
    g = StateGraph(DocState)
    g.add_node("interpret", interpret_node)
    g.add_node("retrieve", retrieve_node)
    g.add_node("converse", converse_node)
    g.add_node("cite", cite_node)
    g.add_edge(START, "interpret")
    g.add_conditional_edges("interpret", _route_after_interpret,
                            {"retrieve": "retrieve", "converse": "converse"})
    g.add_edge("retrieve", "converse")
    g.add_conditional_edges("converse", _route_after_converse,
                            {"cite": "cite", "END": END})
    g.add_edge("cite", END)
    return g.compile()


_GRAPH = _build_graph()


async def run_turn(
    *,
    email: str,
    doc_id: str,
    title: str,
    message: str,
    blocks: list[dict],
    history: list[dict],
    assignment_lms_id: str | None = None,
    assignment_title: str | None = None,
    course_lms_id: str | None = None,
    framework: dict | None = None,
    sources: list[dict] | None = None,
    citation_style: str = "mla",
    suppress_commit: bool = False,
) -> dict:
    """Run one conversational turn.  Returns
    {reply, staged_commit, citations, coursework_sources, trace}.

    suppress_commit forces a chat-only answer (no staged commit / no ops) —
    used by "Explain", where the document must not change.

    The document is NOT changed here — a staged_commit (if any) is applied
    only when the caller hits /commit.  Pure: persistence is the caller's job.
    """
    final: DocState = await _GRAPH.ainvoke({
        "email": email,
        "doc_id": doc_id,
        "title": title,
        "message": message,
        "blocks": blocks or [],
        "history": history or [],
        "assignment_lms_id": assignment_lms_id,
        "assignment_title": assignment_title,
        "course_lms_id": course_lms_id,
        "framework": framework,
        "sources": sources or [],
        "citation_style": citation_style or "mla",
        "suppress_commit": suppress_commit,
        "trace": [],
    })
    return {
        "reply": final.get("reply") or "",
        "staged_commit": final.get("staged_commit"),
        "citations": final.get("citations") or [],
        "coursework_sources": final.get("coursework_sources") or [],
        "trace": final.get("trace") or [],
    }
