"""populi_get_course_files_langgraph
==================================

Download a Populi course's **Files** into Mongo (GridFS) + FalkorDB
(:LMSResource), driving the authenticated browser session.

Layout confirmed live (2026-07-07, COMP I 10735095):
  Files page:  /router/courseofferings/{offering_id}/folders/index
  File rows:   <tr class="… js-file_row"> … <a class="remote js-show_file_viewer"
                  href="…/files/{fileId}/show">FILENAME.ext</a>  (+ Kind/Size/Date tds)
  Download:    /router/files/{fileId}/download   → 302 → signed S3 → bytes

XPath (file links):
  //tr[contains(@class,"js-file_row")]//a[contains(@class,"js-show_file_viewer")
       and contains(@href,"/files/")]

Graph:  login ──(mfa/failed)──▶ END
                └─ok─▶ open_files ─▶ extract ─▶ download_store ─▶ END

Stored:
  Mongo  GridFS bucket ``populi_materials``  — file bytes + metadata
  Falkor (:LMSCourse {lms_id})-[:HAS_RESOURCE]->(:LMSResource {lms_id=fileId,
          name, kind, size, content_type, bytes, mongo_id, url, lesson_id})
Idempotent: a resource that already has ``mongo_id`` is not re-downloaded.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, TypedDict
from urllib.parse import urlparse

from langgraph.graph import END, StateGraph
from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.mongo_driver import get_db
from app.neo4j_driver import get_student_graph
from app.populi.get_current_courses_graph import _cdp_endpoint  # shared CDP resolver

logger = logging.getLogger(__name__)

FILES_XPATH = (
    '//tr[contains(@class,"js-file_row")]//a['
    'contains(@class,"js-show_file_viewer") and contains(@href,"/files/")]'
)

_EXTRACT_JS = r"""
() => {
  const rows = document.querySelectorAll('tr.js-file_row, tr.js-item_row');
  const out = [];
  const seen = {};
  rows.forEach(tr => {
    // A file row has TWO /files/ anchors: an empty-text icon link and the
    // named filename link — pick the one that actually has text.
    const anchors = Array.prototype.slice.call(tr.querySelectorAll('a[href*="/files/"]'));
    if (!anchors.length) return;
    const a = anchors.find(x => (x.textContent || '').trim()) || anchors[0];
    const name = (a.textContent || '').trim();
    if (!name) return;
    const href = a.getAttribute('href') || '';
    const fm = href.match(/\/files\/(\d+)/);
    const lm = href.match(/\/lessons\/(\d+)/);
    if (!fm || seen[fm[1]]) return;
    seen[fm[1]] = 1;
    const txt = (tr.innerText || '').replace(/\s+/g, ' ').trim();
    const size = (txt.match(/([\d.]+\s?(?:KB|MB|GB|bytes))/i) || [])[1] || null;
    const kind = (txt.match(/(Word Document|PDF Document|Excel Spreadsheet|PowerPoint Presentation|Image|Text File|Video|Audio|[A-Z][A-Za-z]+ Document)/) || [])[1] || null;
    out.push({ name, file_id: fm[1], lesson_id: lm ? lm[1] : null, kind, size });
  });
  return out;
}
"""


class FilesState(TypedDict):
    student_email: str
    offering_id: str
    portal_url: str
    status: str            # starting | logged_in | mfa_required | login_failed | files_open | extracted | stored | empty
    mfa_required: bool
    files: list
    stored: list
    error: Optional[str]


async def _login(state: FilesState, config) -> dict:
    ctx = config["configurable"]["ctx"]
    page = ctx["page"]
    await page.goto(state["portal_url"], wait_until="domcontentloaded", timeout=30000)
    await page.wait_for_selector("#username-field", timeout=15000)
    await page.fill("#username-field", ctx["username"])
    await page.fill("#password-field", ctx["password"])
    await page.click("#loginForm button[type=submit], #loginForm input[type=submit]")
    try:
        await page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    st = await page.evaluate(
        """() => {
            const otp = document.querySelector('#multifactor_auth_otp');
            return { otpVisible: !!(otp && otp.offsetParent !== null),
                     onLogin: /\\/router\\/logins\\/login/.test(location.href) || !!document.querySelector('#loginForm') };
        }"""
    )
    if st["otpVisible"] and st["onLogin"]:
        return {"status": "mfa_required", "mfa_required": True,
                "error": "Populi requested a security device code (MFA)."}
    if st["onLogin"]:
        return {"status": "login_failed", "error": "Login did not complete."}
    return {"status": "logged_in"}


async def _open_files(state: FilesState, config) -> dict:
    page = config["configurable"]["ctx"]["page"]
    base = f"{urlparse(state['portal_url']).scheme}://{urlparse(state['portal_url']).netloc}"
    await page.goto(f"{base}/router/courseofferings/{state['offering_id']}/folders/index",
                    wait_until="domcontentloaded", timeout=30000)
    try:
        await page.wait_for_selector("tr.js-file_row, table.data", timeout=15000)
    except Exception:
        pass
    return {"status": "files_open"}


async def _extract(state: FilesState, config) -> dict:
    page = config["configurable"]["ctx"]["page"]
    files = await page.evaluate(_EXTRACT_JS)
    return {"files": files or [], "status": "extracted"}


async def persist_course_files(context, email: str, offering_id: str,
                               base: str, files: list) -> list:
    """Download + store a course's file rows into GridFS + Falkor.

    Reusable by both the single-course graph node and the all-courses
    orchestrator (``sync_all_graph``). Idempotent: a resource that already
    carries ``mongo_id`` is not re-downloaded. Returns the ``stored`` list.
    """
    graph = get_student_graph(email)
    bucket = AsyncIOMotorGridFSBucket(get_db(), bucket_name="populi_materials")
    now = datetime.now(timezone.utc).isoformat()
    stored = []
    for f in files or []:
        fid = f.get("file_id")
        if not fid:
            continue
        # 1) MERGE the resource node (metadata) — idempotent on file id.
        graph.query(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $off})
            MERGE (c)-[:HAS_RESOURCE]->(r:LMSResource {lms_id: $fid})
            SET r.name = $name, r.kind = $kind, r.size = $size, r.lesson_id = $lesson,
                r.populi_file_id = $fid, r.url = $url, r.platform = 'populi', r.updated_at = $now
            """,
            {"email": email, "off": offering_id, "fid": fid, "name": f.get("name"),
             "kind": f.get("kind"), "size": f.get("size"), "lesson": f.get("lesson_id"),
             "url": f"{base}/router/files/{fid}/download", "now": now},
        )
        # 2) Skip download if we already have the bytes (idempotent).
        ex = graph.query("MATCH (r:LMSResource {lms_id: $fid}) RETURN r.mongo_id", {"fid": fid})
        if ex.result_set and ex.result_set[0][0]:
            stored.append({**f, "mongo_id": ex.result_set[0][0], "skipped": True})
            continue
        # 3) Download the bytes through the authenticated session.
        try:
            resp = await context.request.get(f"{base}/router/files/{fid}/download")
            if resp.status != 200:
                logger.warning("[populi files] %s download HTTP %s", fid, resp.status)
                continue
            data = await resp.body()
            ctype = resp.headers.get("content-type")
        except Exception as e:
            logger.warning("[populi files] download %s failed: %s", fid, e)
            continue
        # 4) Store bytes in GridFS, link mongo_id on the resource.
        grid_id = await bucket.upload_from_stream(
            f.get("name") or f"file-{fid}", data,
            metadata={"student_email": email, "offering_id": offering_id, "file_id": fid,
                      "filename": f.get("name"), "content_type": ctype, "source": "populi"},
        )
        graph.query(
            "MATCH (r:LMSResource {lms_id: $fid}) SET r.mongo_id = $mid, r.content_type = $ct, r.bytes = $b",
            {"fid": fid, "mid": str(grid_id), "ct": ctype, "b": len(data)},
        )
        stored.append({**f, "mongo_id": str(grid_id), "bytes": len(data), "content_type": ctype})
        logger.info("[populi files] stored %s (%s, %d bytes)", f.get("name"), fid, len(data))
    return stored


