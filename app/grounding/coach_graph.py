"""Configurable Coach grounding — a LangGraph.

The student controls which reference material the Coach may use (checkboxes → a
saved source selection). This graph reads the ACTIVE sources (institution-available
∩ student-enabled, app.grounding.institution) and grounds the answer in exactly
those pools — nothing more. Uncheck the Eastern Fathers and that corpus vanishes
from retrieval, the prompt, and the citations; no code branch per denomination.

When more than one *tradition* is active the answer is produced as SEPARATE
per-tradition sections (Eastern / Western / …) plus a synthesis, so the East and
West responses render as distinct, colour-coded panels rather than one blended
blob. Every substantive theological claim carries a short verbatim quotation and a
Turabian-formatted source, so each claim can be traced and interrogated.

Flow (genuine generate → evaluate → refine, per the patristic-lens contract):

    resolve_sources → retrieve → assemble → ┬─(no grounding)→ abstain → END
                                            └─(grounded)────→ generate → judge ─┐
                        END ←(faithful/unverified)──────────────────────────────┤
             prep_retry → generate  ←(unfaithful, 1st time)──────────────────────┤
                        downgrade → END  ←(unfaithful, after retry)──────────────┘

Retrieval is lexical for the student's own coursework and keyword/semantic for the
shared corpora (app.patristics.schema.semantic_search(graph_name=...)); the N9
LLM-judge (app.patristics.coach_grounding.judge_faithfulness) gates every answer.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph

from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts
from app.qwen import chat_json as qwen_chat_json, QwenError
from app.patristics.schema import semantic_search
from app.config import settings
from app.patristics.coach_grounding import judge_faithfulness
from app.grounding.sources import tradition_label, order_traditions

logger = logging.getLogger(__name__)

CORPUS_K = 4

_EXT_RE = re.compile(r"\.(pdf|docx?|txt|md|pptx?|rtf)$", re.I)


class CoachState(TypedDict, total=False):
    # inputs
    email: str
    question: str
    history: list[dict]
    top_k: int
    # resolved config
    sources: list[dict]            # [{key,label,kind,graph_name,tradition}]
    traditions: list[dict]         # [{id,label}] — active corpus traditions, ordered
    # intent routing
    intent: str                    # 'planning' (assignment record) | 'content' (retrieval)
    plan_facts: list[dict]         # structured rows behind the planning context block
    # retrieval
    student_context: str
    corpus_context: str
    context_blocks: str
    citations: list[dict]
    agency: str
    performance: str
    # generation / gate
    retried: bool
    retry_extra: str
    answer: str                    # flat text (history + judge)
    sections: list[dict]           # [{tradition,label,body}] when multi-tradition
    synthesis: str
    verdict: dict
    # output
    result: dict


# ── helpers ───────────────────────────────────────────────────────────────────

def _turabian(c: dict) -> str:
    """A Turabian-style reference from the metadata we actually have — never
    fabricating publisher/year we don't hold. Patristic: 'Author, Work locator.';
    coursework: the cleaned document title."""
    if c.get("kind") == "patristic":
        parts = [x for x in (c.get("father"), c.get("work")) if x]
        base = ", ".join(parts) if parts else (c.get("material_title") or "Patristic source")
        ref = f" {c['ref']}" if c.get("ref") else ""
        return (base + ref).strip().rstrip(".") + "."
    title = _EXT_RE.sub("", c.get("material_title") or "Course material")
    return title.strip().rstrip(".") + "."


def _cite_label_from_passage(p: dict) -> str:
    parts = [x for x in (p.get("father"), p.get("work")) if x]
    base = ", ".join(parts) if parts else (p.get("material") or "Patristic source")
    return base + (f" {p['ref']}" if p.get("ref") else "")


# ── nodes ─────────────────────────────────────────────────────────────────────

async def _resolve_active(email: str) -> tuple[list[dict], list[dict]]:
    """Active sources (as dicts) + ordered traditions for a student. Used by both
    the graph node and run_coach (so the cache key can be computed up front)."""
    from app.grounding.institution import active_sources_for
    active = await active_sources_for(email)
    trad_ids: list[str] = []
    for s in active:
        # only AUTHORITY lenses define the traditions being compared —
        # context shelves never become a comparison section
        if s.role == "authority" and s.tradition and s.tradition not in trad_ids:
            trad_ids.append(s.tradition)
    traditions = [{"id": t, "label": tradition_label(t)} for t in order_traditions(trad_ids)]
    sources = [{"key": s.key, "label": s.label, "kind": s.kind,
                "graph_name": s.graph_name, "tradition": s.tradition,
                "role": s.role, "category": s.category} for s in active]
    return sources, traditions


async def resolve_sources(state: CoachState) -> dict:
    if state.get("sources"):        # pre-resolved by run_coach (for the cache key)
        return {}
    sources, traditions = await _resolve_active(state["email"])
    return {"sources": sources, "traditions": traditions}


def _score_lexical(question: str, chunks: list[dict], top_k: int) -> list[dict]:
    """TF-IDF-weighted keyword scoring. Raw counts let ubiquitous words
    ('scripture', 'prophet') drown the rare terms that actually identify the
    right document ('Ishmaelites' in 2 of 5000 chunks) — rarity IS the
    signal in a theological corpus where every text mentions God."""
    import math
    terms = list(dict.fromkeys(re.findall(r"[a-z]{3,}", question.lower())))
    if not terms or not chunks:
        return chunks[:top_k]
    lows = [(c.get("text") or "").lower() for c in chunks]
    n = len(lows)
    idf = {}
    for t in terms:
        df = sum(1 for lt in lows if t in lt)
        idf[t] = math.log((n + 1) / (df + 1)) + 1.0
    # Saturated TF (1 + log tf) × idf — BM25-style: a passage that repeats a
    # ubiquitous query word many times can't dominate the passage that also
    # matches the rare, discriminating term. Raw unbounded tf let "sacrament"×15
    # outrank the on-point "confession" passage.
    scored = [{**dict(c),
               "score": float(sum((1.0 + math.log(lt.count(t))) * idf[t]
                                   for t in terms if t in lt))}
              for c, lt in zip(chunks, lows)]
    scored.sort(key=lambda x: x["score"], reverse=True)
    top = [t for t in scored[:top_k] if t["score"] > 0] or scored[:top_k]
    return top


async def classify_intent(state: CoachState) -> dict:
    """Agentic intent triage — the LLM decides, no keyword rules (core
    principle: every intelligent decision is an agent's, not date math or
    string matching).

      planning — the student asks WHAT work to do: what's next / due /
                 how to prioritise across assignments. Answered from the
                 assignment MASTER RECORD, not chunk retrieval.
      content  — the student asks about ideas, readings, concepts, or
                 help understanding/writing material. Existing path.

    Fails open to 'content' (the pre-routing behaviour) if Qwen is away."""
    question = state.get("question") or ""
    recent = "\n".join(
        f"{h.get('role')}: {(h.get('content') or '')[:200]}"
        for h in (state.get("history") or [])[-2:]
        if h.get("role") in ("user", "assistant"))
    try:
        bundle = await qwen_chat_json([
            {"role": "system", "content": (
                "/no_think You classify ONE student question for a study "
                "coach.\n"
                "planning = asks what work to do or when: next/upcoming "
                "assignments, due dates, deadlines, workload, what to focus "
                "on or prioritise across their courses.\n"
                "content = asks to understand, discuss, or write about "
                "course material, readings, concepts, or theology — even if "
                "an assignment is mentioned as the occasion.\n"
                'Output ONLY {"intent": "planning"} or {"intent": "content"}.')},
            {"role": "user", "content": (
                (f"Recent turns:\n{recent}\n\n" if recent else "")
                + f"Question: {question}")},
        ], max_tokens=60, temperature=0.0)
        intent = str((bundle or {}).get("intent") or "").strip().lower()
    except QwenError as e:
        logger.warning("[coach] intent classify unavailable, defaulting to content: %s", e)
        intent = "content"
    return {"intent": intent if intent == "planning" else "content"}


def route_after_classify(state: CoachState) -> str:
    return "load_plan_facts" if state.get("intent") == "planning" else "retrieve"


async def load_plan_facts(state: CoachState) -> dict:
    """Planning branch — ground the answer in the assignment MASTER RECORD
    (:LMSAssignment via the Populi assignments-index crawl / LMS crawler),
    not chunk retrieval. The record block IS the faithfulness context, so
    every date/points claim in the answer has a literal premise for the
    HHEM gate — no gate bypass.

    Field names differ between writers (Populi: points/due_window/
    weight_pct/deliverable_kind/description_clean; agents crawler:
    points_possible/submission_status) — coalesce both shapes."""
    email = state["email"]
    today = datetime.now(timezone.utc).date().isoformat()
    graph = get_student_graph(email)
    try:
        rows = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            // status vocabularies differ per writer ('active' from calendar,
            // 'open' from the LMS crawl, absent from Populi) — exclude only
            // explicitly-inactive lifecycle states rather than allowlisting.
            WHERE NOT coalesce(a.status, '') IN ['dropped', 'deleted', 'inactive']
            RETURN a.lms_id AS lms_id, a.title AS title,
                   coalesce(c.code, c.title, '?') AS course,
                   a.due_date AS due_date,
                   coalesce(a.points, a.points_possible) AS points,
                   a.weight_pct AS weight_pct,
                   a.deliverable_kind AS kind,
                   a.due_window AS due_window,
                   coalesce(a.submission_workflow, a.submission_status) AS submission,
                   a.submission_score AS score,
                   left(coalesce(a.description_clean, a.description, ''), 280) AS req
            ORDER BY coalesce(a.due_date, '9999') ASC
            LIMIT 40
            """, {}).result_set
    except Exception as e:
        logger.warning("[coach] plan facts query failed: %s", e)
        rows = []

    facts = [dict(zip(
        ["lms_id", "title", "course", "due_date", "points", "weight_pct",
         "kind", "due_window", "submission", "score", "req"], r)) for r in rows]
    if not facts:
        return {"plan_facts": [], "student_context": "", "corpus_context": "",
                "context_blocks": "", "citations": []}

    def _line(a: dict) -> str:
        bits = [f"- \"{a['title']}\" ({a['course']}) — due {a['due_date'] or 'no date recorded'}"]
        if a.get("due_window"):
            bits.append(f" (window: {a['due_window']})")
        if a.get("points") is not None:
            bits.append(f"; {a['points']} points")
        if a.get("weight_pct") is not None:
            bits.append(f"; {a['weight_pct']}% of course grade")
        if a.get("kind"):
            bits.append(f"; type: {a['kind']}")
        if a.get("submission"):
            bits.append(f"; submission: {a['submission']}"
                        + (f" (score {a['score']})" if a.get("score") is not None else ""))
        line = "".join(bits)
        if a.get("req"):
            line += f"\n  requirements: {' '.join(a['req'].split())}"
        return line

    upcoming = [a for a in facts
                if (a.get("due_date") or "9999") >= today and not a.get("score")]
    past = [a for a in facts if a not in upcoming][-5:]

    block_lines = [
        f"[ASSIGNMENT RECORD — authoritative index of the student's LMS "
        f"assignments; today is {today}]"]
    if upcoming:
        block_lines.append("UPCOMING (soonest first):")
        block_lines += [_line(a) for a in upcoming[:15]]
    if past:
        block_lines.append("PAST / SUBMITTED (most recent last):")
        block_lines += [_line(a) for a in past]
    block = "\n".join(block_lines)

    citations = [{
        "chunk_id": f"assignment:{a['lms_id']}",
        "material_title": f"{a['title']} — due {a['due_date'] or 'no date'}",
        "source": "coursework", "source_key": "coursework",
        "tradition": None, "tradition_label": tradition_label(None),
        "kind": "assignment", "score": 1.0,
        "preview": (a.get("req") or a["title"])[:200],
    } for a in (upcoming[:15] or past)]

    return {"plan_facts": facts, "student_context": block,
            "corpus_context": "", "context_blocks": block,
            "citations": citations}


