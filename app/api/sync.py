"""/api/sync — student-triggered, idempotent re-ingestion of LMS content.

This endpoint exists because the initial post-auth crawl sometimes
returns partial data: a course's announcements + grades come back but
its modules / resource items don't, leaving the graph with a course
shell and no enriched content. Re-running the same pipeline often
fills the gap (transient LMS rate-limiting, expired session retried,
etc.). The pipeline is MERGE-based throughout so re-runs are safe:
same student, same LMS state → same graph.

Pipeline (same as post_auth_graph's follow-ups):
  1. CourseAgent (TS service) /session/sync-courses
       — re-walks modules, assignments, announcements, grades, syllabus
  2. SyllabusDetector (heuristic, fast)
  3. ContentExtractor — downloads + chunks + embeds + Qwen-classifies
     resources that still have processed_at IS NULL
  4. SyllabusDetector (LLM pass, slow)
  5. StudyCoach — needs :LMSConcept rows from step 3

The endpoint returns immediately; work runs as a background task.
Idempotency tracking: each sync writes Student.last_sync_at so the
dashboard can debounce auto-triggers.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from app.auth_utils import get_session_email
from app.config import settings
from app.lms_config import lms_for_university
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)
router = APIRouter()


def _student_email(request: Request) -> str:
    email = get_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


def _lms_session_expired(graph) -> bool:
    """True if the Brightspace portal session is past its expiry (or already
    flagged dead).  A live sync only ever fails *silently* with all-zero counts
    when the session has lapsed, so the status endpoint checks the stored
    PortalSession directly — otherwise the dashboard shows a re-sync button
    that can never succeed instead of a 'reconnect' prompt."""
    try:
        res = graph.query(
            """
            MATCH (p:PortalSession)
            WHERE toLower(coalesce(p.portal_name,'')) CONTAINS 'brightspace'
               OR toLower(coalesce(p.portal_name,'')) CONTAINS 'd2l'
            RETURN p.status AS status, p.expires_at AS expires_at
            """)
    except Exception:
        return False
    rows = res.result_set or []
    if not rows:
        return False
    now = datetime.now(timezone.utc)
    for status, expires_at in rows:
        if (status or "").lower() in ("session_expired", "session_invalid",
                                      "expired", "invalid"):
            return True
        if expires_at:
            try:
                exp = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if exp <= now:
                    return True
            except (ValueError, TypeError):
                continue
    return False


async def _run_full_sync(email: str) -> None:
    """The post-auth course-graph + content-extractor + study-coach
    follow-up flow, run on demand. Logs and writes Student.last_sync_at
    when done; never raises (errors logged + persisted to Student node)."""
    from app.sync.content_extractor_graph import enqueue_content_extractor
    from app.sync.study_coach_graph import enqueue_study_coach
    from app.sync.syllabus_detector_graph import enqueue_syllabus_detector

    started_at = datetime.now(timezone.utc).isoformat()
    domain = email.split("@", 1)[-1]
    lms = lms_for_university(domain) or {}
    portal_base_url = lms.get("url")
    platform = (lms.get("type") or "unknown").lower()
    if platform == "brightspace":
        platform = "d2l"

    # ── Populi: one browser session → all courses + all files (+4096-d embed) ──
    if platform == "populi":
        from app.populi.ingest import ingest_all
        summary = {"started_at": started_at, "platform": "populi"}
        try:
            res = await ingest_all(email)
            embed = res.get("embed") or {}
            summary["sync_courses"] = {"courses": res.get("course_count", 0),
                                       "files": res.get("files_stored", 0),
                                       "embedded": embed.get("embedded", 0),
                                       "embed_status": embed.get("status"),
                                       "outcome_kind": res.get("status")}
            summary["status"] = "ok" if res.get("status") == "ok" else (res.get("status") or "failed")
            if res.get("error"):
                summary["reason"] = res["error"]
        except Exception as e:  # never raise out of a background task
            summary["status"] = "failed"
            summary["reason"] = str(e)[:300]
            logger.exception("[sync/_run_full_sync] populi ingest failed")
        # Reconcile: close browserless gaps (failed link fetches, missing
        # classification/maps) and record what remains, so every login ends
        # with a known Accelerator ⇄ Populi delta.
        try:
            from app.populi.gap import course_gaps, heal_gaps
            from app.populi.taxonomy import stamp_coverage
            summary["healed"] = await heal_gaps(email)
            gaps = course_gaps(email)
            summary["gaps_remaining"] = sum(g["gap_count"] for g in gaps)
            summary["coverage"] = stamp_coverage(email)
        except Exception:
            logger.exception("[sync/_run_full_sync] gap reconciliation failed")
        summary["finished_at"] = datetime.now(timezone.utc).isoformat()
        _persist_sync_status(email, summary)
        return

    summary: dict = {"started_at": started_at}
    try:
        if not portal_base_url or platform == "unknown":
            summary["status"] = "no_lms_config"
            summary["reason"] = f"no LMS dispatch entry for {domain}"
        else:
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
            outcome = (data.get("outcome") or {})
            outcome_kind = outcome.get("kind") or ""
            summary["sync_courses"] = {
                "courses": data.get("courses_count", 0),
                "assignments": data.get("assignments_count", 0),
                "announcements": data.get("announcements_count", 0),
                "grades": data.get("grades_count", 0),
                "outcome_kind": outcome_kind,
            }
            # Session_expired is a USER-actionable error — they need to
            # re-authenticate to Brightspace/Canvas. Stop the pipeline
            # here so we don't waste 10 minutes running content_extractor
            # against a graph that wasn't updated.
            if outcome_kind == "session_expired":
                summary["status"] = "session_expired"
                summary["reason"] = "LMS session expired — student must re-authenticate"
                summary["finished_at"] = datetime.now(timezone.utc).isoformat()
                _persist_sync_status(email, summary)
                return
            # Heuristic syllabus tag (no LLM)
            try:
                await enqueue_syllabus_detector(email, use_llm=False)
            except Exception:
                logger.exception("syllabus_detector (heuristic) failed")
            # Slow chunk + concept extraction.  retry_failed=True: a
            # student-triggered re-sync is exactly when to retry materials
            # a dead session or transient error left empty last time.
            try:
                await enqueue_content_extractor(student_email=email,
                                                retry_failed=True)
            except Exception:
                logger.exception("content_extractor failed")
            # Second syllabus pass against newly-chunked text
            try:
                await enqueue_syllabus_detector(email, use_llm=True)
            except Exception:
                logger.exception("syllabus_detector (llm) failed")
            # Study coach — needs :LMSConcept from the extractor
            try:
                await asyncio.sleep(15)
                await enqueue_study_coach(student_email=email)
            except Exception:
                logger.exception("study_coach failed")
            summary["status"] = "ok"
    except httpx.HTTPStatusError as e:
        summary["status"] = "http_error"
        summary["reason"] = f"{e.response.status_code}: {e.response.text[:200]}"
        logger.warning("[sync/_run_full_sync] http %s: %s", e.response.status_code, e.response.text[:200])
    except Exception as e:
        summary["status"] = "failed"
        summary["reason"] = str(e)[:300]
        logger.exception("[sync/_run_full_sync] failed: %s", e)

    summary["finished_at"] = datetime.now(timezone.utc).isoformat()
    _persist_sync_status(email, summary)


def _persist_sync_status(email: str, summary: dict) -> None:
    """Idempotent write of sync status to the Student node. Called from
    both the success and the session-expired short-circuit paths."""
    try:
        graph = get_student_graph(email)
        graph.query(
            """
            MERGE (s:Student {email: $email})
            SET s.last_sync_at = $now,
                s.last_sync_status = $status,
                s.last_sync_summary = $summary
            """,
            {
                "email": email,
                "now": summary["finished_at"],
                "status": summary.get("status", "unknown"),
                "summary": str(summary)[:1500],
            },
        )
    except Exception:
        logger.exception("failed to write Student.last_sync_at")


@router.get("/current-courses")
async def current_courses(request: Request):
    """Current courses persisted by the Populi ingest (or any :LMSCourse with
    is_current). Format-agnostic — does not depend on term-code prefixes, so
    the dashboard's Courses view loads regardless of LMS."""
    email = _student_email(request)
    from app.populi.ingest import read_current_courses
    courses = read_current_courses(email)
    return {"courses": courses, "count": len(courses)}


