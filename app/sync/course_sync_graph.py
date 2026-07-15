"""Course-scoped sync LangGraph — the canonical, idempotent unit of LMS work.

Why this graph exists
─────────────────────
The dashboard "↻ trigger re-sync" button and post-auth fanouts both need
to converge a single course's graph state with what the LMS currently has.
Before this graph, the codebase had two diverging paths:

  • Global sync: post_auth_graph → /session/sync-courses (TS), then a
    fire-and-forget chain of Python sweeps that operate on the whole
    student.  Course-coverage is implicit.

  • Resync button: direct call to ContentExtractor only, which can't
    create courses or pull announcements — only re-process resources
    that already exist.  Shell courses (no resources) can't recover.

This graph unifies both: ONE deterministic pipeline that pulls fresh
LMS data for a single course from the agents service (D2L/Canvas), then
runs the four Python enrichment sweeps scoped to that one course.

Idempotency contract
────────────────────
Every node is safe to re-run.  Tombstones live at three layers:

  1. TS CourseAgent persists with MERGE on (student_email, lms_id) for
     every node kind.  Re-running converges, doesn't duplicate.

  2. Python sweeps each maintain their own Mongo tombstone collections
     keyed on content-hash (resource_concept_runs, announcement_concept_runs,
     etc.) — unchanged input = zero LLM calls.

  3. This graph writes a run-summary tombstone to course_sync_runs
     keyed on (student_email, course_lms_id) so we can answer
     "when was this course last fully synced and what did it produce".
     This is observability, not deduplication.

Scale
─────
Per-course wall time:
  • Empty shell course (no D2L data): ~10 s total — agents call returns
    fast, sweeps no-op.
  • Active course with 50 resources: ~3-8 min, dominated by Voyage
    embed + Qwen concept extraction.

At 10k students × 6 courses average × weekly poll, this is the
canonical sync unit and should be the only path that hits the LMS.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.lms_config import lms_for_university

logger = logging.getLogger(__name__)


class CourseSyncState(TypedDict, total=False):
    student_email: str
    course_lms_id: str
    invocation_id: str
    # When True, skip the agents /session/sync-courses call — used by
    # post_auth_graph after a global pull has already landed data for
    # every course, so we just want the per-course enrichment chain.
    skip_agents_pull: bool
    # Step outputs — set by each node, observable in trace.
    agents_outcome: dict[str, Any]
    content_extractor_outcome: dict[str, Any]
    projection_outcome: dict[str, Any]
    announcement_concepts_outcome: dict[str, Any]
    resource_concepts_outcome: dict[str, Any]
    trace: list[dict[str, Any]]
    errors: list[dict[str, Any]]


def _trace(node: str, note: str) -> list[dict[str, Any]]:
    return [{"node": node, "at": time.time(), "note": note}]


def _err(node: str, code: str, message: str) -> list[dict[str, Any]]:
    return [{"node": node, "code": code, "message": message}]


# ── Nodes ──────────────────────────────────────────────────────────────


async def pull_from_agents(state: CourseSyncState) -> dict[str, Any]:
    """POST /session/sync-courses with course_lms_id filter.

    The TS CourseAgent now honours courseIdFilter — it still fetches the
    cheap course-list endpoint but only dispatches the N×F-Send fan-out
    for the matching lms_id.  All writes are MERGE-keyed, so re-running
    converges without duplication.

    Skipped when state.skip_agents_pull is True (post_auth_graph already
    ran the global pull for every course on this student).
    """
    if state.get("skip_agents_pull"):
        return {
            "agents_outcome": {"skipped": True},
            "trace": _trace("pull_from_agents",
                            "skipped (global pull already ran)"),
        }
    email = state["student_email"]
    cid = state["course_lms_id"]
    domain = email.split("@", 1)[-1]
    lms = lms_for_university(domain) or {}
    portal_base_url = lms.get("url")
    platform = (lms.get("type") or "unknown").lower()
    if platform == "brightspace":
        platform = "d2l"
    if not portal_base_url or platform == "unknown":
        return {
            "errors": _err("pull_from_agents", "NO_LMS_CONFIG",
                           f"no dispatch entry for {domain}"),
            "trace": _trace("pull_from_agents", f"no lms config for {domain}"),
        }
    try:
        async with httpx.AsyncClient(timeout=900.0) as client:
            r = await client.post(
                f"{settings.agent_service_url}/session/sync-courses",
                json={
                    "student_email": email,
                    "university_domain": domain,
                    "portal_base_url": portal_base_url,
                    "platform": platform,
                    "course_lms_id": cid,
                },
            )
            r.raise_for_status()
            data = r.json()
    except httpx.HTTPStatusError as e:
        return {
            "errors": _err("pull_from_agents", "HTTP_ERROR",
                           f"{e.response.status_code}: {e.response.text[:200]}"),
            "trace": _trace("pull_from_agents",
                            f"http error {e.response.status_code}"),
        }
    except Exception as e:
        return {
            "errors": _err("pull_from_agents", "FAILED", str(e)),
            "trace": _trace("pull_from_agents", f"failed: {e}"),
        }
    summary = {
        "courses": data.get("courses_count", 0),
        "modules": data.get("modules_count", 0),
        "assignments": data.get("assignments_count", 0),
        "resources": data.get("resources_count", 0),
        "announcements": data.get("announcements_count", 0),
        "discussions": data.get("discussions_count", 0),
        "grades": data.get("grades_count", 0),
        "syllabi": data.get("syllabi_count", 0),
        "quizzes": data.get("quizzes_count", 0),
        "calendar_events": data.get("calendar_events_count", 0),
    }
    # The agent always responds 200 with success:true even when the student's
    # LMS session has died — the failure lives in outcome.kind.  Surface it as
    # a real error instead of silently reporting an all-zero sync, so the
    # pipeline (and the UI) can tell the student to reconnect rather than show a
    # re-sync button that can never succeed.
    outcome = data.get("outcome") or {}
    kind = outcome.get("kind")
    if kind in ("session_expired", "session_invalid", "not_authenticated"):
        return {
            "agents_outcome": summary | {"session_expired": True},
            "errors": _err("pull_from_agents", "SESSION_EXPIRED",
                           "LMS session expired — student must reconnect "
                           "their account before new content can sync."),
            "trace": _trace("pull_from_agents",
                            f"LMS session expired (outcome.kind={kind})"),
        }
    return {
        "agents_outcome": summary,
        "trace": _trace("pull_from_agents",
                        f"agents returned {summary}"),
    }


async def run_content_extractor_node(state: CourseSyncState) -> dict[str, Any]:
    """Download, parse, chunk, embed, concept-extract every :LMSResource
    on this course.  The ContentExtractor already supports course_lms_id
    scoping; its internal tombstoning skips resources that haven't drifted.

    retry_failed=True: a course re-sync is explicitly the moment to retry
    materials whose last attempt failed retriably (e.g. an expired LMS
    session that has since been re-authenticated), not just brand-new ones."""
    from app.sync.content_extractor_graph import run_content_extractor
    try:
        out = await run_content_extractor(
            student_email=state["student_email"],
            course_lms_id=state["course_lms_id"],
            retry_failed=True,
        )
    except Exception as e:
        return {
            "errors": _err("content_extractor", "FAILED", str(e)),
            "trace": _trace("content_extractor", f"failed: {e}"),
        }
    summary = (out or {}).get("outcome") or {}
    return {
        "content_extractor_outcome": summary,
        "trace": _trace("content_extractor",
                        f"outcome={summary}"),
    }


async def run_projection_node(state: CourseSyncState) -> dict[str, Any]:
    """Project every LMS node on this course (course / modules / grades /
    calendar events) into :LMSChunk via the universal projection contract."""
    from app.sync.lms_projection import project_lms_nodes
    try:
        out = await project_lms_nodes(
            state["student_email"],
            course_lms_id=state["course_lms_id"],
        )
    except Exception as e:
        return {
            "errors": _err("projection", "FAILED", str(e)),
            "trace": _trace("projection", f"failed: {e}"),
        }
    return {
        "projection_outcome": out,
        "trace": _trace("projection", f"per-kind={out}"),
    }


async def run_announcement_concepts_node(state: CourseSyncState) -> dict[str, Any]:
    """Qwen-extract topical concepts from every announcement on this course."""
    from app.sync.announcement_concept_extraction import (
        extract_announcement_concepts,
    )
    try:
        out = await extract_announcement_concepts(
            state["student_email"],
            course_lms_id=state["course_lms_id"],
        )
    except Exception as e:
        return {
            "errors": _err("announcement_concepts", "FAILED", str(e)),
            "trace": _trace("announcement_concepts", f"failed: {e}"),
        }
    return {
        "announcement_concepts_outcome": out,
        "trace": _trace("announcement_concepts", f"out={out}"),
    }


async def run_resource_concepts_node(state: CourseSyncState) -> dict[str, Any]:
    """Qwen-extract topical concepts from every resource's chunks on this
    course — the defect-recovery sweep for the chunks-without-concepts case."""
    from app.sync.resource_concept_extraction import extract_resource_concepts
    try:
        out = await extract_resource_concepts(
            state["student_email"],
            course_lms_id=state["course_lms_id"],
        )
    except Exception as e:
        return {
            "errors": _err("resource_concepts", "FAILED", str(e)),
            "trace": _trace("resource_concepts", f"failed: {e}"),
        }
    return {
        "resource_concepts_outcome": out,
        "trace": _trace("resource_concepts", f"out={out}"),
    }


async def emit_complete(state: CourseSyncState) -> dict[str, Any]:
    """Write the course_sync_runs tombstone for observability."""
    try:
        from app.mongo_driver import get_db
        await get_db()["course_sync_runs"].update_one(
            {"_id": f"{state['student_email']}:{state['course_lms_id']}"},
            {"$set": {
                "student_email": state["student_email"],
                "course_lms_id": state["course_lms_id"],
                "invocation_id": state.get("invocation_id"),
                "completed_at": datetime.now(timezone.utc),
                "agents_outcome": state.get("agents_outcome"),
                "content_extractor_outcome": state.get("content_extractor_outcome"),
                "projection_outcome": state.get("projection_outcome"),
                "announcement_concepts_outcome":
                    state.get("announcement_concepts_outcome"),
                "resource_concepts_outcome":
                    state.get("resource_concepts_outcome"),
                "errors": state.get("errors") or [],
            }},
            upsert=True,
        )
    except Exception:
        logger.exception("[course-sync] tombstone write failed")
    return {"trace": _trace("emit_complete", "done")}


# ── Graph ──────────────────────────────────────────────────────────────


def build_course_sync_graph():
    """Linear pipeline — each node is a separate trace step.

    No checkpointer.  Re-running from scratch is the right semantic
    (every node is idempotent and tombstoned at the data layer); a
    checkpointer would let stale partial runs paper over real failures
    on the next invocation.
    """
    g: StateGraph = StateGraph(CourseSyncState)
    g.add_node("pull_from_agents", pull_from_agents)
    g.add_node("content_extractor", run_content_extractor_node)
    g.add_node("projection", run_projection_node)
    g.add_node("announcement_concepts", run_announcement_concepts_node)
    g.add_node("resource_concepts", run_resource_concepts_node)
    g.add_node("emit_complete", emit_complete)
    g.add_edge(START, "pull_from_agents")
    g.add_edge("pull_from_agents", "content_extractor")
    g.add_edge("content_extractor", "projection")
    g.add_edge("projection", "announcement_concepts")
    g.add_edge("announcement_concepts", "resource_concepts")
    g.add_edge("resource_concepts", "emit_complete")
    g.add_edge("emit_complete", END)
    return g.compile()


async def run_course_sync(
    student_email: str,
    course_lms_id: str,
    skip_agents_pull: bool = False,
) -> dict[str, Any]:
    invocation_id = f"{int(time.time() * 1000)}"
    graph = build_course_sync_graph()
    result = await graph.ainvoke({
        "student_email": student_email,
        "course_lms_id": course_lms_id,
        "invocation_id": invocation_id,
        "skip_agents_pull": skip_agents_pull,
        "trace": [],
        "errors": [],
    })
    logger.info(
        "[course-sync:%s:%s] done errors=%d skip_agents=%s",
        student_email, course_lms_id,
        len(result.get("errors") or []), skip_agents_pull)
    return result


async def enqueue_course_sync(
    student_email: str,
    course_lms_id: str,
    skip_agents_pull: bool = False,
) -> None:
    """BackgroundTask-friendly entry — never raises."""
    try:
        await run_course_sync(student_email, course_lms_id,
                              skip_agents_pull=skip_agents_pull)
    except Exception:
        logger.exception("[course-sync] crashed %s/%s",
                         student_email, course_lms_id)


async def enqueue_all_courses_enrichment(student_email: str,
                                         max_concurrency: int = 4) -> dict[str, Any]:
    """Fan out course_sync_graph (skip_agents_pull=True) across every
    :LMSCourse this student has.  Used by post_auth_graph after the
    global /session/sync-courses call lands — each course gets the same
    deterministic enrichment chain and a course_sync_runs tombstone,
    making the post-auth state observable at per-course granularity.

    Concurrency is gated so we don't melt vLLM with N parallel resource
    sweeps.  With a 2nd 4090, this gate could lift to 8-12 per student.
    """
    from app.neo4j_driver import get_student_graph
    graph = get_student_graph(student_email)
    rows = graph.query(
        "MATCH (c:LMSCourse {student_email: $email}) "
        "RETURN c.lms_id",
        {"email": student_email},
    ).result_set
    course_ids = [r[0] for r in rows if r and r[0]]
    if not course_ids:
        return {"courses": 0, "errors": 0}

    sem = asyncio.Semaphore(max_concurrency)
    errors = 0

    async def _one(cid: str) -> None:
        nonlocal errors
        async with sem:
            try:
                await run_course_sync(student_email, cid,
                                      skip_agents_pull=True)
            except Exception:
                errors += 1
                logger.exception("[course-sync-fanout] %s/%s failed",
                                 student_email, cid)

    await asyncio.gather(*[_one(cid) for cid in course_ids])
    return {"courses": len(course_ids), "errors": errors}