async def retrieve(state: CoachState) -> dict:
    """Fan retrieval out over ONLY the active sources."""
    email, question = state["email"], state["question"]
    top_k = int(state.get("top_k") or 8)

    student_context = ""
    citations: list[dict] = []
    corpus_blocks: list[str] = []

    for s in state.get("sources", []):
        if s["kind"] == "coursework":
            graph = get_student_graph(email)
            chunks = rows_to_dicts(graph.query(
                """
                MATCH (m)-[:HAS_CHUNK]->(c:LMSChunk {student_email: $email})
                WHERE (m:LMSResource OR m:LMSAssignment)
                  AND coalesce(c.quality,'') <> 'unreadable' 
                RETURN c.id AS id, c.text AS text,
                       coalesce(m.title, m.name) AS material_title, labels(m)[0] AS source
                LIMIT 20000
                """, {"email": email}))
            if not chunks:
                continue
            top = _score_lexical(question, chunks, top_k)
            for t in top:
                citations.append({
                    "chunk_id": t["id"], "material_title": t["material_title"],
                    "source": "coursework", "source_key": "coursework",
                    "tradition": None, "tradition_label": tradition_label(None),
                    "kind": "coursework",
                    "score": round(t["score"], 4), "preview": (t["text"] or "")[:200],
                })
            student_context = "\n\n".join(
                f"[Source: {t['material_title']}]\n{t['text']}" for t in top)

        elif s["kind"] == "corpus" and s.get("graph_name"):
            try:
                passages = await semantic_search(question, k=CORPUS_K,
                                                 graph_name=s["graph_name"],
                                                 category=s.get("category"))
            except Exception as e:  # additive + fail-open — a corpus outage never blocks
                logger.warning("[coach] corpus %s retrieval failed: %s", s["key"], e)
                passages = []
            if not passages:
                continue
            tlabel = tradition_label(s.get("tradition"))
            if s.get("role") == "context":
                header = (f"[CONTEXT SHELF: {s.get('label') or s['key']}] historical/background "
                          f"material the student deliberately opened — it may INFORM the answer "
                          f"as clearly labeled context, but it carries NO doctrinal authority and "
                          f"is NOT a tradition's voice; never present it as one. Cite with the "
                          f"exact label shown; never invent a source:")
            else:
                header = (f"[TRADITION: {s.get('tradition') or s['key']} — {tlabel}] "
                          f"shared reference passages (cite any you use with the exact label "
                          f"shown; NEVER invent a source, work, or quotation):")
            lines = [header]
            for p in passages:
                label = _cite_label_from_passage(p)
                lines.append(f"\n(cite in text as: {label})\n{(p.get('text') or '').strip()}")
                citations.append({
                    "chunk_id": p.get("ref") or "",
                    "material_title": label,
                    "source": s["key"], "source_key": s["key"],
                    "tradition": s.get("tradition"), "tradition_label": tlabel,
                    "kind": p.get("kind") or "patristic",
                    "father": p.get("father") or "", "work": p.get("work") or "",
                    "ref": p.get("ref") or "",
                    "score": round(float(p.get("score") or 0.0), 4),
                    "preview": (p.get("text") or "")[:200],
                })
            corpus_blocks.append("\n".join(lines))

    corpus_context = "\n\n".join(corpus_blocks)
    context_blocks = "\n\n".join(b for b in (student_context, corpus_context) if b)
    return {
        "student_context": student_context,
        "corpus_context": corpus_context,
        "context_blocks": context_blocks,
        "citations": citations,
    }


