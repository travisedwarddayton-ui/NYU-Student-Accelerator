"""populi_sync_all_langgraph
============================

One authenticated Populi session → **all** current courses **and** **all** of
each course's files, in a single LangGraph run. This is the durable fix for
"some courses have no material": the old path downloaded files only for the one
course a student clicked, so courses never opened stayed empty. Here a single
login fans out over every current course.

Graph:  login ──(mfa/failed)──▶ END
                └─ok─▶ discover_courses ─▶ capture_images ─▶ crawl_materials
                       ─▶ embed ─▶ extract_concepts ─▶ assignment_concepts ─▶ END

  discover_courses  reads Current Courses (same DOM-validated XPath as
                    ``get_current_courses_graph``) and MERGEs :LMSCourse.
  crawl_materials   for every course, opens its Files folder, extracts the
                    file rows, downloads bytes into GridFS + MERGEs
                    :LMSResource (shared ``persist_course_files``).
  embed             4096-d embeds every not-yet-embedded resource via the
                    local Qwen3-Embedding-8B endpoint — fail-closed if the
                    embedder isn't resident on the GPU (marks 'pending').

Reuses the single-course graph's nodes/helpers so there is one code path, not
a fork. Credentials are transient (never persisted or logged here).
"""
from __future__ import annotations

import logging
from typing import Optional, TypedDict
from urllib.parse import urlparse

from langgraph.graph import END, StateGraph

from app.populi.get_current_courses_graph import (
    _EXTRACT_JS as COURSES_JS,
    _cdp_endpoint,
    _login,
)
from app.populi.get_course_files_graph import (
    _EXTRACT_JS as FILES_JS,
    persist_course_files,
)
from app.populi.ingest import _write_courses

logger = logging.getLogger(__name__)


class SyncAllState(TypedDict):
    student_email: str
    portal_url: str
    status: str            # starting | logged_in | mfa_required | login_failed | ok | empty
    mfa_required: bool
    courses: list
    materials: dict        # offering_id -> {"files": [...], "stored": [...]}
    embed: dict
    concepts: dict
    do_embed: bool
    error: Optional[str]


def _base(portal_url: str) -> str:
    u = urlparse(portal_url)
    return f"{u.scheme}://{u.netloc}"


async def _discover_courses(state: SyncAllState, config) -> dict:
    page = config["configurable"]["ctx"]["page"]
    base = _base(state["portal_url"])
    await page.goto(base + "/router/user/my_course_offerings",
                    wait_until="domcontentloaded", timeout=30000)
    try:
        await page.wait_for_selector("h1", timeout=15000)
    except Exception:
        pass
    raw = await page.evaluate(COURSES_JS)
    courses = [c for c in (raw or []) if c.get("offering_id") and c.get("title")]
    written = _write_courses(state["student_email"], courses)
    logger.info("[populi sync-all] discovered %d current courses (%d written)",
                len(courses), written)
    if not courses:
        return {"courses": [], "status": "empty",
                "error": "No current courses found."}
    return {"courses": courses, "status": "logged_in"}


async def _capture_images(state: SyncAllState, config) -> dict:
    """Grab each course's Populi cover art (same session). Non-fatal."""
    from app.populi.course_images import capture_one
    ctx = config["configurable"]["ctx"]
    base = _base(state["portal_url"])
    for c in state.get("courses") or []:
        off = c.get("offering_id")
        if not off:
            continue
        try:
            await capture_one(ctx["page"], ctx["context"], base, state["student_email"], off)
        except Exception as e:
            logger.warning("[populi sync-all] image capture %s failed: %s", off, e)
    return {}