@router.get("/populi/course/{offering_id}/files")
async def populi_course_files(offering_id: str, request: Request):
    """Materials already downloaded for a course (from Falkor :LMSResource)."""
    email = _student_email(request)
    from app.populi.materials import read_course_files
    files = read_course_files(email, offering_id)
    return {"offering_id": offering_id, "files": files, "count": len(files)}


@router.get("/populi/gaps")
async def populi_gaps(request: Request):
    """Accelerator ⇄ Populi reconciliation report, per course (graph-side audit)."""
    email = _student_email(request)
    from app.populi.gap import course_gaps
    gaps = course_gaps(email)
    return {"courses": gaps, "total_gaps": sum(g["gap_count"] for g in gaps)}


@router.post("/populi/gaps/heal")
async def populi_gaps_heal(request: Request, background_tasks: BackgroundTasks):
    """Close every gap that needs no Populi session (link refetch, cached
    classification/mapping). Populi-side drift heals on the next sync."""
    email = _student_email(request)
    from app.populi.gap import heal_gaps
    background_tasks.add_task(heal_gaps, email)
    return {"ok": True, "queued": True}


@router.get("/populi/course/{offering_id}/week/{lesson_id}/keypoints")
async def week_keypoints(offering_id: str, lesson_id: str, request: Request):
    """AI bullet summary of the professor's weekly prose (cached by hash)."""
    email = _student_email(request)
    from app.populi.lessons import lesson_key_points
    return {"points": await lesson_key_points(email, offering_id, lesson_id)}


