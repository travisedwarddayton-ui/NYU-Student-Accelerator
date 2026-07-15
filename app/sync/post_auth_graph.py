"""
PostAuthSync — LangGraph that runs after a student completes OAuth.

Replaces the headless-Brightspace-capture path. Triggered from
/auth/callback/google (the second leg of the chained MS → Google OAuth);
fans out in parallel to fetch profile + calendar + email + LMS data from
the relevant APIs using the OAuth tokens stored on the student doc.

State, nodes, and edges follow the design submitted in chat
(see "LangGraph design: PostAuthSync"). Each fetcher node is **tolerant
of a missing token** — returns a "skipped" trace entry instead of
failing the whole graph, so partial sync works (e.g. a student who
declines Google scopes still gets MS profile + briefing over whatever
data we did capture).

Brightspace nodes are explicit NOT_IMPLEMENTED placeholders (fail-closed
per project rules) until NYU IT confirms which D2L auth path we can
register against.
"""

from __future__ import annotations

import asyncio
import logging
import operator
import time
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, TypedDict

import httpx
from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.mongo_driver import get_mongo_client
from app.neo4j_driver import get_student_graph, initialize_student_graph
# from app.store import get_oauth_tokens  # no longer used (agentic flow)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# State
# ─────────────────────────────────────────────────────────────────────────────


class Credentials(TypedDict, total=False):
    ms: dict[str, Any] | None        # {access_token, refresh_token, expires_at}
    google: dict[str, Any] | None
    brightspace: dict[str, Any] | None


class TraceEntry(TypedDict):
    node: str
    at: float
    note: str


class ErrorEntry(TypedDict):
    node: str
    source: str
    code: str
    message: str


class Outcome(TypedDict, total=False):
    kind: Literal["ok", "partial", "failed"]
    completed_at: str
    summary: dict[str, int]


class State(TypedDict, total=False):
    # Input
    student_email: str
    university_domain: str
    invocation_id: str
    # Loaded
    credentials: Credentials
    # Outputs (each fetcher writes one)
    calendar_events: list[dict[str, Any]]
    emails: list[dict[str, Any]]
    courses: list[dict[str, Any]]
    assignments: list[dict[str, Any]]
    files: list[dict[str, Any]]
    briefing: dict[str, Any] | None
    # Observability — append reducers
    trace: Annotated[list[TraceEntry], operator.add]
    errors: Annotated[list[ErrorEntry], operator.add]
    # Terminal
    outcome: Outcome


def _trace(node: str, note: str = "") -> list[TraceEntry]:
    return [{"node": node, "at": time.time(), "note": note}]


def _err(node: str, source: str, code: str, message: str) -> list[ErrorEntry]:
    return [{"node": node, "source": source, "code": code, "message": message}]


async def _invoke_agent(state: State, *, agent: str, node: str, message: str) -> dict[str, Any]:
    """POST to the agents service /invoke and shape the response into a
    State partial. Every fetcher in this graph uses the same pattern."""
    inv = state.get("invocation_id", "unknown")
    try:
        async with httpx.AsyncClient(timeout=300.0) as client:
            r = await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "agent": agent,
                    "student_email": state["student_email"],
                    "message": message,
                    "conversation_id": f"sync-{inv}-{node}",
                },
            )
            r.raise_for_status()
            data = r.json()
        # The agent service returns {response, success, ...}. We don\'t care
        # about the content — the agent has already persisted to Falkor.
        return {
            "trace": _trace(node, f"{agent} ok ({len(str(data))} bytes)"),
        }
    except httpx.HTTPStatusError as e:
        return {
            "errors": _err(node, agent, "AGENT_HTTP", f"{e.response.status_code}: {e.response.text[:200]}"),
            "trace": _trace(node, f"{agent} http: {e.response.status_code}"),
        }
    except Exception as e:
        return {
            "errors": _err(node, agent, "AGENT_FAILED", str(e)),
            "trace": _trace(node, f"{agent} crash: {e}"),
        }