async def _crawl_materials(state: SyncAllState, config) -> dict:
    ctx = config["configurable"]["ctx"]
    page = ctx["page"]
    context = ctx["context"]
    email = state["student_email"]
    base = _base(state["portal_url"])
    materials: dict = {}
    for c in state.get("courses") or []:
        off = c.get("offering_id")
        if not off:
            continue
        try:
            await page.goto(f"{base}/router/courseofferings/{off}/folders/index",
                            wait_until="domcontentloaded", timeout=30000)
            try:
                await page.wait_for_selector("tr.js-file_row, table.data", timeout=10000)
            except Exception:
                pass
            files = await page.evaluate(FILES_JS)
            stored = await persist_course_files(context, email, off, base, files or [])
            # Lessons (weeks): professor summaries + external links — core
            # material the files page never lists (Travis, 2026-07-11).
            from app.populi.lessons import (crawl_course_assignments, crawl_course_lessons,
                                            persist_course_assignments, persist_course_lessons)
            try:
                lessons = await crawl_course_lessons(page, base, off)
                lsummary = await persist_course_lessons(context, email, off, base, lessons)
            except Exception as le:
                logger.warning("[populi sync-all] lessons for %s failed: %s", off, le)
                lsummary = {"error": str(le)[:120]}
            try:
                # YouTube readings → transcript + segments (idempotent; the
                # crawl leaves them as link-outs, this upgrades them).
                from app.populi.video_ingest import ingest_student_videos
                lsummary["videos"] = await ingest_student_videos(email, off)
            except Exception as ve:
                logger.warning("[populi sync-all] video ingest for %s failed: %s", off, ve)
            try:
                asgs = await crawl_course_assignments(page, base, off)
                lsummary["assignment_reqs"] = persist_course_assignments(email, off, asgs)
                from app.populi.lessons import (classify_assignments, distill_requirements,
                                                map_assignments_to_lessons)
                lsummary["assignment_kinds"] = await classify_assignments(email, off)
                lsummary["requirements_distilled"] = await distill_requirements(email, off)
                lsummary["assignment_map"] = len(await map_assignments_to_lessons(email, off))
            except Exception as ae:
                logger.warning("[populi sync-all] assignments for %s failed: %s", off, ae)
            materials[off] = {"files": files or [], "stored": stored, "lessons": lsummary}
            logger.info("[populi sync-all] %s (%s): %d files, %d stored, lessons=%s",
                        c.get("code"), off, len(files or []), len(stored), lsummary)
        except Exception as e:  # one bad course must not abort the rest
            logger.warning("[populi sync-all] course %s crawl failed: %s", off, e)
            materials[off] = {"files": [], "stored": [], "error": str(e)[:200]}
    return {"materials": materials, "status": "ok"}


async def _embed(state: SyncAllState, config) -> dict:
    if not state.get("do_embed", True):
        return {"embed": {"status": "skipped"}}
    from app.populi.embed_materials import embed_materials
    try:
        res = await embed_materials(state["student_email"])
    except Exception as e:
        logger.warning("[populi sync-all] embed step failed: %s", e)
        res = {"status": "error", "detail": str(e)[:200]}
    return {"embed": res}


async def _extract_concepts(state: SyncAllState, config) -> dict:
    """Build the concept layer the Coach reads (self-heals the student_email
    belt, extracts per-resource concepts, writes :LMSConcept/:Concept chain).
    Idempotent per-resource content hash — safe on every sync. Non-fatal."""
    from app.sync.populi_concept_extraction import extract_populi_concepts
    try:
        res = await extract_populi_concepts(state["student_email"])
    except Exception as e:
        logger.warning("[populi sync-all] concept step failed: %s", e)
        res = {"status": "error", "detail": str(e)[:200]}
    return {"concepts": res}


async def _assignment_concepts(state: SyncAllState, config) -> dict:
    """Link assignments into the concept layer (:LMSAssignment-[:MENTIONS]->
    :LMSConcept-[:CANONICALIZES_AS]->:Concept) so the Coach's weak-spot and
    per-concept assignment views have a relation to read. Content-hash
    idempotent — safe on every sync. Non-fatal."""
    from app.populi.assignment_concepts import extract_assignment_concepts
    try:
        res = await extract_assignment_concepts(state["student_email"])
    except Exception as e:
        logger.warning("[populi sync-all] assignment-concept step failed: %s", e)
        res = {"status": "error", "detail": str(e)[:200]}
    concepts = dict(state.get("concepts") or {})
    concepts["assignments"] = res
    return {"concepts": concepts}