@router.post("/populi/course/{offering_id}/materials")
async def populi_sync_materials(offering_id: str, request: Request, background_tasks: BackgroundTasks):
    """Fire-and-forget: download this course's Files into GridFS + Falkor."""
    email = _student_email(request)
    from app.populi.materials import ingest_course_files
    background_tasks.add_task(ingest_course_files, email, offering_id)
    return {"ok": True, "queued": True, "offering_id": offering_id}


@router.get("/populi/file/{file_id}")
async def populi_serve_file(file_id: str, request: Request):
    """Serve a stored material in-app (never link out to Populi)."""
    from fastapi import Response
    email = _student_email(request)
    from app.populi.materials import open_material
    got = await open_material(email, file_id)
    if not got:
        raise HTTPException(404, "Material not found or not downloaded yet.")
    data, name, ctype = got
    safe = (name or "document").replace('"', "").replace("\n", " ")
    disp = "attachment" if request.query_params.get("download") else "inline"
    return Response(content=data, media_type=ctype,
                    headers={"Content-Disposition": f'{disp}; filename="{safe}"'})


@router.get("/populi/course/{offering_id}/image")
async def populi_course_image(offering_id: str, request: Request):
    """Serve a course's Populi cover art from GridFS (in-app, never linked out).
    404 when the course has no art — the UI then renders a themed fallback."""
    from fastapi import Response
    email = _student_email(request)
    from app.populi.course_images import open_course_image
    got = await open_course_image(email, offering_id)
    if not got:
        raise HTTPException(404, "No course image.")
    data, ctype = got
    return Response(content=data, media_type=ctype,
                    headers={"Cache-Control": "public, max-age=86400"})


@router.get("/populi/coverage")
async def populi_coverage(request: Request):
    """The taxonomy coverage report — what of the declared course shape we
    hold, with evidence. Pure read (no crawling, no healing)."""
    email = _student_email(request)
    from app.populi.taxonomy import course_coverage
    report = course_coverage(email)
    return {"courses": report,
            "unsatisfied_total": sum(len(c["unsatisfied"]) for c in report)}


@router.post("/populi/coverage/poll")
async def populi_coverage_poll(request: Request):
    """Ad-hoc poll (Travis: initial sync + on-demand): climb the browserless
    rungs of the evolution ladder for anything unsatisfied — heal (link
    refetch, cached classify/map/distill rebuilds) — then re-measure and
    stamp. Populi-side rungs (recrawl) belong to the next sync."""
    email = _student_email(request)
    from app.populi.gap import heal_gaps
    from app.populi.taxonomy import course_coverage, stamp_coverage
    before = course_coverage(email)
    healed = await heal_gaps(email)
    summary = stamp_coverage(email)
    after = course_coverage(email)
    return {"healed": healed, "summary": summary,
            "unsatisfied_before": sum(len(c["unsatisfied"]) for c in before),
            "unsatisfied_after": sum(len(c["unsatisfied"]) for c in after),
            "courses": after}