# ─────────────────────────────────────────────────────────────────────────────
# Nodes
# ─────────────────────────────────────────────────────────────────────────────


async def load_credentials(state: State) -> dict[str, Any]:
    """Verify the student has an active :PortalSession in Falkor.

    Under the agentic-not-API model, "credentials" means the portal cookies
    captured by the headless OpenClaw login in app/api/portal.py. Every
    fetcher node invokes an agent which uses session_load + browser_set_cookies
    against the same OpenClaw browser that established the session, so we
    don't need to load tokens into state — we just confirm the session exists
    before we fan out.
    """
    email = state["student_email"]
    try:
        graph = get_student_graph(email)
        rows = graph.query(
            "MATCH (ps:PortalSession {student_email: $email}) "
            "WHERE ps.status = 'active' "
            "RETURN ps.university_domain AS dom, ps.expires_at AS exp",
            {"email": email},
        ).result_set
    except Exception as e:
        return {
            "outcome": {
                "kind": "failed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "summary": {},
            },
            "errors": _err("load_credentials", "falkor", "QUERY_FAILED", str(e)),
            "trace": _trace("load_credentials", f"query failed: {e}"),
        }

    if not rows:
        return {
            "outcome": {
                "kind": "failed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "summary": {},
            },
            "errors": _err(
                "load_credentials", "session", "NO_SESSION",
                f"No active :PortalSession for {email}; student must complete portal login first.",
            ),
            "trace": _trace("load_credentials", "no portal session"),
        }
    return {
        "trace": _trace("load_credentials",
                        f"active session for {rows[0][0]} (expires {rows[0][1]})"),
    }


async def fetch_profile(state: State) -> dict[str, Any]:
    """Profile is set on (:Student) by portal_login's upsert. Nothing to fetch."""
    return {"trace": _trace("fetch_profile", "skipped — set by portal_login")}


async def fetch_calendar(state: State) -> dict[str, Any]:
    """Invoke calendar_agent — it uses OpenClaw to scrape the student's
    calendar through the portal and persist :CalendarEvent nodes."""
    return await _invoke_agent(
        state, agent="calendar_agent", node="fetch_calendar",
        message=(
            "Sync this student\'s calendar. Use session_load → browser_set_cookies "
            "→ browser_navigate to reach the calendar surface inside their portal, "
            "extract events for the next 6 months, and write them to Falkor as "
            ":CalendarEvent nodes anchored to (:Student {email}) via [:HAS_EVENT]."
        ),
    )


async def fetch_email(state: State) -> dict[str, Any]:
    """Invoke email_agent — it uses session_load + browser_set_cookies +
    outlook_scrape_inbox / browser_get_email_body / email_store to pull
    the student\'s inbox into Falkor as :EmailThread nodes."""
    return await _invoke_agent(
        state, agent="email_agent", node="fetch_email",
        message=(
            "Sync this student\'s inbox now. session_load → browser_set_cookies "
            "→ navigate to the webmail portal → extract the inbox listing, then "
            "for each row capture the full body via browser_get_email_body and "
            "persist with email_store. See the Portal Email Scraping Workflow in "
            "your system prompt."
        ),
    )