async def _download_store(state: FilesState, config) -> dict:
    ctx = config["configurable"]["ctx"]
    base = f"{urlparse(state['portal_url']).scheme}://{urlparse(state['portal_url']).netloc}"
    stored = await persist_course_files(
        ctx["context"], state["student_email"], state["offering_id"],
        base, state.get("files") or [],
    )
    status = "empty" if not (state.get("files")) else "stored"
    return {"stored": stored, "status": status}


async def _lessons(state: FilesState, config) -> dict:
    """Crawl the course's Lessons (weeks): professor summaries + LINKS —
    core material the files page never shows (Travis, 2026-07-11)."""
    ctx = config["configurable"]["ctx"]
    base = f"{urlparse(state['portal_url']).scheme}://{urlparse(state['portal_url']).netloc}"
    from app.populi.lessons import (crawl_course_assignments, crawl_course_lessons,
                                    persist_course_assignments, persist_course_lessons)
    try:
        lessons = await crawl_course_lessons(ctx["page"], base, state["offering_id"])
        summary = await persist_course_lessons(
            ctx["context"], state["student_email"], state["offering_id"], base, lessons)
        logger.info("[populi lessons] %s: %s", state["offering_id"], summary)
    except Exception as e:
        logger.warning("[populi lessons] crawl failed for %s: %s",
                       state["offering_id"], e)
    try:
        asgs = await crawl_course_assignments(ctx["page"], base, state["offering_id"])
        n = persist_course_assignments(state["student_email"], state["offering_id"], asgs)
        from app.populi.lessons import (classify_assignments, distill_requirements,
                                        map_assignments_to_lessons)
        k = await classify_assignments(state["student_email"], state["offering_id"])
        await distill_requirements(state["student_email"], state["offering_id"])
        m = await map_assignments_to_lessons(state["student_email"], state["offering_id"])
        logger.info("[populi assignments] %s: %d requirements captured, %d classified, "
                    "%d mapped to lessons", state["offering_id"], n, k, len(m))
    except Exception as e:
        logger.warning("[populi assignments] crawl failed for %s: %s",
                       state["offering_id"], e)
    return {}


