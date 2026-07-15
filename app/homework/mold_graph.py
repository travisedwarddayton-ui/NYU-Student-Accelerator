"""Paper-molding LangGraph — turn an assignment's requirements into a
framework the student executes with dio.

This runs BEFORE any writing.  When a student opens an assignment the
first thing they see is not a blank page but a *mold*: a structured plan
derived from the assignment's actual requirements.

    load_requirements ──▶ analyze ──needs_grounding?──▶ retrieve ──▶ mold ──▶ render
                                       │                              ▲
                                       └──────────(no material)───────┘

  • load_requirements (no LLM) — assemble every requirement signal we
                                 have: the assignment prompt + points +
                                 due + objectives, the attached/sibling
                                 reference materials, and the course's
                                 concept inventory (often the richest
                                 signal when the prompt itself is bare).
  • analyze   (Qwen)  — classify the deliverable and derive concrete
                        acceptance criteria from the requirements.
  • retrieve  (no LLM) — pull grounding excerpts when course material
                        exists (skipped when there is none).
  • mold      (Qwen)  — derive the framework: objective, sections (each
                        with purpose / must-include / grounding /
                        acceptance / target length), a step-by-step
                        process, and the open decisions only the student
                        can make.  Also writes dio's opening message.
  • render    (no LLM) — project the framework's sections into the
                        document's initial heading skeleton.

Everything a student reads is Qwen-synthesised — the framework fields
ARE the model's output; render only arranges them.  When requirements
are thin the mold says so, surfacing the gaps as open questions and
process steps instead of inventing a prompt.
"""

from __future__ import annotations

import logging
import uuid
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.api.lms import _build_top_references, _join_chunks_dedupe_overlap
from app.falkordb_helpers import first_dict, rows_to_dicts
from app.homework.retrieval import ground
from app.neo4j_driver import get_student_graph
from app.qwen import QwenError, chat_json

logger = logging.getLogger(__name__)


class MoldState(TypedDict, total=False):
    # ── inputs ────────────────────────────────────────────────────────
    email: str
    assignment_lms_id: str
    course_lms_id: Optional[str]
    # ── loaded ────────────────────────────────────────────────────────
    requirements: dict
    req_text: str
    references: list[dict]
    concepts: list[dict]
    course_title: str
    has_material: bool
    # ── analyze ───────────────────────────────────────────────────────
    deliverable: dict
    criteria: list[str]
    # ── retrieve ──────────────────────────────────────────────────────
    grounding: str
    # ── mold ──────────────────────────────────────────────────────────
    framework: dict
    opening_message: str
    # ── render ────────────────────────────────────────────────────────
    skeleton_blocks: list[dict]
    trace: list[str]


# ─────────────────────────────────────────────────────────────────────────
# load_requirements
# ─────────────────────────────────────────────────────────────────────────