async def fetch_courses(state: State) -> dict[str, Any]:
    """Call the deterministic CourseAgent LangGraph on the agents service
    via POST /session/sync-courses.

    Looks up the student\'s LMS platform + portal URL from app.lms_config so
    this works for any university (D2L for NYU, Canvas for ASU/UT, etc.) —
    no per-school code in this node, just the dispatch table.

    After CourseAgent completes, fire-and-forget two follow-ups:
      - ContentExtractor (downloads + Qwen-processes resources)
      - StudyCoach (after a delay, so concepts have time to populate)
    """
    import asyncio as _asyncio
    from app.lms_config import lms_for_university
    from app.sync.content_extractor_graph import enqueue_content_extractor
    from app.sync.study_coach_graph import enqueue_study_coach
    from app.sync.syllabus_detector_graph import enqueue_syllabus_detector

    email = state["student_email"]
    domain = state.get("university_domain") or email.split("@", 1)[-1]
    lms = lms_for_university(domain) or {}
    portal_base_url = lms.get("url")
    platform = (lms.get("type") or "unknown").lower()
    # Normalise platform key — lms_config uses 'brightspace', agents expect 'd2l'
    if platform == "brightspace":
        platform = "d2l"

    if not portal_base_url or platform == "unknown":
        return {
            "errors": _err("fetch_courses", "no_lms_config", "NO_LMS_CONFIG",
                           f"No LMS dispatch entry for {domain} in app/lms_config.py"),
            "trace": _trace("fetch_courses", f"no LMS config for {domain}"),
        }

    inv = state.get("invocation_id", "unknown")
    try:
        async with httpx.AsyncClient(timeout=900.0) as client:
            r = await client.post(
                f"{settings.agent_service_url}/session/sync-courses",
                json={
                    "student_email": email,
                    "university_domain": domain,
                    "portal_base_url": portal_base_url,
                    "platform": platform,
                },
            )
            r.raise_for_status()
            data = r.json()
        summary = (data.get("outcome") or {}).get("summary") or data
        cc = data.get("courses_count", 0)
        ac = data.get("assignments_count", 0)
        nc = data.get("announcements_count", 0)
        gc = data.get("grades_count", 0)
        note = f"courses={cc} assignments={ac} announcements={nc} grades={gc}"
    except httpx.HTTPStatusError as e:
        return {
            "errors": _err("fetch_courses", "sync-courses", "HTTP_ERROR",
                           f"{e.response.status_code}: {e.response.text[:200]}"),
            "trace": _trace("fetch_courses", f"http error: {e.response.status_code}"),
        }
    except Exception as e:
        return {
            "errors": _err("fetch_courses", "sync-courses", "FAILED", str(e)),
            "trace": _trace("fetch_courses", f"failed: {e}"),
        }

    # Fire-and-forget follow-ups. Order matters:
    #   1. SyllabusDetector (fast, ~5s) — heuristic kind='syllabus' tagging
    #      so the dashboard syllabus tab populates immediately, before the
    #      slow extractor finishes.
    #   2. ContentExtractor (slow, can take 10+ min) — downloads + chunks +
    #      Qwen-classifies every resource.
    #   3. StudyCoach — needs :LMSConcept rows from the extractor.
    async def _detect_then_extract_then_coach():
        # 1. Fast heuristic syllabus tag so the syllabus tab populates
        #    immediately — needs no Qwen, no chunks.
        try:
            await enqueue_syllabus_detector(email, use_llm=False)
        except Exception:
            pass  # defensive; enqueue already swallows

        # 2. Per-course enrichment fan-out — THE canonical idempotent
        #    pipeline.  Each course runs course_sync_graph with
        #    skip_agents_pull=True (global pull already landed above):
        #      ContentExtractor → projection → announcement concepts →
        #      resource concepts → course_sync_runs tombstone.
        #    Bounded concurrency keeps vLLM from melting.  Per-course
        #    tombstones make the post-auth state observable at the
        #    granularity the resync button operates on.
        try:
            from app.sync.course_sync_graph import (
                enqueue_all_courses_enrichment,
            )
            await enqueue_all_courses_enrichment(email, max_concurrency=4)
        except Exception:
            logging.getLogger(__name__).exception(
                "per-course enrichment fanout failed for %s", email)

        # 3. LLM-aware syllabus detector — needs the :LMSChunks the
        #    enrichment chain just wrote.
        try:
            await enqueue_syllabus_detector(email, use_llm=True)
        except Exception:
            pass

        # 4. Whole-student sweeps that aren't yet course-scopable.
        #    Each is internally idempotent via Mongo tombstones.
        try:
            from app.sync.syllabus_resource_pipeline.graph import (
                run_for_student as _run_srp,
            )
            await _run_srp(email)
        except Exception:
            logging.getLogger(__name__).exception(
                "syllabus resource pipeline failed for %s", email)
        try:
            from app.sync.syllabus_calendar_pipeline.graph import (
                run_for_student as _run_scp,
            )
            await _run_scp(email)
        except Exception:
            logging.getLogger(__name__).exception(
                "syllabus calendar pipeline failed for %s", email)
        try:
            from app.sync.discussion_deadlines import (
                extract_discussion_deadlines,
            )
            await extract_discussion_deadlines(email)
        except Exception:
            logging.getLogger(__name__).exception(
                "discussion deadlines failed for %s", email)

        # 5. StudyCoach — needs concepts from step 2.
        await _asyncio.sleep(60)
        await enqueue_study_coach(student_email=email)

    _asyncio.create_task(_detect_then_extract_then_coach())

    return {
        "trace": _trace("fetch_courses",
                        f"CourseAgent ok ({note}); ContentExtractor + StudyCoach queued"),
    }


