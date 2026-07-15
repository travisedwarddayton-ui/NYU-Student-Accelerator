"""
ContentExtractor — LangGraph that downloads, parses, chunks, embeds, and
runs Qwen concept extraction over every :LMSResource the CourseAgent
ingested. Replaces app/sync/material_extractor.py::run_daemon (which has
been crash-looping in production).

Topology — per-resource Send fan-out:

    START → load_pending → (Send per LMSResource → process_resource) → emit_complete → END

Wraps the existing primitives in material_extractor.py — does NOT
reimplement the fetch/parse/chunk/embed/Qwen logic. Persistence schema
unchanged: (:LMSChunk) and (:LMSConcept) MENTIONED by (:LMSResource) and
COVERED by (:LMSCourse).

State + checkpointing via MongoSaver so a crash mid-sweep can resume
without re-processing already-completed resources.
"""

from __future__ import annotations

import asyncio
import logging
import operator
import time
from datetime import datetime, timezone
from typing import Annotated, Any, TypedDict

from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
from langgraph.constants import Send
from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.sync.material_extractor import (
    _list_unprocessed,
    process_resource,
)

logger = logging.getLogger(__name__)


# ─── State ───────────────────────────────────────────────────────────────


class TraceEntry(TypedDict):
    node: str
    at: float
    note: str


class ErrorEntry(TypedDict):
    node: str
    resource_id: str | None
    code: str
    message: str


class ResourceResult(TypedDict):
    id: str
    status: str
    chars: int | None
    chunks: int | None
    concepts: int | None
    reason: str | None


class State(TypedDict, total=False):
    # Input
    student_email: str | None  # None = all students
    course_lms_id: str | None  # None = all courses
    fastapi_url: str
    invocation_id: str
    retry_failed: bool         # re-queue retriably-failed materials

    # Discovery
    pending: list[dict[str, Any]]

    # Per-resource Send payload (carries the material dict to the worker)
    material: dict[str, Any]

    # Output (append-reducer)
    results: Annotated[list[ResourceResult], operator.add]
    trace: Annotated[list[TraceEntry], operator.add]
    errors: Annotated[list[ErrorEntry], operator.add]

    # Terminal
    outcome: dict[str, Any]


def _trace(node: str, note: str = "") -> list[TraceEntry]:
    return [{"node": node, "at": time.time(), "note": note}]


def _err(node: str, code: str, message: str, resource_id: str | None = None) -> list[ErrorEntry]:
    return [{"node": node, "resource_id": resource_id, "code": code, "message": message}]


# ─── Nodes ───────────────────────────────────────────────────────────────


async def load_pending(state: State) -> dict[str, Any]:
    """Pull the unprocessed :LMSResource rows from Falkor."""
    try:
        rows = _list_unprocessed(
            student_email=state.get("student_email"),
            course_lms_id=state.get("course_lms_id"),
            limit=500,  # safety cap per sweep; idempotent — re-running picks up where we left off
            retry_failed=bool(state.get("retry_failed")),
        )
    except Exception as e:
        return {
            "outcome": {
                "kind": "failed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "summary": {},
            },
            "errors": _err("load_pending", "QUERY_FAILED", str(e)),
            "trace": _trace("load_pending", f"query failed: {e}"),
        }
    return {
        "pending": rows,
        "trace": _trace("load_pending", f"{len(rows)} unprocessed resource(s)"),
    }