async def load_requirements_node(state: MoldState) -> dict:
    email = state["email"]
    lms_id = state["assignment_lms_id"]
    graph = get_student_graph(email)

    asg = first_dict(graph.query(
        """
        MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})
        RETURN a.title AS title,
               coalesce(a.description_clean, a.description) AS description,
               a.body_plain AS body_plain, a.summary AS summary,
               a.points AS points, a.due_date AS due_date,
               a.material_kind AS kind, a.html_url AS url,
               a.course_lms_id AS course_lms_id,
               a.learning_objectives AS objectives,
               a.prerequisites AS prerequisites,
               a.synthesized AS synthesized
        """,
        {"e": email, "lid": lms_id},
    )) or {}
    course_lms_id = asg.get("course_lms_id") or state.get("course_lms_id")
    if not course_lms_id:
        # Assignment carries no course_lms_id property — derive from the edge.
        crow = first_dict(graph.query(
            "MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id:$lid}) "
            "RETURN c.lms_id AS cid LIMIT 1", {"lid": lms_id}))
        course_lms_id = (crow or {}).get("cid")

    # The assignment's own ingested text (the actual prompt, if any).
    own_chunks = rows_to_dicts(graph.query(
        """
        MATCH (a:LMSAssignment {student_email: $e, lms_id: $lid})-[:HAS_CHUNK]->(c:LMSChunk)
        RETURN c.text AS text ORDER BY c.position
        """,
        {"e": email, "lid": lms_id},
    ))
    prompt_text = _join_chunks_dedupe_overlap([c["text"] for c in own_chunks])

    references = _build_top_references(email, lms_id)

    course_title = ""
    concepts: list[dict] = []
    if course_lms_id:
        # Match the course by lms_id only — course nodes don't reliably carry
        # student_email, and the per-student graph already isolates.
        crow = first_dict(graph.query(
            "MATCH (c:LMSCourse {lms_id: $cid}) RETURN c.title AS title",
            {"cid": course_lms_id}))
        course_title = (crow or {}).get("title") or ""
        concepts = rows_to_dicts(graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $cid})-[:COVERS]->(k:LMSConcept)
            RETURN k.name AS name, k.description AS description
            ORDER BY coalesce(k.mention_count, 0) DESC, k.name LIMIT 24
            """,
            {"cid": course_lms_id}))

    requirements = {
        "title": asg.get("title") or "",
        "points": asg.get("points"),
        "due_date": asg.get("due_date"),
        "kind": asg.get("kind"),
        "url": asg.get("url"),
        "objectives": asg.get("objectives") or [],
        "prerequisites": asg.get("prerequisites") or [],
        "course_title": course_title,
        "prompt_text": prompt_text,
        "description": (asg.get("description") or asg.get("body_plain")
                        or asg.get("summary") or ""),
    }

    # One readable requirement blob for the prompts downstream.
    parts = [f"Assignment title: {requirements['title']}"]
    if course_title:
        parts.append(f"Course: {course_title}")
    if requirements["points"] not in (None, ""):
        parts.append(f"Points: {requirements['points']}")
    if requirements["due_date"]:
        parts.append(f"Due: {requirements['due_date']}")
    # The crawled assignments-index text is the MASTER RECORD of the
    # requirements (Travis, 2026-07-11); ingested attachment chunks are
    # supplementary and can even belong to a different topic.
    desc = (requirements["description"] or "").strip()
    body = desc or (prompt_text or "").strip()
    parts.append("Assignment prompt / description:\n"
                 + (body if body else "(the LMS provided no written prompt for this assignment)"))
    if desc and (prompt_text or "").strip() and prompt_text.strip() != desc:
        parts.append("Attached assignment material (supplementary):\n"
                     + prompt_text.strip()[:4000])
    if requirements["objectives"]:
        parts.append("Stated learning objectives:\n"
                     + "\n".join(f"- {o}" for o in requirements["objectives"][:6]))
    if concepts:
        parts.append("Course concept inventory (what this course teaches):\n"
                     + "\n".join(f"- {c['name']}: {(c.get('description') or '')[:110]}"
                                 for c in concepts[:18]))
    if references:
        parts.append("Available source materials to draw from:\n"
                     + "\n".join(f"- {r['title']} ({r.get('reason') or 'related'})"
                                 for r in references[:8]))
    req_text = "\n\n".join(parts)

    has_material = bool(prompt_text or references)
    trace = list(state.get("trace") or [])
    trace.append(f"load: prompt={len(prompt_text)}c refs={len(references)} "
                 f"concepts={len(concepts)}")
    return {
        "requirements": requirements, "req_text": req_text,
        "references": references, "concepts": concepts,
        "course_title": course_title, "course_lms_id": course_lms_id,
        "has_material": has_material, "trace": trace,
    }


# ─────────────────────────────────────────────────────────────────────────
# analyze
# ─────────────────────────────────────────────────────────────────────────

async def analyze_node(state: MoldState) -> dict:
    system = (
        "/no_think\n"
        "You are an academic requirements analyst. Read an assignment's "
        "requirements and output ONLY a JSON object describing the "
        "deliverable and the criteria it will be judged on. Keys:\n"
        '  deliverable_type: short label (e.g. "analytical essay", '
        '"response paper", "reflection", "annotated bibliography", '
        '"lab report", "research proposal").\n'
        "  format: any explicit format/length/citation constraints stated, "
        "else your best inference as a short phrase.\n"
        "  criteria: array of 3-6 concrete, checkable acceptance criteria "
        "this work must satisfy to earn full marks — derive them from the "
        "prompt, the points, and the stated objectives. Each is one "
        "imperative sentence.\n"
        "  missing: array of requirement gaps a student would need to "
        "confirm (empty if the prompt is fully specified).\n"
        "No prose, no code fences — just the JSON object."
    )
    user = state.get("req_text", "") + "\n\nReturn ONLY the JSON object."
    deliverable = {"deliverable_type": "academic paper", "format": "", "missing": []}
    criteria: list[str] = []
    try:
        bundle = await chat_json(
            [{"role": "system", "content": system},
             {"role": "user", "content": user}],
            max_tokens=900, temperature=0.2)
        if isinstance(bundle, dict):
            deliverable = {
                "deliverable_type": str(bundle.get("deliverable_type") or "academic paper").strip(),
                "format": str(bundle.get("format") or "").strip(),
                "missing": [str(m).strip() for m in (bundle.get("missing") or []) if str(m).strip()],
            }
            criteria = [str(c).strip() for c in (bundle.get("criteria") or []) if str(c).strip()][:6]
    except QwenError as e:
        logger.warning("mold analyze failed: %s", e)

    trace = list(state.get("trace") or [])
    trace.append(f"analyze: {deliverable['deliverable_type']} / {len(criteria)} criteria")
    return {"deliverable": deliverable, "criteria": criteria, "trace": trace}


# ─────────────────────────────────────────────────────────────────────────
# retrieve (conditional)
# ─────────────────────────────────────────────────────────────────────────

async def retrieve_node(state: MoldState) -> dict:
    req = state.get("requirements") or {}
    parts = [req.get("title"), req.get("course_title")]
    # When the assignment prompt is thin, the title alone ("Midterm") is a weak
    # query — anchor retrieval on the course's own concepts so we pull real
    # subject material instead of nothing/off-topic.
    if not state.get("has_material"):
        parts += [c.get("name") for c in (state.get("concepts") or [])[:6]]
    query = " ".join(filter(None, parts)).strip()
    context_block, _cites = await ground(
        email=state["email"],
        query=query or "assignment",
        assignment_lms_id=state.get("assignment_lms_id"),
        course_lms_id=state.get("course_lms_id"),
        top_k=6,
    )
    trace = list(state.get("trace") or [])
    trace.append(f"retrieve: {len(context_block)}c grounding")
    return {"grounding": context_block, "trace": trace}


# ─────────────────────────────────────────────────────────────────────────
# mold
# ─────────────────────────────────────────────────────────────────────────

def _normalise_framework(raw: dict, *, deliverable: dict, criteria: list[str]) -> dict:
    sections_in = raw.get("sections") if isinstance(raw, dict) else None
    sections: list[dict] = []
    for s in (sections_in or []):
        if not isinstance(s, dict):
            continue
        title = str(s.get("title") or "").strip()
        if not title:
            continue
        def _strlist(v, cap):
            return [str(x).strip() for x in (v or []) if str(x).strip()][:cap]
        try:
            tw = int(s.get("target_words") or 0)
        except (TypeError, ValueError):
            tw = 0
        sections.append({
            "id": f"sec-{uuid.uuid4().hex[:8]}",
            "title": title,
            "purpose": str(s.get("purpose") or "").strip(),
            "must_include": _strlist(s.get("must_include"), 5),
            "grounding": _strlist(s.get("grounding"), 5),
            "questions": _strlist(s.get("questions"), 4),
            "acceptance": _strlist(s.get("acceptance"), 4),
            "target_words": tw,
        })
    process = []
    for p in (raw.get("process") or []):
        if isinstance(p, dict) and (p.get("step") or p.get("detail")):
            process.append({"step": str(p.get("step") or "").strip(),
                            "detail": str(p.get("detail") or "").strip()})
        elif isinstance(p, str) and p.strip():
            process.append({"step": p.strip(), "detail": ""})
    open_questions = [str(q).strip() for q in (raw.get("open_questions") or []) if str(q).strip()][:6]
    return {
        "deliverable": deliverable,
        "criteria": criteria,
        "objective": str(raw.get("objective") or "").strip(),
        "sections": sections,
        "process": process[:8],
        "open_questions": open_questions,
    }


async def mold_node(state: MoldState) -> dict:
    deliverable = state.get("deliverable") or {}
    criteria = state.get("criteria") or []
    grounding = (state.get("grounding") or "").strip()
    concept_names = ", ".join(c["name"] for c in (state.get("concepts") or [])[:18]) or "(none recorded)"
    ref_titles = "; ".join(r["title"] for r in (state.get("references") or [])[:8]) or "(none)"

    system = (
        "/no_think\n"
        "You are a Socratic writing tutor who molds a student's assignment "
        "into a framework the STUDENT will write themselves — you never draft "
        "prose for them. Produce a plan that is "
        "specific to THIS assignment and grounded in the course's own "
        "material — never generic boilerplate like 'Introduction: introduce "
        "the topic'. Every section must say what it must accomplish, pose the "
        "questions whose answers ARE that section, and say how "
        "we will know it is done.\n\n"
        "If the assignment prompt is thin, do not invent specifics — instead "
        "build the most likely structure for the deliverable type and put the "
        "unknowns into open_questions so the student can confirm them.\n\n"
        "Output ONLY a JSON object with keys:\n"
        "  objective: one sentence stating what the finished paper must "
        "achieve (its thesis-level goal).\n"
        "  sections: ordered array of {title, purpose, must_include[], "
        "grounding[], questions[], acceptance[], target_words}. purpose = what this "
        "section does for the argument; must_include = concrete content "
        "points; grounding = which course concepts/materials it should draw "
        "on (use the names provided); questions = 2-3 stimulating, specific "
        "questions drawn from the course material itself (name the concept or "
        "source in the question) — answering them in the student's own words "
        "IS writing the section; acceptance = how we will know it's "
        "good; target_words = rough integer.\n"
        "  process: ordered array of {step, detail} — the Socratic moves: the "
        "student answers each section's questions in their own words, accelerator "
        "questions, sharpens, and helps cite — accelerator never writes the prose.\n"
        "  open_questions: array of decisions only the student can make (the "
        "angle, the stance, which examples) plus any requirement gaps to "
        "confirm.\n"
        "  opening_message: a warm, concrete first message FROM accelerator TO the "
        "student (first person) that says plainly the words will be theirs — "
        "your job is to ask the right questions and sharpen their answers — "
        "and then asks the single most stimulating question from the framework. "
        "2-4 sentences.\n"
        "No reasoning, no code fences — just the JSON object."
    )
    user = (
        f"Deliverable type: {deliverable.get('deliverable_type')}\n"
        f"Format/constraints: {deliverable.get('format') or '(infer)'}\n"
        f"Acceptance criteria derived from the requirements:\n"
        + ("\n".join(f"- {c}" for c in criteria) or "- (none derived)") + "\n\n"
        f"Requirements:\n{state.get('req_text', '')}\n\n"
        f"Course concepts available to ground sections: {concept_names}\n"
        f"Source materials available: {ref_titles}\n"
        + (f"\nGrounding excerpts from course material:\n---\n{grounding}\n---\n" if grounding else "")
        + ("\nTHE ASSIGNMENT PROMPT IS THIN (no written prompt was provided). "
           "Do NOT fall back to a generic essay skeleton (e.g. 'Conceptual "
           "Foundation / Analysis / Synthesis / Conclusion' or 'Introduction / "
           "Body / Conclusion'). Anchor this paper in THIS COURSE'S actual "
           "subject and the specific concepts listed above: make the objective "
           "about the course's real subject matter, and build each section "
           "around those concrete course topics, naming the concepts it draws "
           "on in its grounding.\n" if not state.get("has_material") else "")
        + "\nMold this assignment into the framework JSON object now."
    )

    framework = _normalise_framework({}, deliverable=deliverable, criteria=criteria)
    opening = ""
    try:
        bundle = await chat_json(
            [{"role": "system", "content": system},
             {"role": "user", "content": user}],
            max_tokens=3200, temperature=0.35)
        if isinstance(bundle, dict):
            framework = _normalise_framework(bundle, deliverable=deliverable, criteria=criteria)
            opening = str(bundle.get("opening_message") or "").strip()
    except QwenError as e:
        logger.warning("mold synthesis failed: %s", e)

    # Defensive: never hand back an empty framework — fall back to a single
    # "confirm the prompt" section so the UI still renders something useful.
    if not framework.get("sections"):
        framework["sections"] = [{
            "id": f"sec-{uuid.uuid4().hex[:8]}",
            "title": (state.get("requirements") or {}).get("title") or "Draft",
            "purpose": "Capture the assignment's core response.",
            "must_include": [], "grounding": [],
            "acceptance": criteria[:3], "target_words": 0,
        }]
    if not opening:
        opening = ("I've sketched a framework for this assignment on the right — each "
                   "section comes with questions drawn from your course material. The words "
                   "will be yours; my job is to ask, push, and help you cite. "
                   "Which section's questions do you want to wrestle with first?")

    trace = list(state.get("trace") or [])
    trace.append(f"mold: {len(framework['sections'])} sections")
    return {"framework": framework, "opening_message": opening, "trace": trace}


# ─────────────────────────────────────────────────────────────────────────
# render
# ─────────────────────────────────────────────────────────────────────────

async def render_node(state: MoldState) -> dict:
    fw = state.get("framework") or {}
    blocks = [{"id": f"b-{uuid.uuid4().hex[:8]}", "type": "heading",
               "level": 2, "text": s["title"]}
              for s in fw.get("sections", [])]
    trace = list(state.get("trace") or [])
    trace.append(f"render: {len(blocks)} skeleton headings")
    return {"skeleton_blocks": blocks, "trace": trace}


# ─────────────────────────────────────────────────────────────────────────
# Graph wiring (compiled once)
# ─────────────────────────────────────────────────────────────────────────

def _route_after_analyze(state: MoldState) -> str:
    return "retrieve" if state.get("has_material") else "mold"


def _build_graph():
    g = StateGraph(MoldState)
    g.add_node("load_requirements", load_requirements_node)
    g.add_node("analyze", analyze_node)
    g.add_node("retrieve", retrieve_node)
    g.add_node("mold", mold_node)
    g.add_node("render", render_node)
    g.add_edge(START, "load_requirements")
    g.add_edge("load_requirements", "analyze")
    g.add_conditional_edges("analyze", _route_after_analyze,
                            {"retrieve": "retrieve", "mold": "mold"})
    g.add_edge("retrieve", "mold")
    g.add_edge("mold", "render")
    g.add_edge("render", END)
    return g.compile()


_GRAPH = _build_graph()


async def run_mold(*, email: str, assignment_lms_id: str,
                   course_lms_id: str | None = None) -> dict:
    """Mold an assignment into a framework.  Returns
    {framework, opening_message, skeleton_blocks, trace}."""
    final: MoldState = await _GRAPH.ainvoke({
        "email": email,
        "assignment_lms_id": assignment_lms_id,
        "course_lms_id": course_lms_id,
        "trace": [],
    })
    return {
        "framework": final.get("framework") or {},
        "opening_message": final.get("opening_message") or "",
        "skeleton_blocks": final.get("skeleton_blocks") or [],
        "trace": final.get("trace") or [],
    }