async def fetch_assignments(state: State) -> dict[str, Any]:
    if not state.get("courses"):
        return {"assignments": [], "trace": _trace("fetch_assignments", "skipped (no courses)")}
    return {
        "assignments": [],
        "errors": _err(
            "fetch_assignments", "brightspace", "NOT_IMPLEMENTED",
            "Depends on fetch_courses; waiting on NYU IT.",
        ),
        "trace": _trace("fetch_assignments", "skipped — Brightspace not provisioned"),
    }


async def fetch_files(state: State) -> dict[str, Any]:
    if not state.get("courses"):
        return {"files": [], "trace": _trace("fetch_files", "skipped (no courses)")}
    return {
        "files": [],
        "errors": _err(
            "fetch_files", "brightspace", "NOT_IMPLEMENTED",
            "Depends on fetch_courses; waiting on NYU IT.",
        ),
        "trace": _trace("fetch_files", "skipped — Brightspace not provisioned"),
    }


async def generate_briefing(state: State) -> dict[str, Any]:
    """Call the existing email_agent at the agents service. Lets the agent
    reason over whatever the fetchers produced (emails, calendar, courses)
    and write the briefing to (:Student).briefing.
    """
    emails = state.get("emails") or []
    if not emails:
        return {"trace": _trace("generate_briefing", "skipped (no emails)")}

    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "message": (
                        "Generate the student's daily briefing now. Use "
                        "neo4j_query / neo4j_semantic_search to read the "
                        "CalendarEvent, EmailThread, and any LMSCourse nodes "
                        "anchored to this student. Tier into urgent / "
                        "important / normal and persist as Student.briefing."
                    ),
                    "student_email": state["student_email"],
                    "agent": "email_agent",
                    "conversation_id": f"briefing-{state['invocation_id']}",
                },
            )
            r.raise_for_status()
        return {"trace": _trace("generate_briefing", "agent invoked")}
    except Exception as e:
        return {
            "errors": _err("generate_briefing", "email_agent", "AGENT_FAILED", str(e)),
            "trace": _trace("generate_briefing", f"agent error: {e}"),
        }