async def process_one_resource(state: State) -> dict[str, Any]:
    """Run the full per-resource pipeline. Wraps material_extractor.process_resource
    which does: fetch → parse → chunk → embed → Qwen → persist.

    The Send payload puts the material under state['material']."""
    mat = state.get("material") or {}
    mid = mat.get("id") or "<unknown>"
    try:
        result = await process_resource(
            material=mat,
            fastapi_url=state.get("fastapi_url") or "http://web:8000",
        )
    except Exception as e:
        return {
            "results": [{"id": mid, "status": "crash", "chars": None, "chunks": None, "concepts": None, "reason": str(e)[:300]}],
            "errors": _err("process_one_resource", "CRASH", str(e), resource_id=mid),
            "trace": _trace("process_one_resource", f"{mid}: crashed"),
        }
    return {
        "results": [{
            "id": result.get("id", mid),
            "status": result.get("status", "unknown"),
            "chars": result.get("chars"),
            "chunks": result.get("chunks"),
            "concepts": result.get("concepts"),
            "reason": result.get("reason"),
        }],
        "trace": _trace(
            "process_one_resource",
            f"{mid}: {result.get('status')} (chunks={result.get('chunks')}, concepts={result.get('concepts')})",
        ),
    }


async def emit_complete(state: State) -> dict[str, Any]:
    results = state.get("results") or []
    ok = sum(1 for r in results if r.get("status") == "ok")
    failed = len(results) - ok
    total_chunks = sum((r.get("chunks") or 0) for r in results)
    total_concepts = sum((r.get("concepts") or 0) for r in results)
    errors = state.get("errors") or []

    kind = "ok" if (not errors and failed == 0) else ("partial" if ok > 0 else "failed")
    return {
        "outcome": {
            "kind": kind,
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "summary": {
                "resources_total": len(results),
                "resources_ok": ok,
                "resources_failed": failed,
                "chunks_written": total_chunks,
                "concepts_extracted": total_concepts,
                "errors": len(errors),
            },
        },
        "trace": _trace("emit_complete", f"ok={ok}/{len(results)} chunks={total_chunks} concepts={total_concepts}"),
    }


# ─── Routers ─────────────────────────────────────────────────────────────


def dispatch_per_resource(state: State):
    pending = state.get("pending") or []
    if not pending:
        return "emit_complete"
    return [Send("process_one_resource", {**state, "material": m}) for m in pending]


# ─── Build ───────────────────────────────────────────────────────────────


def build_content_extractor_graph(checkpointer: AsyncMongoDBSaver | None = None):
    g = StateGraph(State)
    g.add_node("load_pending", load_pending)
    g.add_node("process_one_resource", process_one_resource)
    g.add_node("emit_complete", emit_complete)
    g.add_edge(START, "load_pending")
    g.add_conditional_edges(
        "load_pending",
        dispatch_per_resource,
        ["process_one_resource", "emit_complete"],
    )
    g.add_edge("process_one_resource", "emit_complete")
    g.add_edge("emit_complete", END)
    if checkpointer is not None:
        return g.compile(checkpointer=checkpointer)
    return g.compile()


async def run_content_extractor(
    *,
    student_email: str | None = None,
    course_lms_id: str | None = None,
    retry_failed: bool = False,
    fastapi_url: str = "http://web:8000",
) -> dict[str, Any]:
    invocation_id = f"{int(time.time() * 1000)}"
    async with AsyncMongoDBSaver.from_conn_string(settings.mongo_uri, db_name="dio") as checkpointer:
        graph = build_content_extractor_graph(checkpointer)
        config = {
            "configurable": {"thread_id": f"content-extract-{student_email or 'all'}-{invocation_id}"},
            "recursion_limit": 500,  # 1 + N resources + 1; default is 25
        }
        result = await graph.ainvoke({
            "student_email": student_email,
            "course_lms_id": course_lms_id,
            "fastapi_url": fastapi_url,
            "invocation_id": invocation_id,
            "retry_failed": retry_failed,
            "results": [],
            "trace": [],
            "errors": [],
        }, config=config)
    logger.info("[content-extractor] %s outcome=%s", student_email or "(all)", (result or {}).get("outcome"))
    return result


async def enqueue_content_extractor(student_email: str | None = None,
                                    course_lms_id: str | None = None,
                                    retry_failed: bool = False):
    """BackgroundTask-friendly entry point — never raises."""
    try:
        await run_content_extractor(student_email=student_email,
                                    course_lms_id=course_lms_id,
                                    retry_failed=retry_failed)
    except Exception as e:
        logger.exception("[content-extractor] crashed: %s", e)