@router.get("/populi/course/{offering_id}/assignments")
async def populi_course_assignments(offering_id: str, request: Request):
    """List a course's assignments (Student-anchored). Each is clickable in the
    course-detail UI → the paper generator (/paper/{assignment_lms_id})."""
    email = _student_email(request)
    graph = get_student_graph(email)
    res = graph.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
              -[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        RETURN a.lms_id AS id, a.title AS title, a.due_date AS due,
               coalesce(a.points, '') AS points, coalesce(a.status, '') AS status,
               coalesce(a.description, '') AS descr
        ORDER BY coalesce(a.due_date, '9999') ASC, a.title ASC
        """,
        {"email": email, "off": offering_id})
    items = [{"id": r[0], "title": r[1] or "Assignment", "due": r[2] or "",
              "points": r[3] or "", "status": r[4] or "",
              "has_requirements": bool((r[5] or "").strip())}
             for r in res.result_set]
    return {"offering_id": offering_id, "assignments": items, "count": len(items)}


@router.get("/populi/file/{file_id}/meta")
async def populi_file_meta(file_id: str, request: Request):
    """Metadata for the document viewer's right pane (Student-anchored)."""
    email = _student_email(request)
    graph = get_student_graph(email)
    res = graph.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse)
              -[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid})
        RETURN r.name, r.content_type, r.kind, c.lms_id, c.code,
               coalesce(r.chunk_count,0), coalesce(r.embed_status,'none'), coalesce(r.embed_dim,0)
        """, {"email": email, "fid": file_id})
    if not res.result_set:
        raise HTTPException(404, "Document not found.")
    name, ctype, kind, off, code, chunks, estatus, edim = res.result_set[0]
    ctype = ctype or ""
    is_pdf = "pdf" in ctype.lower() or (name or "").lower().endswith(".pdf")
    return {"file_id": file_id, "name": name, "content_type": ctype, "kind": kind,
            "offering_id": off, "course_code": code, "is_pdf": is_pdf,
            "chunk_count": chunks, "embed_status": estatus, "embed_dim": edim}


@router.get("/populi/file/{file_id}/view")
async def populi_file_view(file_id: str, request: Request, reader: bool = False):
    """Readable render of a non-PDF document for the viewer's right pane.
    Rebuilt from the ORIGINAL bytes (docx → semantic HTML via mammoth,
    old .doc → paragraphs) so structure/formatting survive — not the
    normalized chunks. Returns {mode:'pdf'|'html'|'text', ...}.
    ?reader=1 also reflows text-bearing PDFs to HTML (mobile reader mode)."""
    email = _student_email(request)
    from app.populi.materials import render_document
    doc = await render_document(email, file_id, reader=reader)
    if not doc:
        raise HTTPException(404, "Document not found or not downloaded yet.")
    return {"file_id": file_id, **doc}


@router.post("/populi/file/{file_id}/chat")
async def populi_file_chat(file_id: str, request: Request):
    """Chat grounded strictly on ONE document (its :LMSChunk set only)."""
    email = _student_email(request)
    body = await request.json()
    question = (body.get("message") or body.get("question") or "").strip()
    if not question:
        raise HTTPException(400, "message required")
    deep = bool(body.get("deep"))
    history = body.get("history") or []
    if not isinstance(history, list):
        history = []
    from app.populi.doc_chat_graph import run_doc_chat
    return await run_doc_chat(email, file_id, question, deep=deep, history=history[-8:])


@router.get("/populi/file/{file_id}/insights")
async def populi_file_insights(file_id: str, request: Request):
    """The document's key points as clickable drill-ins (patristic-aware)."""
    email = _student_email(request)
    from app.populi.doc_chat_graph import generate_insights
    return {"insights": await generate_insights(email, file_id)}


@router.get("/populi/file/{file_id}/mindmap")
async def populi_file_mindmap(file_id: str, request: Request):
    """Concept mind map of a video's WHOLE transcript (SVG data URI).
    Warmed at ingest; lazy fallback here. mobile=1 → portrait variant."""
    email = _student_email(request)
    from app.populi.video_mindmap import video_mindmap
    mobile = request.query_params.get("mobile") == "1"
    return await video_mindmap(email, file_id, mobile=mobile)