def _route_after_login(state: FilesState) -> str:
    if state.get("mfa_required") or state.get("status") == "login_failed":
        return "stop"
    return "go"


def build_graph():
    g = StateGraph(FilesState)
    g.add_node("login", _login)
    g.add_node("open_files", _open_files)
    g.add_node("extract", _extract)
    g.add_node("download_store", _download_store)
    g.add_node("lessons", _lessons)
    g.set_entry_point("login")
    g.add_conditional_edges("login", _route_after_login, {"stop": END, "go": "open_files"})
    g.add_edge("open_files", "extract")
    g.add_edge("extract", "download_store")
    g.add_edge("download_store", "lessons")
    g.add_edge("lessons", END)
    return g.compile()


async def run_populi_course_files(
    student_email: str,
    offering_id: str,
    portal_url: str,
    username: str,
    password: str,
    cdp_url: Optional[str] = None,
) -> dict:
    """Log in, download the course's Files into GridFS + Falkor, return summary."""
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
                {"student_email": student_email, "offering_id": offering_id,
                 "portal_url": portal_url, "status": "starting", "mfa_required": False,
                 "files": [], "stored": [], "error": None},
                config={"configurable": {"ctx": ctx}},
            )
            return {"status": final.get("status"), "mfa_required": final.get("mfa_required", False),
                    "files": final.get("files", []), "stored": final.get("stored", []),
                    "error": final.get("error")}
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