async def persist_briefing(state: State) -> dict[str, Any]:
    """Terminal node — stamp sync_completed_at + outcome.kind based on errors."""
    errors = state.get("errors") or []
    only_brightspace = errors and all(e["source"] == "brightspace" for e in errors)
    kind: Literal["ok", "partial", "failed"]
    if not errors:
        kind = "ok"
    elif only_brightspace:
        kind = "partial"  # expected — waiting on NYU IT
    else:
        kind = "partial"

    summary = {
        "calendar_events": len(state.get("calendar_events") or []),
        "emails": len(state.get("emails") or []),
        "courses": len(state.get("courses") or []),
        "errors": len(errors),
    }
    now = datetime.now(timezone.utc).isoformat()
    graph = get_student_graph(state["student_email"])
    graph.query(
        "MERGE (st:Student {email: $email}) "
        "SET st.sync_completed_at = $now, st.last_sync_outcome = $kind",
        {"email": state["student_email"], "now": now, "kind": kind},
    )
    return {
        "outcome": {"kind": kind, "completed_at": now, "summary": summary},
        "trace": _trace("persist_briefing", f"outcome={kind} {summary}"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Routers
# ─────────────────────────────────────────────────────────────────────────────


def after_load(state: State) -> list[str] | str:
    """Fan out in parallel after credentials are loaded. END early on failure."""
    if state.get("outcome", {}).get("kind") == "failed":
        return END
    return ["fetch_profile", "fetch_calendar", "fetch_email", "fetch_courses"]


def after_courses(state: State) -> list[str]:
    return ["fetch_assignments", "fetch_files"]


# ─────────────────────────────────────────────────────────────────────────────
# Build
# ─────────────────────────────────────────────────────────────────────────────


def build_post_auth_graph(checkpointer: AsyncMongoDBSaver | None = None):
    g = StateGraph(State)
    g.add_node("load_credentials", load_credentials)
    g.add_node("fetch_profile", fetch_profile)
    g.add_node("fetch_calendar", fetch_calendar)
    g.add_node("fetch_email", fetch_email)
    g.add_node("fetch_courses", fetch_courses)
    g.add_node("fetch_assignments", fetch_assignments)
    g.add_node("fetch_files", fetch_files)
    g.add_node("generate_briefing", generate_briefing)
    g.add_node("persist_briefing", persist_briefing)

    g.add_edge(START, "load_credentials")
    g.add_conditional_edges(
        "load_credentials",
        after_load,
        {
            "fetch_profile": "fetch_profile",
            "fetch_calendar": "fetch_calendar",
            "fetch_email": "fetch_email",
            "fetch_courses": "fetch_courses",
            END: END,
        },
    )

    # Profile, calendar, email all converge into generate_briefing.
    # fetch_courses fans into assignments + files which then converge too.
    g.add_edge("fetch_profile", "generate_briefing")
    g.add_edge("fetch_calendar", "generate_briefing")
    g.add_edge("fetch_email", "generate_briefing")
    g.add_conditional_edges(
        "fetch_courses",
        after_courses,
        {"fetch_assignments": "fetch_assignments", "fetch_files": "fetch_files"},
    )
    g.add_edge("fetch_assignments", "generate_briefing")
    g.add_edge("fetch_files", "generate_briefing")

    g.add_edge("generate_briefing", "persist_briefing")
    g.add_edge("persist_briefing", END)

    if checkpointer is not None:
        return g.compile(checkpointer=checkpointer)
    return g.compile()


# ─────────────────────────────────────────────────────────────────────────────
# Driver / public API
# ─────────────────────────────────────────────────────────────────────────────


async def run_post_auth_sync(student_email: str) -> dict[str, Any]:
    """Run the graph synchronously (within whatever event loop calls it).

    Uses MongoDB as the checkpointer so a crash mid-graph can resume on
    next invocation with the same student_email.
    """
    initialize_student_graph(student_email)  # idempotent Falkor index init

    invocation_id = f"{int(time.time() * 1000)}"
    client = get_mongo_client()
    async with AsyncMongoDBSaver.from_conn_string(
        settings.mongo_uri,
        db_name="dio",
    ) as checkpointer:
        graph = build_post_auth_graph(checkpointer)
        config = {"configurable": {"thread_id": f"sync-{student_email}-{invocation_id}"}}
        final_state = await graph.ainvoke(
            {
                "student_email": student_email,
                "university_domain": student_email.split("@", 1)[-1],
                "invocation_id": invocation_id,
                "trace": [],
                "errors": [],
            },
            config=config,
        )

    logger.info(
        "[post-auth-sync] %s outcome=%s",
        student_email,
        (final_state or {}).get("outcome"),
    )
    return final_state


async def enqueue_post_auth_sync(student_email: str) -> None:
    """Entry-point called from /auth/callback/google as a BackgroundTask.

    We catch all exceptions here so a graph crash never propagates back into
    the request handler (which has already returned a RedirectResponse).
    """
    try:
        await run_post_auth_sync(student_email)
    except Exception as e:
        logger.exception("[post-auth-sync] crashed for %s: %s", student_email, e)