@router.post("/populi/file/{file_id}/translate")
async def populi_file_translate(file_id: str, request: Request):
    """Bilingual reader support. {probe: text} → {lang, needed};
    {blocks: [...], lang} → {en: [...]} aligned by index (null = retry later).
    Blocks are the sheet's own rendered paragraphs, so the English interleaves
    1:1 with the original. file_id keeps the URL shape of its sibling routes."""
    _student_email(request)  # auth gate only — the translation cache is student-free
    body = await request.json()
    from app.populi.translate import MAX_BLOCKS, probe_language, translate_blocks
    if body.get("probe"):
        return await probe_language(str(body["probe"]))
    blocks = body.get("blocks") or []
    if not isinstance(blocks, list) or not blocks:
        raise HTTPException(400, "blocks required")
    if len(blocks) > MAX_BLOCKS:
        raise HTTPException(400, f"max {MAX_BLOCKS} blocks per call")
    return {"en": await translate_blocks([str(b) for b in blocks],
                                         str(body.get("lang") or ""))}


@router.post("/sync/courses")
async def trigger_sync(request: Request, background_tasks: BackgroundTasks):
    """Fire-and-forget course re-ingestion for the current student.

    Returns immediately with the started_at timestamp. Idempotent —
    the entire pipeline is MERGE-based, so re-running on the same LMS
    state produces the same graph state.

    Frontend should poll GET /api/sync/courses to observe progress.
    """
    email = _student_email(request)
    now = datetime.now(timezone.utc).isoformat()
    # Stamp 'last_sync_started_at' synchronously so a follow-up GET
    # immediately sees that a sync is in-flight (the BackgroundTasks
    # runner may not start for a moment).
    try:
        graph = get_student_graph(email)
        graph.query(
            """
            MERGE (s:Student {email: $email})
            SET s.last_sync_started_at = $now,
                s.last_sync_status = 'running'
            """,
            {"email": email, "now": now},
        )
    except Exception:
        logger.exception("failed to stamp last_sync_started_at")
    background_tasks.add_task(_run_full_sync, email)
    return {
        "ok": True,
        "queued": True,
        "started_at": now,
        "student_email": email,
    }


@router.patch("/me/name")
async def set_my_name(request: Request):
    """Idempotent self-service name setter. Until the CourseAgent's
    profile-fetch lands the real LMS name onto Student.profile_full_name,
    students whose name we couldn't resolve see their email prefix
    ('ksm6079') in the dock pill. This endpoint lets them set their own.

    Writes `s.profile_preferred_name = $name` so it slots into the same
    precedence chain `app/main.py:dashboard` uses — the LMS-supplied
    `profile_full_name` still wins if it lands later.
    """
    email = _student_email(request)
    body = await request.json()
    name = (body.get("name") or "").strip()
    if not name or len(name) > 80:
        raise HTTPException(400, "name required, ≤ 80 chars")
    try:
        graph = get_student_graph(email)
        graph.query(
            """
            MERGE (s:Student {email: $email})
            SET s.profile_preferred_name = $name,
                s.profile_preferred_name_set_at = $now
            """,
            {
                "email": email,
                "name": name,
                "now": datetime.now(timezone.utc).isoformat(),
            },
        )
    except Exception:
        logger.exception("set_my_name: graph write failed")
        raise HTTPException(500, "failed to save name")
    return {"ok": True, "name": name, "email": email}


@router.get("/sync/courses")
async def sync_status(request: Request):
    """Return the latest sync status for this student. Idempotent —
    purely reads Student node properties written by the pipeline.

    Used by the dashboard to:
      • show 'syncing…' chip while a re-ingest is running
      • debounce auto-triggers (don't fire if a sync ran in last hour)
    """
    email = _student_email(request)
    try:
        graph = get_student_graph(email)
        res = graph.query(
            """
            MATCH (s:Student {email: $email})
            RETURN s.last_sync_at, s.last_sync_started_at,
                   s.last_sync_status, s.last_sync_summary
            """,
            {"email": email},
        )
    except Exception as e:
        logger.exception("sync_status: %s", e)
        return {"student_email": email, "status": "unknown"}
    # A dead LMS session beats any cached sync status: there is no point
    # showing "last synced 2h ago" when nothing can sync until the student
    # reconnects.  Surface it so the dashboard prompts re-authentication.
    if _lms_session_expired(graph) and (
            not res.result_set or res.result_set[0][2] != "running"):
        return {"student_email": email, "status": "session_expired"}
    if not res.result_set:
        return {"student_email": email, "status": "never"}
    finished_at, started_at, status, summary = res.result_set[0]
    if status == "session_expired":
        return {"student_email": email, "status": "session_expired",
                "started_at": started_at, "finished_at": finished_at}
    return {
        "student_email": email,
        "status": status or "unknown",
        "started_at": started_at,
        "finished_at": finished_at,
        "summary": summary,
    }