async def assemble(state: CoachState) -> dict:
    """Agency block (the student's North Star) — grounds tone, not facts."""
    from app.api.coach import _agency_block   # lazy: avoid import cycle
    try:
        agency = _agency_block(state["email"])
    except Exception:
        agency = ""
    try:
        from app.grounding.performance import performance_block
        performance = await performance_block(state["email"])
    except Exception:
        performance = ""
    return {"agency": agency, "performance": performance}


def route_after_assemble(state: CoachState) -> str:
    return "generate" if state.get("context_blocks") else "abstain"


async def abstain(state: CoachState) -> dict:
    """Real abstention (N12) — nothing grounds, so we say so instead of inventing."""
    if state.get("intent") == "planning":
        answer = ("I don't have any assignments indexed for your courses yet, so I "
                  "won't guess at deadlines or priorities. Once your course sync "
                  "finishes I can tell you exactly what's due next and what it's "
                  "worth.")
    else:
        answer = ("None of your enabled sources have material that speaks to this "
                  "yet — rather than guess, I'd point you to sync your courses, ask "
                  "about a topic they cover, or enable more reference sources.")
    return {"result": {
        "ok": True,
        "answer": answer,
        "citations": [], "references": [], "sections": [], "synthesis": "",
        "grounded": False, "abstained": True,
        "intent": state.get("intent", "content"),
        "sources_used": [s["key"] for s in state.get("sources", [])],
        "faithfulness": {"verdict": "abstained", "unsupported": []},
    }}


