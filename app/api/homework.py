"""Homework — agentic Word-document co-creation.

Endpoints (all under /api):
  GET  /homework/tiles                 → assignment tiles + course picker
  POST /homework/doc                   → create or open a document
  GET  /homework/doc/{doc_id}          → load a document
  PUT  /homework/doc/{doc_id}          → save student edits (title + blocks)
  POST /homework/doc/{doc_id}/chat     → one co-creation turn (runs the graph)
  POST /homework/doc/{doc_id}/style    → switch citation style (auto-reflows)
  POST /homework/doc/{doc_id}/sources  → add/update a citation source
  DELETE /homework/doc/{doc_id}/source/{sid} → remove a source
  GET  /homework/doc/{doc_id}/export.docx → download a real .docx

A document is a :HomeworkDoc node owned by the student and optionally
tied to a :LMSAssignment.  Its content is a structured block list; the
editor, the live preview, and the .docx export all render from it.
Citations live as inline [[cite:ID]] tokens + a sources list; the
bibliography is generated for the chosen style.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from app.api.threads import _current_term_prefixes, _parse_code
from app.auth_utils import get_session_email
from app.falkordb_helpers import first_dict, rows_to_dicts
from app.homework.citation_engine import (
    STYLES, build_payload, cited_ids, normalize_source,
)
from app.homework.scholarly_graph import run_scholarly_turn
from app.homework.deliverable_spec import coaching_spec_for
from app.homework.docx_export import build_docx
from app.homework.mold_graph import run_mold
from app.homework.writing_graph import run_draft
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)
router = APIRouter()


def _student_email(request: Request) -> str:
    email = get_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


MSG_SOCRATIC = (
    "Accelerator is a Socratic writing tutor: it builds the framework, asks the "
    "questions, and sharpens your answers — it never writes the paper's prose. "
    "The words are yours.")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _course_title(email: str, assignment_lms_id: str | None,
                  course_lms_id: str | None) -> str:
    """Title/code of the course a doc belongs to — used to route a deliverable
    to its coaching spec."""
    # The graph is per-student, so match by lms_id only (course nodes don't
    # reliably carry student_email).
    g = get_student_graph(email)
    if assignment_lms_id:
        row = first_dict(g.query(
            "MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id:$a}) "
            "RETURN c.title AS t, c.code AS code LIMIT 1",
            {"a": assignment_lms_id}))
        if row and (row.get("t") or row.get("code")):
            return row.get("t") or row.get("code") or ""
    if course_lms_id:
        row = first_dict(g.query(
            "MATCH (c:LMSCourse {lms_id:$cid}) RETURN c.title AS t, c.code AS code",
            {"cid": course_lms_id}))
        if row:
            return row.get("t") or row.get("code") or ""
    return ""


def _src_key(s: dict) -> tuple:
    s = normalize_source(s)
    fam = s["authors"][0]["family"].lower() if s.get("authors") else ""
    return (fam, (s.get("title") or "").strip().lower())


def _rewrite_cite_refs(blocks: list[dict], ref_to_id: dict) -> list[dict]:
    """Rewrite [[cite:ref]] / [[cite:ref|loc]] tokens to stable source ids."""
    if not ref_to_id:
        return blocks
    out = []
    for b in blocks or []:
        b = dict(b)
        text = b.get("text") or ""
        for ref, sid in ref_to_id.items():
            if ref == sid:
                continue
            text = re.sub(r"\[\[cite:" + re.escape(ref) + r"(\|[^\]]*)?\]\]",
                          lambda m: f"[[cite:{sid}{m.group(1) or ''}]]", text)
        b["text"] = text
        out.append(b)
    return out


def _merge_new_sources(existing: list[dict], new_sources: list[dict]) -> tuple[list[dict], dict]:
    """Merge model-introduced sources into the doc's source list, deduping
    by (author, title).  Returns (merged_sources, ref_to_id) where ref_to_id
    maps each new source's `ref` (or id) to the stable id to use in tokens.
    Sources that already carry an id keep it (so staged tokens resolve)."""
    merged = [normalize_source(s) for s in (existing or []) if s.get("id")]
    index = {_src_key(s): s["id"] for s in merged}
    ref_to_id: dict = {}
    for raw in (new_sources or []):
        if not isinstance(raw, dict):
            continue
        ref = str(raw.get("ref") or raw.get("id") or "").strip()
        norm = normalize_source(raw)
        if not (norm.get("title") or norm.get("authors")):
            continue
        key = _src_key(norm)
        if key in index:
            sid = index[key]
        else:
            sid = str(raw.get("id") or "").strip() or f"src-{uuid.uuid4().hex[:8]}"
            norm["id"] = sid
            merged.append(norm)
            index[key] = sid
        if ref:
            ref_to_id[ref] = sid
    return merged, ref_to_id


def _clean_cw_source(cw: dict) -> dict:
    """Strip the working `excerpt` field off a coursework source so only
    bibliographic data is persisted."""
    src = normalize_source({k: v for k, v in cw.items() if k != "excerpt"})
    src["id"] = cw.get("id") or src.get("id")
    return src


def _section_span(blocks: list[dict], title: str) -> tuple[int, int] | None:
    """Index range [heading_i, next_heading_or_end) for a section by title."""
    t = (title or "").strip().lower()
    start = None
    for i, b in enumerate(blocks):
        if b.get("type") == "heading" and (b.get("text") or "").strip().lower() == t:
            start = i
            break
    if start is None:
        return None
    j = start + 1
    while j < len(blocks) and blocks[j].get("type") != "heading":
        j += 1
    return (start, j)


def _apply_ops(blocks: list[dict], ops: list[dict], title: str,
               style: str) -> tuple[list[dict], str, str]:
    """Apply structural / metadata operations.  Returns (blocks, title, style)."""
    blocks = [dict(b) for b in (blocks or [])]
    for op in (ops or []):
        t = op.get("type")
        if t == "set_title":
            title = (op.get("title") or "").strip() or title
        elif t == "set_style":
            s = (op.get("style") or "").lower()
            if s in STYLES:
                style = s
        elif t == "rename_section":
            span = _section_span(blocks, op.get("from", ""))
            if span:
                blocks[span[0]]["text"] = (op.get("to") or "").strip() or blocks[span[0]]["text"]
        elif t == "remove_section":
            span = _section_span(blocks, op.get("title", ""))
            if span:
                blocks = blocks[:span[0]] + blocks[span[1]:]
        elif t == "add_section":
            heading = {"id": f"b-{uuid.uuid4().hex[:8]}", "type": "heading",
                       "level": 2, "text": (op.get("title") or "").strip()}
            if not heading["text"]:
                continue
            after = (op.get("after") or "").strip()
            span = _section_span(blocks, after) if after else None
            if span:
                blocks = blocks[:span[1]] + [heading] + blocks[span[1]:]
            else:
                blocks = blocks + [heading]
        elif t == "reorder":
            order = [str(x).strip().lower() for x in (op.get("order") or [])]
            groups: list[tuple[str, list[dict]]] = []
            i = 0
            preamble = []
            # leading non-heading blocks stay on top
            while i < len(blocks) and blocks[i].get("type") != "heading":
                preamble.append(blocks[i]); i += 1
            while i < len(blocks):
                start = i
                i += 1
                while i < len(blocks) and blocks[i].get("type") != "heading":
                    i += 1
                key = (blocks[start].get("text") or "").strip().lower()
                groups.append((key, blocks[start:i]))
            ranked = sorted(
                groups,
                key=lambda g: order.index(g[0]) if g[0] in order else len(order))
            blocks = preamble + [b for _, grp in ranked for b in grp]
    return blocks, title, style


def _apply_commit(blocks: list[dict], section_title: str,
                  content: list[dict]) -> list[dict]:
    """Place a commit's content into the document.

    With a section_title we REPLACE that section's body (the blocks between
    its heading and the next heading), keeping the heading — each commit is
    the section's current best version.  Unknown section → append heading +
    content.  No section_title → append content at the end."""
    blocks = list(blocks or [])
    content = list(content or [])
    title = (section_title or "").strip().lower()
    if not title:
        return blocks + content
    target = None
    for i, b in enumerate(blocks):
        if b.get("type") == "heading" and (b.get("text") or "").strip().lower() == title:
            target = i
            break
    if target is None:
        heading = {"id": f"b-{uuid.uuid4().hex[:8]}", "type": "heading",
                   "level": 2, "text": section_title.strip()}
        return blocks + [heading] + content
    j = target + 1
    while j < len(blocks) and blocks[j].get("type") != "heading":
        j += 1
    return blocks[:target + 1] + content + blocks[j:]


def _load_doc(email: str, doc_id: str) -> dict | None:
    graph = get_student_graph(email)
    row = first_dict(graph.query(
        """
        MATCH (s:Student {email: $e})-[:HAS_DOC]->(d:HomeworkDoc {doc_id: $id})
        OPTIONAL MATCH (d)-[:FOR_ASSIGNMENT]->(a:LMSAssignment)
        RETURN d.doc_id AS doc_id, d.title AS title,
               d.blocks_json AS blocks_json, d.chat_json AS chat_json,
               d.framework_json AS framework_json,
               d.sources_json AS sources_json,
               d.citation_style AS citation_style,
               d.commits_json AS commits_json,
               d.coach_json AS coach_json,
               d.assignment_lms_id AS assignment_lms_id,
               d.course_lms_id AS course_lms_id,
               d.created_at AS created_at, d.updated_at AS updated_at,
               a.title AS assignment_title
        """,
        {"e": email, "id": doc_id},
    ))
    if not row:
        return None
    framework = json.loads(row["framework_json"]) if row["framework_json"] else None
    sources = json.loads(row["sources_json"]) if row["sources_json"] else []
    style = (row["citation_style"] or "mla").lower()
    commits = json.loads(row["commits_json"]) if row["commits_json"] else []
    coach = json.loads(row["coach_json"]) if row["coach_json"] else None
    return {
        "doc_id": row["doc_id"],
        "title": row["title"] or "Untitled document",
        "blocks": json.loads(row["blocks_json"]) if row["blocks_json"] else [],
        "chat": json.loads(row["chat_json"]) if row["chat_json"] else [],
        "framework": framework,
        "molded": bool(framework),
        "sources": sources,
        "citation_style": style,
        "commits": commits,
        "coach": coach,
        "citations": build_payload(sources, style),
        "assignment_lms_id": row["assignment_lms_id"],
        "assignment_title": row["assignment_title"],
        "course_lms_id": row["course_lms_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


# ─────────────────────────────────────────────────────────────────────────
# Tiles — the homework landing screen.
# ─────────────────────────────────────────────────────────────────────────

@router.get("/homework/tiles")
async def homework_tiles(request: Request):
    """Assignment tiles for the homework landing screen.

    One tile per assignment in the student's active-term courses, each
    annotated with whether a document already exists (so the UI can show
    "continue" vs "start").  Also returns the active-term course list so
    the "+ new document" tile can offer a grounding scope.
    """
    email = _student_email(request)
    graph = get_student_graph(email)
    prefixes = _current_term_prefixes()

    rows = rows_to_dicts(graph.query(
        """
        MATCH (s:Student {email: $e})-[:ENROLLED_IN]->(c:LMSCourse)
              -[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (s)-[:HAS_DOC]->(d:HomeworkDoc)-[:FOR_ASSIGNMENT]->(a)
        RETURN a.lms_id AS lms_id, a.title AS title, a.due_date AS due_date,
               a.points AS points, a.material_kind AS kind,
               a.summary AS summary,
               c.lms_id AS course_lms_id, c.code AS course_code,
               c.title AS course_title,
               d.doc_id AS doc_id, d.updated_at AS doc_updated_at
        ORDER BY a.due_date
        """,
        {"e": email},
    ))

    def _active(code: str | None) -> bool:
        up = (code or "").upper()
        return any(up.startswith(p) for p in prefixes)

    active_rows = [r for r in rows if _active(r["course_code"])]
    chosen = active_rows or rows  # fall back to all if nothing in active term

    tiles = []
    course_seen: dict[str, dict] = {}
    for r in chosen:
        human_code = _parse_code(r["course_code"]) or ""
        tiles.append({
            "assignment_lms_id": r["lms_id"],
            "title": r["title"] or "(untitled assignment)",
            "course_lms_id": r["course_lms_id"],
            "course_code": human_code,
            "course_title": r["course_title"],
            "due_date": r["due_date"],
            "points": r["points"],
            "kind": r["kind"] or "assignment",
            "summary": (r["summary"] or "")[:160],
            "doc_id": r["doc_id"],
            "doc_updated_at": r["doc_updated_at"],
            "has_doc": bool(r["doc_id"]),
        })
        if r["course_lms_id"] and r["course_lms_id"] not in course_seen:
            course_seen[r["course_lms_id"]] = {
                "lms_id": r["course_lms_id"],
                "code": human_code,
                "title": r["course_title"],
            }

    return {
        "tiles": tiles,
        "courses": list(course_seen.values()),
        "count": len(tiles),
    }


# ─────────────────────────────────────────────────────────────────────────
# Create / open.
# ─────────────────────────────────────────────────────────────────────────

class CreateDocRequest(BaseModel):
    assignment_lms_id: str | None = None
    course_lms_id: str | None = None
    title: str | None = None


@router.post("/homework/doc")
async def create_or_open_doc(body: CreateDocRequest, request: Request):
    """Open the existing document for an assignment, or create a new one.

    Idempotent for assignment-tied docs: clicking the same tile twice
    returns the same document so the student continues where they left
    off.  Blank documents (no assignment) are always created fresh.
    """
    email = _student_email(request)
    graph = get_student_graph(email)

    # Reuse an existing assignment-tied doc.
    if body.assignment_lms_id:
        existing = first_dict(graph.query(
            """
            MATCH (s:Student {email: $e})-[:HAS_DOC]->(d:HomeworkDoc)
                  -[:FOR_ASSIGNMENT]->(a:LMSAssignment {lms_id: $aid})
            RETURN d.doc_id AS doc_id ORDER BY d.updated_at DESC LIMIT 1
            """,
            {"e": email, "aid": body.assignment_lms_id},
        ))
        if existing:
            doc = _load_doc(email, existing["doc_id"])
            if doc:
                return doc

    # Resolve assignment + course context for a fresh doc.
    title = (body.title or "").strip()
    course_lms_id = body.course_lms_id
    if body.assignment_lms_id:
        asg = first_dict(graph.query(
            """
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $aid})
            RETURN a.title AS title, a.course_lms_id AS course_lms_id
            """,
            {"e": email, "aid": body.assignment_lms_id},
        ))
        if not asg:
            raise HTTPException(404, "Assignment not found")
        if not title:
            title = asg["title"] or "Homework document"
        course_lms_id = course_lms_id or asg["course_lms_id"]
        # Many assignments carry no course_lms_id property — derive it from the
        # HAS_ASSIGNMENT edge so the doc is scoped to its course (without this
        # the mold finds no concepts and the draft retrieves across ALL the
        # student's courses, citing the wrong material).
        if not course_lms_id:
            crow = first_dict(graph.query(
                "MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id:$aid}) "
                "RETURN c.lms_id AS cid LIMIT 1",
                {"aid": body.assignment_lms_id}))
            course_lms_id = (crow or {}).get("cid")

    if not title:
        title = "Untitled document"

    doc_id = f"hwd-{uuid.uuid4().hex[:12]}"
    now = _now()
    graph.query(
        """
        MATCH (s:Student {email: $e})
        CREATE (d:HomeworkDoc {
            doc_id: $id, student_email: $e, title: $title,
            assignment_lms_id: $aid, course_lms_id: $cid,
            blocks_json: '[]', chat_json: '[]',
            sources_json: '[]', citation_style: 'mla', commits_json: '[]',
            coach_json: 'null',
            created_at: $now, updated_at: $now
        })
        CREATE (s)-[:HAS_DOC]->(d)
        """,
        {"e": email, "id": doc_id, "title": title,
         "aid": body.assignment_lms_id, "cid": course_lms_id, "now": now},
    )
    if body.assignment_lms_id:
        graph.query(
            """
            MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e})
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $aid})
            MERGE (d)-[:FOR_ASSIGNMENT]->(a)
            """,
            {"e": email, "id": doc_id, "aid": body.assignment_lms_id},
        )

    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(500, "Failed to create document")
    return doc


@router.post("/homework/doc/{doc_id}/clear-chat")
async def clear_chat(doc_id: str, request: Request):
    """Start the conversation over: wipe the chat history (and any in-flight
    draft run state).  The document, framework, sources, and commits are
    left intact."""
    email = _student_email(request)
    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")
    get_student_graph(email).query(
        "MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e}) "
        "SET d.chat_json = '[]', d.draft_run_json = NULL, d.updated_at = $now",
        {"e": email, "id": doc_id, "now": _now()})
    return {"ok": True, "doc_id": doc_id}


@router.get("/homework/doc/{doc_id}")
async def get_doc(doc_id: str, request: Request):
    email = _student_email(request)
    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")
    return doc


# ─────────────────────────────────────────────────────────────────────────
# Mold — the paper-molding step.  Runs the requirements→framework graph and
# seeds the document with the section skeleton + dio's opening message.
# ─────────────────────────────────────────────────────────────────────────

@router.post("/homework/doc/{doc_id}/mold")
async def mold_doc(doc_id: str, request: Request):
    """Derive the execution framework for a document's assignment.

    Idempotent-ish: re-running returns the already-stored framework unless
    the student hasn't written anything yet (in which case we re-mold and
    refresh the skeleton).  Only seeds the heading skeleton + opening
    message when the document is still empty, so we never clobber writing
    already in progress.
    """
    email = _student_email(request)
    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")
    if not doc["assignment_lms_id"]:
        raise HTTPException(400, "Molding needs an assignment-tied document")

    # Already molded and the student has started writing → just return it.
    if doc["molded"] and doc["blocks"]:
        return doc

    result = await run_mold(
        email=email,
        assignment_lms_id=doc["assignment_lms_id"],
        course_lms_id=doc["course_lms_id"],
    )
    framework = result["framework"]
    skeleton = result["skeleton_blocks"]
    opening = result["opening_message"]

    # Route deliverables that are best BUILT WITH the student to a coaching
    # spec. Coached deliverables are filled when the student assembles them, so
    # don't seed the generic section skeleton.
    deliverable = (framework.get("deliverable") or {}).get("deliverable_type", "")
    ct = _course_title(email, doc["assignment_lms_id"], doc["course_lms_id"])
    # Derive the coaching spec from the deliverable + course (parameterised,
    # cached) — no hardcoded per-deliverable routing.  Stores the full spec so
    # chat turns reuse it; None means "not coach-worthy → draft it".
    coach_spec = await coaching_spec_for(
        email=email, deliverable_type=deliverable,
        course_lms_id=doc["course_lms_id"], course_title=ct)
    framework["coach_spec"] = coach_spec or None
    if coach_spec:
        skeleton = []

    graph = get_student_graph(email)
    # Seed skeleton + opening chat only when the page is still blank.
    seed_blocks = skeleton if not doc["blocks"] else doc["blocks"]
    seed_chat = doc["chat"]
    if not seed_chat and opening:
        seed_chat = [{"role": "assistant", "content": opening,
                      "ops_summary": "framework"}]
    graph.query(
        """
        MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e})
        SET d.framework_json = $fw, d.blocks_json = $blocks,
            d.chat_json = $chat, d.updated_at = $now
        """,
        {"e": email, "id": doc_id, "fw": json.dumps(framework),
         "blocks": json.dumps(seed_blocks), "chat": json.dumps(seed_chat),
         "now": _now()},
    )
    return _load_doc(email, doc_id)


class SaveDocRequest(BaseModel):
    title: str | None = None
    blocks: list[dict] | None = None


@router.put("/homework/doc/{doc_id}")
async def save_doc(doc_id: str, body: SaveDocRequest, request: Request):
    """Persist student edits from the in-browser editor.  The student's
    blocks become the base the agent edits on the next turn."""
    email = _student_email(request)
    graph = get_student_graph(email)
    existing = _load_doc(email, doc_id)
    if not existing:
        raise HTTPException(404, "Document not found")

    title = (body.title or existing["title"]).strip() or existing["title"]
    blocks = body.blocks if body.blocks is not None else existing["blocks"]
    graph.query(
        """
        MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e})
        SET d.title = $title, d.blocks_json = $blocks, d.updated_at = $now
        """,
        {"e": email, "id": doc_id, "title": title,
         "blocks": json.dumps(blocks), "now": _now()},
    )
    return {"ok": True, "doc_id": doc_id, "title": title, "blocks": blocks}


# ─────────────────────────────────────────────────────────────────────────
# Chat — one co-creation turn through the LangGraph.
# ─────────────────────────────────────────────────────────────────────────

class DocChatRequest(BaseModel):
    message: str
    blocks: list[dict] | None = None  # client's current view (authoritative if sent)
    suppress_commit: bool = False     # Explain: chat-only, never touch the doc


@router.post("/homework/doc/{doc_id}/chat")
async def doc_chat(doc_id: str, body: DocChatRequest, request: Request):
    """Run one CONVERSATIONAL turn: interpret → (retrieve) → converse.

    The document is NOT changed here — the turn returns a chat reply and,
    when the discussion yields something that belongs in the paper, a
    *staged commit* (an auto-populated commit message + the blocks it would
    push, with citations to coursework and/or known works already
    resolved).  The student applies it via /commit, keeping the document
    high-integrity.
    """
    email = _student_email(request)
    message = (body.message or "").strip()
    if not message:
        raise HTTPException(400, "Empty message")

    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")

    current_blocks = body.blocks if body.blocks is not None else doc["blocks"]
    history = doc["chat"]
    doc_sources = doc.get("sources") or []

    # The whole writing process is ONE LangGraph now (compose_graph): it
    # classifies the turn's intent and routes to a focused node — apply an
    # operation, draft content, coach, discuss, or offer a full draft. No
    # routing glue here; the deliverable's coaching spec (derived at mold time,
    # re-derived for legacy/None docs) is just passed in.
    framework = doc.get("framework") or {}
    deliverable = (framework.get("deliverable") or {}).get("deliverable_type", "")
    coach_spec = framework.get("coach_spec")
    if coach_spec is None or isinstance(coach_spec, str):
        ct = _course_title(email, doc["assignment_lms_id"], doc["course_lms_id"])
        coach_spec = await coaching_spec_for(
            email=email, deliverable_type=deliverable,
            course_lms_id=doc["course_lms_id"], course_title=ct)

    result = await run_scholarly_turn(
        email=email, doc_id=doc_id, title=doc["title"], message=message,
        blocks=current_blocks, history=history,
        assignment_lms_id=doc["assignment_lms_id"],
        assignment_title=doc["assignment_title"],
        course_lms_id=doc["course_lms_id"], framework=doc.get("framework"),
        sources=doc_sources, citation_style=doc.get("citation_style") or "mla",
        coach_spec=coach_spec if isinstance(coach_spec, dict) else None,
        coach_state=doc.get("coach"),
        suppress_commit=bool(body.suppress_commit),
    )
    coach_state_out = result.get("coach_state")

    # Resolve the staged commit (if any) into a ready-to-apply form: assign
    # stable ids to newly-cited works, rewrite the model's ad-hoc refs in the
    # commit blocks, and gather the source records to add (LLM-known works +
    # any quoted coursework materials).
    staged_out = None
    applied = None
    raw = result.get("staged_commit")
    if raw and raw.get("blocks"):
        # SOCRATIC GUARD (Travis, 2026-07-10): no path — compose, coach, or
        # anything else — may stage AI-written prose into the document. The
        # student writes every word; structural ops (title/sections/style)
        # remain allowed. This is the single choke point for all chat turns.
        logger.info("[homework] socratic guard dropped %d staged prose blocks",
                    len(raw.get("blocks") or []))
        raw = {**raw, "blocks": [], "new_sources": raw.get("new_sources") or []}
    if raw:
        merged, ref_to_id = _merge_new_sources(doc_sources, raw.get("new_sources") or [])
        existing_ids = {s.get("id") for s in doc_sources}
        to_add = [s for s in merged if s.get("id") not in existing_ids]
        cblocks = _rewrite_cite_refs(raw.get("blocks") or [], ref_to_id)
        cw_map = {c["id"]: c for c in (result.get("coursework_sources") or [])}
        for cid in cited_ids(cblocks):
            if cid in cw_map and cid not in existing_ids and \
                    not any(s.get("id") == cid for s in to_add):
                to_add.append(_clean_cw_source(cw_map[cid]))
        ops = raw.get("ops") or []
        if cblocks:
            # New prose belongs in the document — stage it for review.
            staged_out = {
                "id": f"cmt-{uuid.uuid4().hex[:8]}",
                "message": raw.get("message") or "Update the document",
                "section_title": raw.get("section_title") or "",
                "blocks": cblocks,
                "ops": ops,
                "sources_to_add": to_add,
            }
        elif ops:
            # Pure structural/metadata change (title, style, sections) — low
            # risk and easily reversed, so just DO IT immediately rather than
            # making the student click a commit card.
            applied = _commit_to_doc(
                email, doc_id, doc, message=raw.get("message") or "Update the document",
                section_title="", blocks=[], ops=ops, sources_to_add=to_add)

    new_history = history + [
        {"role": "user", "content": message},
        {"role": "assistant", "content": result["reply"],
         "staged": bool(staged_out)},
    ]
    new_history = new_history[-60:]

    if coach_state_out is not None:
        get_student_graph(email).query(
            "MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e}) "
            "SET d.chat_json = $chat, d.coach_json = $coach, d.updated_at = $now",
            {"e": email, "id": doc_id, "chat": json.dumps(new_history),
             "coach": json.dumps(coach_state_out), "now": _now()},
        )
    else:
        get_student_graph(email).query(
            "MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e}) "
            "SET d.chat_json = $chat, d.updated_at = $now",
            {"e": email, "id": doc_id, "chat": json.dumps(new_history), "now": _now()},
        )
    # Refresh so the applied payload reflects the persisted chat too.
    if applied is not None:
        applied = _load_doc(email, doc_id)

    return {
        "ok": True,
        "doc_id": doc_id,
        "reply": result["reply"],
        "staged_commit": staged_out,
        "applied": applied,
    }


# ─────────────────────────────────────────────────────────────────────────
# Commit — apply a staged change to the document (the only path that writes
# AI content into the page, keeping it high-integrity).
# ─────────────────────────────────────────────────────────────────────────

class CommitRequest(BaseModel):
    message: str
    section_title: str | None = None
    blocks: list[dict] | None = None
    ops: list[dict] | None = None
    sources_to_add: list[dict] | None = None


def _commit_to_doc(email: str, doc_id: str, doc: dict, *, message: str,
                   section_title: str, blocks: list[dict], ops: list[dict],
                   sources_to_add: list[dict]) -> dict:
    """Apply a commit (ops + content + sources) to the document, log it, and
    return the reloaded doc.  Shared by the /commit endpoint and the inline
    auto-apply of ops-only commits from chat."""
    sources = [normalize_source(s) for s in (doc.get("sources") or []) if s.get("id")]
    keys = {_src_key(s): s["id"] for s in sources}
    for raw in (sources_to_add or []):
        norm = normalize_source(raw)
        if not (norm.get("title") or norm.get("authors")):
            continue
        if _src_key(norm) in keys:
            continue
        norm["id"] = raw.get("id") or f"src-{uuid.uuid4().hex[:8]}"
        sources.append(norm)
        keys[_src_key(norm)] = norm["id"]

    # 1) structural / metadata ops, then 2) content placement.
    new_blocks, title, style = _apply_ops(
        doc["blocks"], ops or [], doc["title"], doc.get("citation_style") or "mla")
    if blocks:
        new_blocks = _apply_commit(new_blocks, section_title or "", blocks)

    entry = {
        "id": f"cmt-{uuid.uuid4().hex[:8]}",
        "message": (message or "").strip() or "Update document",
        "section_title": (section_title or "").strip(),
        "at": _now(),
    }
    commits = (doc.get("commits") or []) + [entry]
    get_student_graph(email).query(
        """
        MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e})
        SET d.blocks_json = $blocks, d.sources_json = $sources,
            d.commits_json = $commits, d.title = $title,
            d.citation_style = $style, d.updated_at = $now
        """,
        {"e": email, "id": doc_id, "blocks": json.dumps(new_blocks),
         "sources": json.dumps(sources), "commits": json.dumps(commits),
         "title": title, "style": style, "now": _now()},
    )
    out = _load_doc(email, doc_id)
    out["committed"] = entry
    return out


@router.post("/homework/doc/{doc_id}/commit")
async def commit_doc(doc_id: str, body: CommitRequest, request: Request):
    """Push a staged commit into the document: apply any document operations
    (title / sections / style), merge sources, place content under the target
    section, and record it in the commit log."""
    email = _student_email(request)
    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")
    if body.blocks:
        raise HTTPException(410, MSG_SOCRATIC)
    if not body.ops:
        raise HTTPException(400, "Commit has no operations")
    return _commit_to_doc(
        email, doc_id, doc, message=body.message,
        section_title=body.section_title or "", blocks=body.blocks or [],
        ops=body.ops or [], sources_to_add=body.sources_to_add or [])


# ─────────────────────────────────────────────────────────────────────────
# Autonomous full-paper draft — runs the writing graph in the background and
# returns one reviewable staged commit per section.
# ─────────────────────────────────────────────────────────────────────────

def _write_draft_run(email: str, doc_id: str, obj: dict) -> None:
    get_student_graph(email).query(
        "MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e}) "
        "SET d.draft_run_json = $run",
        {"e": email, "id": doc_id, "run": json.dumps(obj)})


def _read_draft_run(email: str, doc_id: str) -> dict | None:
    row = first_dict(get_student_graph(email).query(
        "MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e}) "
        "RETURN d.draft_run_json AS run", {"e": email, "id": doc_id}))
    if not row or not row.get("run"):
        return None
    try:
        return json.loads(row["run"])
    except (ValueError, TypeError):
        return None


def _resolve_draft_commits(doc_sources: list[dict], run: dict) -> list[dict]:
    """Turn the writing graph's per-section packages into ready-to-apply
    staged commits: resolve citation refs to stable ids, rewrite tokens, and
    attach the source records each section needs."""
    merged, ref_to_id = _merge_new_sources(doc_sources, run.get("new_sources") or [])
    existing_ids = {s.get("id") for s in doc_sources}
    to_add_all = [s for s in merged if s.get("id") not in existing_ids]
    cw_map = {c["id"]: c for c in (run.get("coursework_sources") or []) if c.get("id")}
    commits: list[dict] = []
    for sec in run.get("sections") or []:
        blocks = _rewrite_cite_refs(sec.get("blocks") or [], ref_to_id)
        cited = set(cited_ids(blocks))
        sec_sources = [s for s in to_add_all if s.get("id") in cited]
        for cid in cited:
            if cid in cw_map and cid not in existing_ids and \
                    not any(s.get("id") == cid for s in sec_sources):
                sec_sources.append(_clean_cw_source(cw_map[cid]))
        commits.append({
            "id": f"cmt-{uuid.uuid4().hex[:8]}",
            "message": sec.get("message") or f"Draft {sec.get('title', 'section')}",
            "section_title": sec.get("title", ""),
            "blocks": blocks,
            "ops": [],
            "sources_to_add": sec_sources,
        })
    return commits


async def _run_draft_bg(email: str, doc_id: str) -> None:
    def progress(trace: list[str]) -> None:
        _write_draft_run(email, doc_id, {"status": "running", "trace": trace})
    try:
        doc = _load_doc(email, doc_id)
        if not doc:
            return
        # Ensure the draft is course-scoped — without a course_lms_id, retrieval
        # spans every course's chunks and cites the wrong material.
        course_lms_id = doc.get("course_lms_id")
        if not course_lms_id and doc.get("assignment_lms_id"):
            g = get_student_graph(email)
            crow = first_dict(g.query(
                "MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id:$aid}) "
                "RETURN c.lms_id AS cid LIMIT 1", {"aid": doc["assignment_lms_id"]}))
            course_lms_id = (crow or {}).get("cid")
        run = await run_draft(
            email=email, title=doc["title"], framework=doc["framework"],
            assignment_lms_id=doc["assignment_lms_id"], course_lms_id=course_lms_id,
            existing_sources=doc.get("sources") or [],
            citation_style=doc.get("citation_style") or "mla",
            progress_cb=progress)
        commits = _resolve_draft_commits(doc.get("sources") or [], run)
        _write_draft_run(email, doc_id, {
            "status": "done", "trace": run.get("trace") or [],
            "global_critique": run.get("global_critique") or {},
            "commits": commits, "section_count": len(commits),
            "finished_at": _now()})
    except Exception as e:
        logger.exception("homework draft background run failed")
        _write_draft_run(email, doc_id, {"status": "error", "error": str(e)})


@router.post("/homework/doc/{doc_id}/draft")
async def start_draft(doc_id: str, request: Request, background: BackgroundTasks):
    """Kick off an autonomous full-paper draft (runs the writing graph in the
    background — it's a ~30-70s job). Poll /draft/status for progress and the
    per-section staged commits."""
    # SOCRATIC: the autonomous full-paper writer is retired from the product
    # surface (Travis, 2026-07-10) — colleges must never see a paper mill.
    _student_email(request)
    raise HTTPException(410, MSG_SOCRATIC)


@router.get("/homework/doc/{doc_id}/draft/status")
async def draft_status(doc_id: str, request: Request):
    _student_email(request)
    return {"status": "disabled", "message": MSG_SOCRATIC}


# ─────────────────────────────────────────────────────────────────────────
# Citation style + source management.
# ─────────────────────────────────────────────────────────────────────────

class StyleRequest(BaseModel):
    style: str


@router.post("/homework/doc/{doc_id}/style")
async def set_style(doc_id: str, body: StyleRequest, request: Request):
    """Switch the document's citation style.  In-text marks and the
    bibliography reflow to the new style on the next render — the stored
    tokens never change, only how they're formatted."""
    email = _student_email(request)
    style = (body.style or "").lower().strip()
    if style not in STYLES:
        raise HTTPException(400, f"Unknown style; choose one of {', '.join(STYLES)}")
    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")
    graph = get_student_graph(email)
    graph.query(
        "MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e}) "
        "SET d.citation_style = $style, d.updated_at = $now",
        {"e": email, "id": doc_id, "style": style, "now": _now()},
    )
    return _load_doc(email, doc_id)


class SourceRequest(BaseModel):
    source: dict


@router.post("/homework/doc/{doc_id}/sources")
async def upsert_source(doc_id: str, body: SourceRequest, request: Request):
    """Add a new citation source, or update an existing one (matched by id).
    Returns the refreshed document with the recomputed bibliography."""
    email = _student_email(request)
    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")
    incoming = normalize_source(body.source or {})
    if not (incoming.get("title") or incoming.get("authors")):
        raise HTTPException(400, "A source needs at least a title or an author")
    sources = list(doc.get("sources") or [])
    sid = (body.source or {}).get("id")
    if sid:
        sources = [incoming if s.get("id") == sid else s for s in sources]
        if not any(s.get("id") == sid for s in sources):
            incoming["id"] = sid
            sources.append(incoming)
        else:
            incoming["id"] = sid
    else:
        incoming["id"] = f"src-{uuid.uuid4().hex[:8]}"
        sources.append(incoming)
    graph = get_student_graph(email)
    graph.query(
        "MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e}) "
        "SET d.sources_json = $sources, d.updated_at = $now",
        {"e": email, "id": doc_id, "sources": json.dumps(sources), "now": _now()},
    )
    out = _load_doc(email, doc_id)
    out["new_source_id"] = incoming["id"]
    return out


@router.delete("/homework/doc/{doc_id}/source/{sid}")
async def delete_source(doc_id: str, sid: str, request: Request):
    email = _student_email(request)
    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")
    sources = [s for s in (doc.get("sources") or []) if s.get("id") != sid]
    graph = get_student_graph(email)
    graph.query(
        "MATCH (d:HomeworkDoc {doc_id: $id, student_email: $e}) "
        "SET d.sources_json = $sources, d.updated_at = $now",
        {"e": email, "id": doc_id, "sources": json.dumps(sources), "now": _now()},
    )
    return _load_doc(email, doc_id)


# ─────────────────────────────────────────────────────────────────────────
# Auto-cite a selection — "cite this".  Finds candidate sources for a passage
# the student highlighted, from coursework + the model's known works + web.
# ─────────────────────────────────────────────────────────────────────────

class CiteSelectionRequest(BaseModel):
    text: str


@router.post("/homework/doc/{doc_id}/cite-selection")
async def cite_selection(doc_id: str, body: CiteSelectionRequest, request: Request):
    """Predict the best citation for a highlighted passage: gather candidates
    (coursework / known work / web) and let the model pick the one that
    genuinely supports it. Returns {chosen, candidates}; the client adds the
    chosen source via /sources and inserts the token at the selection."""
    email = _student_email(request)
    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")
    text = (body.text or "").strip()
    if len(text) < 8:
        raise HTTPException(400, "Select a sentence or phrase to cite")
    from app.homework.cite_finder import predict_citation
    result = await predict_citation(
        email=email, text=text,
        course_lms_id=doc["course_lms_id"],
        assignment_lms_id=doc["assignment_lms_id"])
    return {"ok": True, **result}


class ElaborateRequest(BaseModel):
    text: str


@router.post("/homework/doc/{doc_id}/elaborate")
async def elaborate_selection(doc_id: str, body: ElaborateRequest, request: Request):
    """Expand a highlighted passage in place: returns 2-4 additional sentences
    that follow naturally after it, grounded in the student's coursework. The
    client inserts them right after the selection (immediate, undoable)."""
    email = _student_email(request)
    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")
    text = (body.text or "").strip()
    if len(text) < 8:
        raise HTTPException(400, "Select a sentence or phrase to elaborate")

    from app.homework.retrieval import ground
    from app.qwen import QwenError, chat_json
    try:
        ctx, _cites = await ground(
            email=email, query=text,
            assignment_lms_id=doc["assignment_lms_id"],
            course_lms_id=doc["course_lms_id"], top_k=3)
    except Exception:
        ctx = ""

    system = (
        "/no_think\n"
        "You expand a passage from a student's paper. Write 2-4 sentences of "
        "additional depth, detail, and reasoning that follow on NATURALLY after "
        "the passage — do not repeat or restate it, and match the voice. Ground "
        "the expansion in the provided course material when relevant. "
        "Output ONLY a JSON object: {\"elaboration\": \"<the new sentences>\"}."
    )
    user = (f'Passage:\n"{text}"\n\n'
            + (f"Course material to draw on:\n{ctx[:1600]}\n\n" if ctx else "")
            + 'Return ONLY {"elaboration": "..."}.')
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=600, temperature=0.5)
    except QwenError as e:
        raise HTTPException(503, f"Model unavailable: {e}")
    elaboration = str(b.get("elaboration") or "").strip() if isinstance(b, dict) else ""
    return {"ok": True, "elaboration": elaboration}


