"""SyllabusReader LangGraph — composes one syllabus's reader payload.

The v5 syllabus thread opens a viewer + chat panel. The viewer needs:
  • Resource meta (title, course, file_type, url)
  • The reassembled extracted text (when chunks exist) OR a render-mode
    hint for the frontend to iframe the PDF directly
  • A chunk count so the UI can show "N indexed passages"

Chat retrieval lives in the existing POST /api/syllabus/{rid}/chat
endpoint — that one's per-message and not graph-shaped. This graph
backs the GET /text path so re-opening a syllabus inside a session
returns the same reassembled text without re-running the dedup pass.

Keyed by (student_email, resource_id). Read-only.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.falkordb_helpers import first_dict
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


class SyllabusReaderState(TypedDict, total=False):
    student_email: str
    resource_id: str
    meta: Optional[dict]
    chunks: list[str]
    full_text: str
    render_mode: str
    # Enrichment — same shape today/course/concept consume.
    concepts_in_syllabus: list[dict]
    sister_materials: list[dict]
    course_weak_grades: list[dict]
    payload: dict
    trace: list[dict]


def _trace(node: str, note: str = "") -> list[dict]:
    return [{"node": node, "at": datetime.now(timezone.utc).isoformat(), "note": note}]


def _join_chunks_dedupe_overlap(chunks: list[str], overlap: int = 150) -> str:
    """Reassemble chunks while stripping the sliding-window overlap
    added by the material extractor. Lifted verbatim from
    app/api/syllabus.py so the graph and the legacy endpoint produce
    identical text."""
    if not chunks: return ""
    parts = [chunks[0]]
    for i in range(1, len(chunks)):
        prev = parts[-1]
        cur = chunks[i]
        cap = min(overlap, len(prev), len(cur))
        match = 0
        for k in range(cap, 0, -1):
            if prev[-k:] == cur[:k]:
                match = k
                break
        parts.append(cur[match:])
    return "".join(parts)


# ─── Nodes ─────────────────────────────────────────────────────────────────


async def load_meta(state: SyllabusReaderState) -> dict:
    email = state["student_email"]
    rid = state["resource_id"]
    graph = get_student_graph(email)
    res = graph.query(
        """
        MATCH (r:LMSResource {student_email: $email})
        WHERE coalesce(r.resource_id, r.id) = $rid
        OPTIONAL MATCH (c:LMSCourse {student_email: $email})
                      -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r)
        RETURN r.title, r.summary, r.url,
               coalesce(r.resource_type, r.type) AS file_type,
               coalesce(r.material_kind, r.kind) AS kind,
               c.title, c.code
        LIMIT 1
        """,
        {"email": email, "rid": rid},
    )
    meta = first_dict(res)
    if not meta:
        # LMSAssignment fallback — same shape as the inline endpoint.
        res = graph.query(
            """
            MATCH (a:LMSAssignment {student_email: $email, lms_id: $rid})
            OPTIONAL MATCH (c:LMSCourse {student_email: $email})
                          -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(a)
            OPTIONAL MATCH (c2:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT]->(a)
            RETURN a.title, a.summary, a.html_url,
                   'assignment' AS file_type, 'assignment' AS kind,
                   coalesce(c.title, c2.title), coalesce(c.code, c2.code)
            LIMIT 1
            """,
            {"email": email, "rid": rid},
        )
        meta = first_dict(res)
    return {"meta": meta, "trace": _trace("load_meta", "found" if meta else "404")}


async def load_chunks(state: SyllabusReaderState) -> dict:
    if not state.get("meta"): return {"chunks": []}
    email = state["student_email"]
    rid = state["resource_id"]
    graph = get_student_graph(email)
    out: list[str] = []
    # LMSResource first
    try:
        r = graph.query(
            """
            MATCH (r:LMSResource {student_email: $email})-[:HAS_CHUNK]->(ch:LMSChunk)
            WHERE coalesce(r.resource_id, r.id) = $rid
            RETURN ch.text, ch.position
            ORDER BY ch.position ASC
            """,
            {"email": email, "rid": rid},
        )
        out = [(row[0] or "") for row in r.result_set]
    except Exception as e:
        logger.debug("syllabus chunks (resource): %s", e)
    # LMSAssignment fallback (a few legacy items chunked under that label)
    if not out:
        try:
            r = graph.query(
                """
                MATCH (a:LMSAssignment {student_email: $email, lms_id: $rid})
                      -[:HAS_CHUNK]->(ch:LMSChunk)
                RETURN ch.text, ch.position
                ORDER BY ch.position ASC
                """,
                {"email": email, "rid": rid},
            )
            out = [(row[0] or "") for row in r.result_set]
        except Exception as e:
            logger.debug("syllabus chunks (assignment): %s", e)
    return {"chunks": out,
            "trace": _trace("load_chunks", f"{len(out)} chunks")}


async def assemble(state: SyllabusReaderState) -> dict:
    """Resolve how this syllabus will render. Semantic-layer rule (NO
    external iframes — see feedback_semantic_layer_no_externals memory):
    we serve only what's in the database. If chunks exist, reassemble
    text. If the source is a cached PDF, stream the bytes we already
    fetched. Otherwise emit `ingestion_pending` so the UI shows an
    honest 'we don't have this yet, re-sync to ingest it' message
    instead of iframing Google Docs / Brightspace / external sites.
    Missing chunks = ingestion bug, not UX fallback.
    """
    full_text = _join_chunks_dedupe_overlap(state.get("chunks") or [])
    meta = state.get("meta") or {}
    url = (meta.get("url") or "")
    file_type = (meta.get("file_type") or "").lower()
    url_lower = url.lower()
    if full_text:
        render_mode = "text"
    elif url_lower.endswith(".pdf") or file_type == "pdf":
        # Streamed bytes from the cached file in our store — not external.
        render_mode = "pdf"
    else:
        # Used to be 'gdoc' / 'external' fallbacks that iframed the LMS
        # URL. Removed: those linked outside Dio, violating the semantic
        # -layer guarantee. Now: signal ingestion_pending so the UI can
        # prompt a re-sync.
        render_mode = "ingestion_pending"
    return {
        "full_text": full_text,
        "render_mode": render_mode,
        "trace": _trace("assemble", f"mode={render_mode} chars={len(full_text)}"),
    }


async def load_enrichment(state: SyllabusReaderState) -> dict:
    """Three enrichment surfaces specific to a syllabus / material:

      concepts_in_syllabus  — what this document teaches (chips)
      sister_materials      — other resources in the course sharing
                              at least one concept with this one
      course_weak_grades    — items in this course where the student
                              is bleeding points; honest signal even
                              if the syllabus itself is "fine"

    All three reuse shared helpers from app/concepts/enrichment.py so
    the data shapes match today/concept/course views — same CSS
    components render them identically across surfaces.
    """
    from app.concepts.enrichment import (
        concepts_in_resource, sister_materials_of, weak_grades_in_course,
    )
    if not state.get("meta"):
        return {"concepts_in_syllabus": [], "sister_materials": [],
                "course_weak_grades": [],
                "trace": _trace("load_enrichment", "skip — no meta")}

    email = state["student_email"]
    rid = state["resource_id"]
    # Resolve course lms_id for this resource so the weak-grade scan
    # targets the right course. Pulled fresh because the meta dict
    # from /text returns `course_code` not the lms_id.
    graph = get_student_graph(email)
    course_lms_id = None
    try:
        c_res = graph.query(
            """
            MATCH (c:LMSCourse {student_email: $email})
                  -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r:LMSResource)
            WHERE coalesce(r.resource_id, r.id) = $rid
            RETURN c.lms_id LIMIT 1
            """,
            {"email": email, "rid": rid},
        )
        if c_res.result_set:
            course_lms_id = c_res.result_set[0][0]
    except Exception as e:
        logger.debug("syllabus enrichment course lookup: %s", e)

    concepts = await concepts_in_resource(
        student_email=email, resource_id=rid, course_lms_id=course_lms_id,
    )
    sisters = await sister_materials_of(
        student_email=email, resource_id=rid, course_lms_id=course_lms_id,
    )
    weak = await weak_grades_in_course(
        student_email=email, course_lms_id=course_lms_id,
    ) if course_lms_id else []

    return {
        "concepts_in_syllabus": concepts,
        "sister_materials": sisters,
        "course_weak_grades": weak,
        "trace": _trace("load_enrichment",
                        f"concepts={len(concepts)} sisters={len(sisters)} weak={len(weak)}"),
    }


async def emit(state: SyllabusReaderState) -> dict:
    meta = state.get("meta")
    if not meta:
        return {"payload": None, "trace": _trace("emit", "404")}
    rid = state["resource_id"]
    render_mode = state.get("render_mode", "empty")
    full_text = state.get("full_text", "")
    return {
        "payload": {
            "ok": True,
            "title": meta.get("title"),
            "summary": meta.get("summary"),
            "course_title": meta.get("course_title") or meta.get("c.title"),
            "course_code":  meta.get("course_code")  or meta.get("c.code"),
            "file_type": meta.get("file_type"),
            "kind": meta.get("kind"),
            # Intentionally NOT exposing the LMS URL in the payload —
            # serving it tempts callers to iframe externally, which
            # violates the semantic-layer rule. The graph still has it
            # internally for re-ingestion; the frontend doesn't need it.
            "render_mode": render_mode,
            "file_url": f"/api/syllabus/{rid}/file" if render_mode == "pdf" else None,
            "text": full_text,
            "chunk_count": len(state.get("chunks") or []),
            "char_count": len(full_text),
            # Enrichment surfaces — same data shapes as today / concept / course
            "concepts_in_syllabus": state.get("concepts_in_syllabus") or [],
            "sister_materials":     state.get("sister_materials") or [],
            "course_weak_grades":   state.get("course_weak_grades") or [],
        },
        "trace": _trace("emit", "ok"),
    }


def build_syllabus_reader_graph(checkpointer=None):
    g = StateGraph(SyllabusReaderState)
    g.add_node("load_meta",       load_meta)
    g.add_node("load_chunks",     load_chunks)
    g.add_node("assemble",        assemble)
    g.add_node("load_enrichment", load_enrichment)
    g.add_node("emit",            emit)
    g.add_edge(START, "load_meta")
    g.add_edge("load_meta",       "load_chunks")
    g.add_edge("load_chunks",     "assemble")
    g.add_edge("assemble",        "load_enrichment")
    g.add_edge("load_enrichment", "emit")
    g.add_edge("emit",            END)
    return g.compile(checkpointer=checkpointer) if checkpointer is not None else g.compile()


async def run_syllabus_reader(student_email: str, resource_id: str) -> dict | None:
    from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
    async with AsyncMongoDBSaver.from_conn_string(settings.mongo_uri, db_name="dio") as cp:
        graph = build_syllabus_reader_graph(cp)
        config = {
            "configurable": {"thread_id": f"syllabus-{student_email}-{resource_id}"},
            "recursion_limit": 30,
        }
        out = await graph.ainvoke({
            "student_email": student_email,
            "resource_id": resource_id,
            "trace": [],
        }, config=config)
    return out.get("payload")