async def _chunk_quality(state: SyncAllState, config) -> dict:
    """Readability sweep: stamp quality='unreadable' on OCR-soup/garbled
    chunks so retrieval never grounds in them. Idempotent (only unchecked
    chunks are scored). Non-fatal."""
    from app.populi.chunk_quality import sweep_chunk_quality
    try:
        res = await sweep_chunk_quality(state["student_email"])
    except Exception as e:
        logger.warning("[populi sync-all] chunk-quality step failed: %s", e)
        res = {"status": "error", "detail": str(e)[:200]}
    concepts = dict(state.get("concepts") or {})
    concepts["chunk_quality"] = res
    return {"concepts": concepts}


async def _belt(state: SyncAllState, config) -> dict:
    """Belt invariant: census → heal → provenance-log any node that landed
    without student_email this sync. Idempotent, non-fatal."""
    from app.schema.belt_enforcement import enforce_belt
    try:
        res = await enforce_belt(state["student_email"])
    except Exception as e:
        logger.warning("[populi sync-all] belt step failed: %s", e)
        res = {"status": "error", "detail": str(e)[:200]}
    concepts = dict(state.get("concepts") or {})
    concepts["belt"] = res
    return {"concepts": concepts}


def _route_after_login(state: SyncAllState) -> str:
    if state.get("mfa_required") or state.get("status") == "login_failed":
        return "stop"
    return "go"


def build_graph():
    g = StateGraph(SyncAllState)
    g.add_node("login", _login)
    g.add_node("discover_courses", _discover_courses)
    g.add_node("capture_images", _capture_images)
    g.add_node("crawl_materials", _crawl_materials)
    g.add_node("embed_step", _embed)
    g.add_node("extract_concepts", _extract_concepts)
    g.add_node("assignment_concepts", _assignment_concepts)
    g.add_node("chunk_quality", _chunk_quality)
    g.add_node("belt", _belt)
    g.set_entry_point("login")
    g.add_conditional_edges("login", _route_after_login, {"stop": END, "go": "discover_courses"})
    g.add_edge("discover_courses", "capture_images")
    g.add_edge("capture_images", "crawl_materials")
    g.add_edge("crawl_materials", "embed_step")
    g.add_edge("embed_step", "extract_concepts")
    g.add_edge("extract_concepts", "assignment_concepts")
    g.add_edge("assignment_concepts", "chunk_quality")
    g.add_edge("chunk_quality", "belt")
    g.add_edge("belt", END)
    return g.compile()


async def run_populi_sync_all(
    student_email: str,
    portal_url: str,
    username: str,
    password: str,
    cdp_url: Optional[str] = None,
    do_embed: bool = True,
) -> dict:
    """Log in once, ingest all current courses + all files, then embed.

    Returns ``{status, mfa_required, courses:[...], materials:{...}, embed:{...},
    error}``. Credentials are used transiently and never persisted here.
    """
    from playwright.async_api import async_playwright

    endpoint = cdp_url or _cdp_endpoint()
    ctx: dict = {"username": username, "password": password}
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(endpoint)
        context = None
        try:
            context = await browser.new_context(accept_downloads=True)
            await context.clear_cookies()
            ctx["context"] = context
            ctx["page"] = await context.new_page()
            final = await build_graph().ainvoke(
                {"student_email": student_email, "portal_url": portal_url,
                 "status": "starting", "mfa_required": False, "courses": [],
                 "materials": {}, "embed": {}, "concepts": {}, "do_embed": do_embed,
                 "error": None},
                config={"configurable": {"ctx": ctx}},
            )
            n_files = sum(len(v.get("stored") or []) for v in (final.get("materials") or {}).values())
            return {
                "status": final.get("status"),
                "mfa_required": final.get("mfa_required", False),
                "courses": final.get("courses", []),
                "course_count": len(final.get("courses") or []),
                "materials": final.get("materials", {}),
                "files_stored": n_files,
                "embed": final.get("embed", {}),
                "concepts": final.get("concepts", {}),
                "error": final.get("error"),
            }
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