_QUOTE_RULE = (
    "Support each substantive theological claim with a SHORT verbatim quotation "
    "(≤25 words, in double quotes) taken word-for-word from the passages, and "
    "name its source inline exactly as its '(cite in text as: ...)' label shows. "
    "NEVER invent a quotation, source, Father, work, or citation."
)


def _base_system() -> str:
    return (
        "You are a study COACH for a college theology student — your job is to "
        "maximise the trajectory of their learning, not just answer. Ground every "
        "factual claim ONLY in the retrieved context below. If the context does NOT "
        "contain what is needed to answer, do not fill the gap from your own "
        "knowledge or training: state plainly what the sources DO cover and what "
        "they do not, and stop. A short honest 'the passages here discuss X but "
        "don't address Y' is always better than a confident claim you cannot tie to "
        "a passage. Be pedagogical: explain "
        "the idea, then a concrete example. If a PERFORMANCE SNAPSHOT is provided "
        "and the question genuinely touches a demonstrated weak spot, say so and "
        "steer their next step; if it doesn't relate, don't force it.  "
        + _QUOTE_RULE + "\n\n"
    )


def _system_prompt(state: CoachState) -> str:
    if state.get("intent") == "planning":
        return (
            "You are a study COACH helping a college student steward their time "
            "and attention. The ASSIGNMENT RECORD below is the ONLY source of "
            "truth about their work: use only assignments that appear in it, "
            "name each by its exact title, and state dates, points and weights "
            "EXACTLY as written there — never compute relative dates ('in 3 "
            "days') and never invent an assignment, date, or requirement. "
            "Recommend 1–2 priorities and say WHY from the record (soonest due "
            "date, points, weight, requirements). Frame the plan as an "
            "invitation, never shame. If the record lacks something the student "
            "asks about, say so plainly.\n\n"
            "Output ONLY a JSON object with key \"answer\" (string). No "
            "reasoning, no preamble, no code fences."
        )
    traditions = state.get("traditions") or []
    if len(traditions) >= 1 and state.get("corpus_context"):
        order = "; ".join(f'"{t["id"]}" ({t["label"]})' for t in traditions)
        return (
            _base_system() +
            "The student has enabled more than one tradition, so answer each "
            "SEPARATELY.  Output ONLY a JSON object of the form "
            '{"sections":[{"tradition":"<id>","body":"<answer>"}],"synthesis":"<text>"}.  '
            f"Produce EXACTLY one section per tradition, in this order: {order}.  "
            "Ground each section ONLY in that tradition's passages (each shared block "
            "is tagged [TRADITION: <id> — <label>]) plus the student's own course "
            "materials where they pertain.  If a tradition's passages do NOT actually "
            "address the question, say so briefly in that section (name what they do "
            "cover) instead of inventing an answer from general knowledge.  In the "
            "synthesis, say where the traditions "
            "frame the idea at complementary levels of granularity versus where they "
            "genuinely differ — irenic by default, honest about real divergence; never "
            "flatten one into the other.  No reasoning, no preamble, no code fences."
        )
    return (
        _base_system() +
        "Connect the idea across the student's courses when the context supports it. "
        "If the context only partially covers the question, answer what it supports "
        "and say plainly what's missing.\n\n"
        "Output ONLY a JSON object with key \"answer\" (string).  No reasoning, no "
        "preamble, no code fences."
    )