class RewriteRequest(BaseModel):
    text: str
    mode: str   # summarize | concise


@router.post("/homework/doc/{doc_id}/rewrite")
async def rewrite_selection(doc_id: str, body: RewriteRequest, request: Request):
    """Transform a highlighted passage in place. mode=summarize condenses it;
    mode=concise tightens it without changing the claims. The client replaces
    the selection with the result."""
    email = _student_email(request)
    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")
    text = (body.text or "").strip()
    mode = (body.mode or "").strip().lower()
    if len(text) < 8:
        raise HTTPException(400, "Select a sentence or phrase first")
    instr = {
        "summarize": ("Summarize this passage into a brief, faithful summary "
                      "(roughly a third of the length). Keep the key point(s), "
                      "drop the detail, and preserve the academic voice."),
        "concise": ("Rewrite this passage to be more concise and tightly "
                    "worded WITHOUT changing its meaning or claims. Remove "
                    "redundancy and filler; keep the same content and voice."),
    }.get(mode)
    if not instr:
        raise HTTPException(400, "mode must be 'summarize' or 'concise'")

    from app.qwen import QwenError, chat_json
    system = ("/no_think\nYou edit a passage from a student's paper. " + instr
              + " Output ONLY a JSON object {\"rewrite\": \"<the rewritten "
              "passage>\"} — just the passage, no preamble or quotes around it.")
    user = f'Passage:\n"{text}"\n\nReturn ONLY {{"rewrite": "..."}}.'
    try:
        b = await chat_json([{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                            max_tokens=700, temperature=0.3)
    except QwenError as e:
        raise HTTPException(503, f"Model unavailable: {e}")
    rewrite = str(b.get("rewrite") or "").strip() if isinstance(b, dict) else ""
    return {"ok": True, "rewrite": rewrite}


# ─────────────────────────────────────────────────────────────────────────
# Export — a real .docx.
# ─────────────────────────────────────────────────────────────────────────

@router.get("/homework/doc/{doc_id}/export.docx")
async def export_docx(doc_id: str, request: Request):
    email = _student_email(request)
    doc = _load_doc(email, doc_id)
    if not doc:
        raise HTTPException(404, "Document not found")

    data = build_docx(title=doc["title"], blocks=doc["blocks"],
                      sources=doc.get("sources") or [],
                      style=doc.get("citation_style") or "mla")
    safe = "".join(ch for ch in (doc["title"] or "document")
                   if ch.isalnum() or ch in " -_").strip() or "document"
    headers = {
        "Content-Disposition": f'attachment; filename="{safe}.docx"',
        "Cache-Control": "no-store",
    }
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers=headers,
    )
