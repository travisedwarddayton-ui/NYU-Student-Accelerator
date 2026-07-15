"""Populi ingestion — run the current-courses LangGraph and persist the result
into the student's FalkorDB graph as :LMSCourse nodes the dashboard already reads.

Credentials for the (background) sync are resolved in this order:
  1. explicit args
  2. env  POPULI_USERNAME / POPULI_PASSWORD   (dev / single-tenant)
  3. username defaults to the email local-part
Never persisted or logged here. Longer term the password should be replaced by a
captured :PortalSession cookie so no standing secret is stored — see HANDOFF.md.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

from app.neo4j_driver import get_student_graph
from app.populi.get_current_courses_graph import run_populi_current_courses

logger = logging.getLogger(__name__)


def _resolve_credentials(email: str, username: str | None, password: str | None) -> tuple[str | None, str | None]:
    user = username or os.environ.get("POPULI_USERNAME") or (email.split("@", 1)[0] if "@" in email else None)
    pwd = password or os.environ.get("POPULI_PASSWORD")
    return user, pwd


def _portal_url(email: str) -> str:
    domain = email.split("@", 1)[-1]
    return f"https://{domain}"


def _write_courses(email: str, courses: list[dict]) -> int:
    """MERGE current courses as :LMSCourse under the student. Idempotent
    (keyed by lms_id = Populi offering id). Marks is_current so the dashboard
    can list them without depending on NYU-style term-code prefixes."""
    if not courses:
        return 0
    graph = get_student_graph(email)
    now = datetime.now(timezone.utc).isoformat()
    payload = [{
        "lms_id": c.get("offering_id"),
        "title": c.get("title"),
        "code": c.get("code"),
        "instructor": c.get("faculty"),
        "term_start": c.get("term_start"),
        "term_end": c.get("term_end"),
        "status": c.get("status"),
        "progress": c.get("progress"),
        "url": c.get("url"),
    } for c in courses if c.get("offering_id")]
    graph.query(
        """
        MATCH (s:Student {email: $email})
        UNWIND $courses AS c
        MERGE (s)-[:ENROLLED_IN]->(co:LMSCourse {lms_id: c.lms_id})
        SET co.title = c.title, co.code = c.code, co.instructor = c.instructor,
            co.term_start = c.term_start, co.term_end = c.term_end,
            co.status = c.status, co.progress = c.progress, co.url = c.url,
            co.platform = 'populi', co.is_current = true, co.updated_at = $now
        """,
        {"email": email, "courses": payload, "now": now},
    )
    return len(payload)


async def ingest_current_courses(
    email: str,
    username: str | None = None,
    password: str | None = None,
) -> dict:
    """Run the LangGraph, persist courses, return a summary dict:
    ``{status, courses:[...], written:int, error}``.
    ``status`` is one of the graph statuses (ok / mfa_required / login_failed /
    empty) or ``no_credentials``."""
    user, pwd = _resolve_credentials(email, username, password)
    if not user or not pwd:
        return {"status": "no_credentials", "courses": [], "written": 0,
                "error": "No Populi credentials available for background sync "
                         "(set POPULI_PASSWORD or capture a portal session)."}
    result = await run_populi_current_courses(
        student_email=email,
        portal_url=_portal_url(email),
        username=user,
        password=pwd,
    )
    written = 0
    if result.get("status") == "ok":
        written = _write_courses(email, result.get("courses") or [])
        logger.info("[populi] ingested %d current courses for %s", written, email)
    return {
        "status": result.get("status"),
        "courses": result.get("courses", []),
        "written": written,
        "error": result.get("error"),
    }


async def ingest_all(
    email: str,
    username: str | None = None,
    password: str | None = None,
    do_embed: bool = True,
) -> dict:
    """Full Populi sync in one session: all current courses + all files
    (+ 4096-d embed). Wraps ``populi_sync_all_langgraph``. Returns
    ``{status, course_count, files_stored, embed, error}`` or
    ``{status:'no_credentials'}``."""
    from app.populi.sync_all_graph import run_populi_sync_all

    user, pwd = _resolve_credentials(email, username, password)
    if not user or not pwd:
        return {"status": "no_credentials", "course_count": 0, "files_stored": 0,
                "error": "No Populi credentials available for background sync "
                         "(set POPULI_PASSWORD or capture a portal session)."}
    res = await run_populi_sync_all(
        student_email=email, portal_url=_portal_url(email),
        username=user, password=pwd, do_embed=do_embed,
    )
    if res.get("status") == "ok":
        logger.info("[populi] full sync for %s: %d courses, %d files, embed=%s",
                    email, res.get("course_count", 0), res.get("files_stored", 0),
                    (res.get("embed") or {}).get("status"))
    return res


def read_current_courses(email: str) -> list[dict]:
    """Read the persisted current courses back for the dashboard. Format-
    agnostic (does not depend on term-code prefixes)."""
    graph = get_student_graph(email)
    try:
        rows = graph.query(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
            WHERE coalesce(c.is_current, false) = true
            RETURN c.lms_id AS lms_id, c.code AS code, c.title AS title,
                   c.instructor AS instructor, c.term_start AS term_start,
                   c.term_end AS term_end, c.status AS status,
                   c.progress AS progress, c.url AS url,
                   coalesce(c.image_status,'') AS image_status
            ORDER BY c.title
            """,
            {"email": email},
        )
    except Exception as e:
        logger.debug("read_current_courses failed: %s", e)
        return []
    out = []
    for r in rows.result_set:
        d = dict(zip([h[1] for h in rows.header], r))
        out.append(d)
    return out