def _messages(state: CoachState, extra: str = "") -> list[dict]:
    structured = bool(state.get("traditions")) and bool(state.get("corpus_context"))
    ask = ('Respond with ONLY: {"sections":[{"tradition":"...","body":"..."}],"synthesis":"..."}'
           if structured else 'Respond with ONLY a JSON object: {"answer": "..."}')
    payload = (f"Retrieved context:\n---\n{state['context_blocks']}\n---\n"
               f"{state.get('agency') or ''}"
               f"{state.get('performance') or ''}\n"
               f"Student question: {state['question']}\n{extra}\n{ask}")
    msgs = [{"role": "system", "content": _system_prompt(state)}]
    for h in (state.get("history") or [])[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            msgs.append({"role": h["role"], "content": h["content"]})
    msgs.append({"role": "user", "content": payload})
    return msgs


def _parse_sections(bundle: Any, traditions: list[dict]) -> tuple[list[dict], str]:
    """Validate the model's structured output → ([{tradition,label,body}], synthesis).
    Keeps only sections whose tradition is actually active; drops empties."""
    if not isinstance(bundle, dict):
        return [], ""
    label_by_id = {t["id"]: t["label"] for t in traditions}
    active_ids = list(label_by_id)
    out: list[dict] = []
    for sec in (bundle.get("sections") or []):
        if not isinstance(sec, dict):
            continue
        tid = str(sec.get("tradition") or "").strip()
        body = str(sec.get("body") or "").strip()
        if tid in label_by_id and body:
            out.append({"tradition": tid, "label": label_by_id[tid], "body": body})
    # preserve the intended tradition order
    out.sort(key=lambda s: active_ids.index(s["tradition"]))
    synthesis = str(bundle.get("synthesis") or "").strip()
    return out, synthesis


def _flatten(sections: list[dict], synthesis: str) -> str:
    parts = [f"[{s['label']}]\n{s['body']}" for s in sections]
    if synthesis:
        parts.append(f"[Synthesis]\n{synthesis}")
    return "\n\n".join(parts)


async def generate(state: CoachState) -> dict:
    structured = bool(state.get("traditions")) and bool(state.get("corpus_context"))
    try:
        bundle = await qwen_chat_json(
            _messages(state, state.get("retry_extra", "")),
            max_tokens=2000 if structured else 900, temperature=0.3)
    except QwenError as e:
        return {"answer": "", "sections": [], "synthesis": "",
                "verdict": {"verdict": "unverified", "unsupported": [],
                            "reason": f"qwen unavailable: {e}"}}

    if structured:
        sections, synthesis = _parse_sections(bundle, state.get("traditions", []))
        if sections:
            return {"sections": sections, "synthesis": synthesis,
                    "answer": _flatten(sections, synthesis)}
        # fell back to unstructured — salvage any plain answer string
    answer = ((bundle.get("answer") if isinstance(bundle, dict) else "") or "").strip()
    return {"answer": answer, "sections": [], "synthesis": ""}


async def judge(state: CoachState) -> dict:
    """HHEM-first triage (110M, CPU, ~1-2s) so the expensive LLM judge (a
    full second generation) only runs when entailment is genuinely in doubt:
      hhem ≥ fast_accept → faithful, LLM judge SKIPPED
      hhem <  threshold  → unfaithful, LLM judge SKIPPED (→ retry/downgrade)
      in between / None  → the LLM judge decides (original semantics)
    The gate can still only get stricter for LLM-passed answers."""
    from app.grounding.faithfulness_hhem import score_faithfulness
    hhem = await score_faithfulness(state["context_blocks"], state.get("answer", ""))
    if hhem is not None and hhem >= settings.hhem_fast_accept:
        return {"verdict": {"verdict": "faithful", "unsupported": [],
                            "hhem": round(hhem, 4), "judge": "hhem-fast"}}
    if hhem is not None and hhem < settings.hhem_threshold:
        logger.info("[coach] HHEM gate: consistency %.3f < %.2f — unfaithful",
                    hhem, settings.hhem_threshold)
        return {"verdict": {"verdict": "unfaithful", "hhem": round(hhem, 4),
                            "unsupported": [f"low context-consistency ({hhem:.2f})"]}}
    verdict = await judge_faithfulness(state.get("answer", ""), state["context_blocks"] + "\n" + (state.get("performance") or ""))
    if hhem is not None:
        verdict = {**verdict, "hhem": round(hhem, 4)}
    return {"verdict": verdict}


def route_after_judge(state: CoachState) -> str:
    verdict = state.get("verdict", {})
    if verdict.get("verdict") != "unfaithful":
        return "finalize"                       # faithful or unverified → keep answer
    return "prep_retry" if not state.get("retried") else "downgrade"


def prep_retry(state: CoachState) -> dict:
    drop = "; ".join(state.get("verdict", {}).get("unsupported") or []) \
        or "any claim not supported by the context"
    return {"retried": True, "retry_extra": (
        f"\nYour previous draft asserted unsupported claims ({drop}). Rewrite "
        f"grounding EVERY claim strictly in the context; drop anything you cannot "
        f"support, and keep every quotation verbatim from the passages.")}


def _build_references(citations: list[dict], traditions: list[dict]) -> list[dict]:
    """Turabian references grouped by tradition (deduped), in tradition order then
    the student's own materials last — so each claim's source is interrogable."""
    order = [t["id"] for t in traditions]
    groups: dict[str, dict] = {}
    for c in citations:
        tid = c.get("tradition")   # None → coursework
        g = groups.setdefault(tid, {
            "tradition": tid,
            "label": c.get("tradition_label") or tradition_label(tid),
            "entries": [], "_seen": set(),
        })
        entry = _turabian(c)
        key = entry.lower()
        if entry and key not in g["_seen"]:
            g["_seen"].add(key)
            g["entries"].append({"entry": entry, "preview": c.get("preview") or "",
                                 "source": c.get("source_key")})

    def rank(tid):
        if tid is None:
            return (2, 0)               # coursework last
        return (1, order.index(tid)) if tid in order else (1, 99)

    out = []
    for tid in sorted(groups, key=rank):
        g = groups[tid]
        out.append({"tradition": g["tradition"], "label": g["label"], "entries": g["entries"]})
    return out


def finalize(state: CoachState) -> dict:
    return {"result": {
        "ok": True,
        "answer": state.get("answer", ""),
        "sections": state.get("sections", []),
        "synthesis": state.get("synthesis", ""),
        "traditions": state.get("traditions", []),
        "citations": state.get("citations", []),
        "references": _build_references(state.get("citations", []), state.get("traditions", [])),
        "grounded": True, "abstained": False,
        "intent": state.get("intent", "content"),
        "sources_used": [s["key"] for s in state.get("sources", [])],
        # Label what ACTUALLY contributed. This was hardcoded to
        # "coursework+corpus" on any student_context, so an answer grounded
        # purely in the student's own readings still displayed a reference
        # corpus in the trust chip. In this fork no corpus is registered at all,
        # so it claimed a source that does not exist.
        "grounding": ("assignment-record" if state.get("intent") == "planning"
                      else "coursework+corpus" if state.get("student_context")
                      and state.get("corpus_context")
                      else "coursework" if state.get("student_context")
                      else "corpus-only"),
        "faithfulness": {"verdict": state["verdict"]["verdict"],
                         "unsupported": state["verdict"].get("unsupported", []),
                         "hhem": state["verdict"].get("hhem"),
                         "judge": state["verdict"].get("judge", "llm")},
    }}


def downgrade(state: CoachState) -> dict:
    """Downgrade-never-commit: hand back the sources honestly, not unsupported prose."""
    return {"result": {
        "ok": True,
        "answer": ("I couldn't ground a full answer to that without overstating what "
                   "your enabled sources actually say. See the cited sources below — "
                   "tell me which part to dig into and I'll stay closer to the text."),
        "sections": [], "synthesis": "",
        "traditions": state.get("traditions", []),
        "citations": state.get("citations", []),
        "references": _build_references(state.get("citations", []), state.get("traditions", [])),
        "grounded": True, "abstained": False,
        "sources_used": [s["key"] for s in state.get("sources", [])],
        "intent": state.get("intent", "content"),
        "grounding": "downgraded",
        "faithfulness": {"verdict": state.get("verdict", {}).get("verdict", "unverified"),
                         "unsupported": state.get("verdict", {}).get("unsupported", [])},
    }}


# ── graph ─────────────────────────────────────────────────────────────────────

_APP = None


def build_graph():
    g = StateGraph(CoachState)
    g.add_node("resolve_sources", resolve_sources)
    g.add_node("classify_intent", classify_intent)
    g.add_node("load_plan_facts", load_plan_facts)
    g.add_node("retrieve", retrieve)
    g.add_node("assemble", assemble)
    g.add_node("abstain", abstain)
    g.add_node("generate", generate)
    g.add_node("judge", judge)
    g.add_node("prep_retry", prep_retry)
    g.add_node("finalize", finalize)
    g.add_node("downgrade", downgrade)

    g.set_entry_point("resolve_sources")
    g.add_edge("resolve_sources", "classify_intent")
    g.add_conditional_edges("classify_intent", route_after_classify,
                            {"load_plan_facts": "load_plan_facts",
                             "retrieve": "retrieve"})
    g.add_edge("load_plan_facts", "assemble")
    g.add_edge("retrieve", "assemble")
    g.add_conditional_edges("assemble", route_after_assemble,
                            {"generate": "generate", "abstain": "abstain"})
    g.add_edge("abstain", END)
    g.add_edge("generate", "judge")
    g.add_conditional_edges("judge", route_after_judge,
                            {"finalize": "finalize", "prep_retry": "prep_retry",
                             "downgrade": "downgrade"})
    g.add_edge("prep_retry", "generate")
    g.add_edge("finalize", END)
    g.add_edge("downgrade", END)
    return g.compile()


def _graph():
    global _APP
    if _APP is None:
        _APP = build_graph()
    return _APP


def _is_faithful_grounded(p: dict) -> bool:
    return bool(p.get("grounded")) and not p.get("abstained") \
        and (p.get("faithfulness") or {}).get("verdict") == "faithful"


async def run_coach(email: str, question: str,
                    history: list[dict] | None = None, top_k: int = 8) -> dict:
    """Entry point for the /coach/chat endpoint. Returns the response dict.

    Cheap path first: for a standalone question (no history) we resolve the active
    sources, hash (email|sources|question), and return a stored faithful answer if
    one exists (and wasn't thumbs-downed) — skipping retrieval + the 2 LLM calls.
    Otherwise we run the graph and cache a faithful result. The response carries
    ``qa_id`` (for 👍/👎) and ``cached``.
    """
    from app.grounding import coach_cache
    history = history or []
    q = (question or "").strip()

    sources, traditions = await _resolve_active(email)
    source_keys = [s["key"] for s in sources]

    use_cache = bool(q) and not history
    key = coach_cache.make_key(email, source_keys, q) if use_cache else None

    if key:
        hit = await coach_cache.get(key)
        if hit and hit.get("rating") != "down":
            payload = hit.get("payload") or {}
            if _is_faithful_grounded(payload):
                await coach_cache.bump_hit(key)
                return {**payload, "qa_id": key, "cached": True}

    state = await _graph().ainvoke({
        "email": email, "question": question,
        "history": history, "top_k": top_k,
        "retried": False, "retry_extra": "",
        "sources": sources, "traditions": traditions,
    })
    result = state.get("result") or {
        "ok": True, "answer": "", "citations": [], "references": [], "sections": [],
        "synthesis": "", "grounded": False, "abstained": True,
        "faithfulness": {"verdict": "unverified", "unsupported": []},
    }

    # Planning answers are date-relative ("what's next" changes as time
    # passes even when the index doesn't) — never cache them. The cache-key
    # namespace bump in coach_cache.make_key already invalidated any
    # pre-routing entries for planning-shaped questions.
    if key and result.get("intent") != "planning" and _is_faithful_grounded(result):
        await coach_cache.put(key, email, q, source_keys, result)

    return {**result, "qa_id": key, "cached": False}
