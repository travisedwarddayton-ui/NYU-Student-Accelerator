"""Sync routes: trigger sync, check status."""

import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, HTTPException, Request

from app.store import get_student_by_email

logger = logging.getLogger(__name__)
router = APIRouter()


def get_current_student(request: Request) -> dict:
    """Get the currently logged-in student from session."""
    email = request.session.get("student_email")
    if not email:
        raise HTTPException(status_code=401, detail="Not logged in")
    student = get_student_by_email(email)
    if not student:
        raise HTTPException(status_code=401, detail="Student not found")
    return student


@router.get("/status")
async def sync_status(request: Request):
    student = get_current_student(request)
    return {
        "email": student["email"],
        "last_sync": student.get("last_sync_at"),
        "status": student.get("sync_status", "never_synced"),
    }


@router.post("/trigger")
async def trigger_sync(request: Request):
    student = get_current_student(request)
    from app.sync.run import run_sync_for_student
    await run_sync_for_student(student["email"])
    return {"status": "sync_complete"}


@router.post("/mine")
async def trigger_mining(request: Request):
    """Trigger email mining pipeline for the current student."""
    student = get_current_student(request)
    from app.mining.email_miner import run_mining_for_student
    result = await run_mining_for_student(student["email"])
    return result


@router.post("/run-gds")
async def trigger_gds(request: Request):
    """Trigger GDS algorithms for the current student."""
    student = get_current_student(request)
    from app.mining.gds_runner import run_gds_for_student
    result = run_gds_for_student(student["email"])
    return result


@router.post("/scrape-catalog")
async def scrape_catalog(request: Request):
    """Trigger NYU course catalog scrape and DAG build."""
    from app.syllabus.nyu_catalog import scrape_nyu_catalog
    from app.syllabus.dag_builder import build_prerequisite_dag
    catalog_result = await scrape_nyu_catalog()
    dag_stats = build_prerequisite_dag()
    return {"catalog": catalog_result, "dag": dag_stats}


@router.post("/extract-content")
async def trigger_extract_content(request: Request, background_tasks: BackgroundTasks,
                                  student_email: str | None = None,
                                  course_lms_id: str | None = None):
    """Spawn ContentExtractor LangGraph for the caller (or specified student).
    Downloads each :LMSResource, parses it, chunks, embeds, runs Qwen for
    concepts, writes :LMSChunk + :LMSConcept nodes back to Falkor."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.sync.content_extractor_graph import enqueue_content_extractor
    background_tasks.add_task(enqueue_content_extractor, email, course_lms_id)
    return {"queued": True, "student_email": email, "course_lms_id": course_lms_id}


@router.post("/course")
async def trigger_course_sync(request: Request, background_tasks: BackgroundTasks,
                              course_lms_id: str,
                              student_email: str | None = None):
    """Spawn course_sync_graph — the canonical, idempotent unit of LMS work.

    Pipeline (all course-scoped, all MERGE/tombstone-backed):
        agents /session/sync-courses  →  ContentExtractor
        →  projection  →  announcement concepts  →  resource concepts
        →  course_sync_runs tombstone

    Safe to call repeatedly.  Unchanged inputs yield zero LLM calls and
    zero duplicate graph writes."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    if not course_lms_id:
        raise HTTPException(400, "course_lms_id is required")
    from app.sync.course_sync_graph import enqueue_course_sync
    background_tasks.add_task(enqueue_course_sync, email, course_lms_id)
    return {"queued": True, "student_email": email,
            "course_lms_id": course_lms_id}


@router.post("/syllabus-resources")
async def trigger_syllabus_resources(request: Request,
                                     background_tasks: BackgroundTasks,
                                     student_email: str | None = None):
    """Spawn the syllabus resource pipeline for one student.

    Reads every :LMSResource flagged kind='syllabus', extracts every
    "Additional Resources" / "Required Readings" / etc. reference via
    Qwen, downloads URL references, embeds via Voyage, links the new
    :SyllabusExternalResource nodes back to their source syllabus.

    Mongo dedup makes this idempotent: same URL across many students
    is fetched + embedded once globally."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.sync.syllabus_resource_pipeline.graph import run_for_student

    async def _run():
        try:
            await run_for_student(email)
        except Exception:
            logger.exception("syllabus-resources pipeline failed for %s", email)
    background_tasks.add_task(_run)
    return {"queued": True, "student_email": email}


@router.post("/project-lms-nodes")
async def trigger_project_lms_nodes(request: Request,
                                    background_tasks: BackgroundTasks,
                                    student_email: str | None = None):
    """Project every LMS-side node (LMSCourse / LMSModule / LMSGrade /
    LMSCalendarEvent) into :LMSChunk via the universal projection
    contract.  Idempotent — only un-projected nodes get embedded.
    Runs automatically as part of post_auth_graph; this endpoint is
    for backfill / debugging."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.sync.lms_projection import project_lms_nodes

    async def _run():
        try:
            await project_lms_nodes(email)
        except Exception:
            logger.exception("lms projection sweep failed for %s", email)
    background_tasks.add_task(_run)
    return {"queued": True, "student_email": email}


@router.post("/syllabus-calendars")
async def trigger_syllabus_calendars(request: Request,
                                     background_tasks: BackgroundTasks,
                                     student_email: str | None = None):
    """Spawn the syllabus calendar pipeline for one student.

    Reads every :LMSResource flagged kind='syllabus', extracts recurring
    class meetings + dated events via Qwen, writes :SyllabusClassMeeting
    and :SyllabusEvent nodes linked to the source syllabus and the
    :LMSCourse.

    Mongo tombstone on (student, syllabus, content_hash) makes re-runs
    nearly free for unchanged syllabi."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.sync.syllabus_calendar_pipeline.graph import run_for_student

    async def _run():
        try:
            await run_for_student(email)
        except Exception:
            logger.exception("syllabus-calendars pipeline failed for %s", email)
    background_tasks.add_task(_run)
    return {"queued": True, "student_email": email}


@router.post("/study-coach")
async def trigger_study_coach(request: Request, background_tasks: BackgroundTasks,
                              student_email: str | None = None,
                              horizon_days: int = 14):
    """Spawn StudyCoach LangGraph for the caller (or specified student).
    Reads grades + concepts + upcoming assignments, persists a prioritised
    study plan to (:Student).study_plan."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.sync.study_coach_graph import enqueue_study_coach
    background_tasks.add_task(enqueue_study_coach, email, horizon_days)
    return {"queued": True, "student_email": email, "horizon_days": horizon_days}


@router.post("/detect-syllabi")
async def trigger_detect_syllabi(request: Request, background_tasks: BackgroundTasks,
                                 student_email: str | None = None,
                                 use_llm: bool = False):
    """Spawn SyllabusDetector LangGraph for the caller (or specified student).
    Heuristic cascade (title → module → filename → position [→ optional LLM])
    over every :LMSResource; persists kind='syllabus' on the winner per course.
    Unblocks /syllabus/list which would otherwise show "no syllabus detected"
    for courses whose syllabus lives under a non-obvious module name."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.sync.syllabus_detector_graph import enqueue_syllabus_detector
    background_tasks.add_task(enqueue_syllabus_detector, email, use_llm=use_llm)
    return {"queued": True, "student_email": email, "use_llm": use_llm}


@router.get("/extraction-status")
async def extraction_status(request: Request,
                            student_email: str | None = None):
    """Cheap probe — how many :LMSResource still need ContentExtractor.
    Used by the dashboard to show "X of Y materials extracted" and by
    the PostAuthSync chain to decide whether to skip the expensive sweep
    on repeat logins (one-time-sync gate)."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.neo4j_driver import get_student_graph
    g = get_student_graph(email)
    total = g.query(
        "MATCH (c:LMSCourse {student_email: $email})-[:HAS_MODULE*1..3]->(:LMSModule)"
        "-[:HAS_ITEM]->(r:LMSResource) WHERE r.url IS NOT NULL AND r.url <> \"\" "
        "RETURN count(DISTINCT r)",
        {"email": email},
    ).result_set
    done = g.query(
        "MATCH (c:LMSCourse {student_email: $email})-[:HAS_MODULE*1..3]->(:LMSModule)"
        "-[:HAS_ITEM]->(r:LMSResource) WHERE r.processed_at IS NOT NULL "
        "RETURN count(DISTINCT r)",
        {"email": email},
    ).result_set
    chunks = g.query(
        "MATCH (ch:LMSChunk) RETURN count(ch)",
        {},
    ).result_set
    concepts = g.query(
        "MATCH (k:LMSConcept {student_email: $email}) RETURN count(k)",
        {"email": email},
    ).result_set
    t = int(total[0][0]) if total and total[0] else 0
    d = int(done[0][0]) if done and done[0] else 0
    return {
        "student_email": email,
        "resources_total": t,
        "resources_extracted": d,
        "resources_pending": max(0, t - d),
        "extraction_complete": (t > 0 and d >= t),
        "chunks_total": int(chunks[0][0]) if chunks and chunks[0] else 0,
        "concepts_total": int(concepts[0][0]) if concepts and concepts[0] else 0,
    }


# ───────────────────────────────────────────────────────────────────────────
# /sync/coverage — what every LMSResource looks like through the lens of
# the ContentExtractor's extraction_status enum, plus a per-host breakdown.
# This is the canonical telemetry surface for "are we ingesting the
# whole semantic layer or just part of it?" — replaces ad-hoc audits.
# Scales to 10k students because it's a single per-student graph scan
# with bounded result size (extraction_status has ~8 possible values,
# host count is bounded by the number of CDNs the LMS links out to).
# ───────────────────────────────────────────────────────────────────────────


@router.get("/coverage")
async def sync_coverage(request: Request, student_email: str | None = None,
                        course_lms_id: str | None = None):
    """Structured coverage view for one student (or scope-filtered to one
    course). Returns:

      by_status:   { ok, fetch_failed, no_content, qwen_failed, auth_required,
                     missing_metadata, crash, pending } → count of resources
      by_host:     [{host, total, indexed, by_status: {…}}]  (top 20)
      sample_failures:  small slice of recent failures with their reason
                        and host, so an operator can spot patterns without
                        running ad-hoc Cypher

    Drives the dashboard's per-course coverage tile + the team's
    'which ingestor needs work next' triage."""
    email = student_email or request.session.get("student_email")
    if not email:
        raise HTTPException(401, "Not signed in")
    from app.neo4j_driver import get_student_graph
    g = get_student_graph(email)

    scope_filter = ""
    params: dict = {}
    if course_lms_id:
        scope_filter = (
            "MATCH (c:LMSCourse {lms_id: $course_lms_id})"
            "-[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r) WITH r WHERE "
        )
        params["course_lms_id"] = course_lms_id
    else:
        scope_filter = "MATCH (r:LMSResource) WHERE "

    # by_status (covers all LMSResource — already-indexed and not yet)
    status_rows = g.query(
        f"""
        {scope_filter} (r:LMSResource OR labels(r)[0] = "LMSResource")
        OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
        WITH r, count(ch) AS chunks
        WITH coalesce(r.extraction_status,
                      CASE WHEN chunks > 0 THEN "ok" ELSE "pending" END) AS status,
             count(r) AS n
        RETURN status, n ORDER BY n DESC
        """,
        params,
    )
    by_status = {row[0] or "pending": int(row[1] or 0) for row in status_rows.result_set}

    # by_host — bucket by URL host, then sub-bucket by status
    host_rows = g.query(
        f"""
        {scope_filter} (r:LMSResource OR labels(r)[0] = "LMSResource")
        AND r.url IS NOT NULL AND r.url <> ""
        OPTIONAL MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
        WITH r, count(ch) AS chunks,
             split(replace(replace(r.url, "https://", ""), "http://", ""), "/")[0] AS host
        WITH host,
             coalesce(r.extraction_status,
                      CASE WHEN chunks > 0 THEN "ok" ELSE "pending" END) AS status,
             count(r) AS n
        RETURN host, status, n
        """,
        params,
    )
    host_map: dict[str, dict] = {}
    for row in host_rows.result_set:
        host, status, n = row[0] or "(unknown)", row[1] or "pending", int(row[2] or 0)
        bucket = host_map.setdefault(host, {"host": host, "total": 0, "indexed": 0, "by_status": {}})
        bucket["total"] += n
        bucket["by_status"][status] = bucket["by_status"].get(status, 0) + n
        if status == "ok":
            bucket["indexed"] += n
    by_host = sorted(host_map.values(), key=lambda b: b["total"], reverse=True)[:20]

    # Recent sample of failures so an operator can pattern-match quickly.
    sample_rows = g.query(
        f"""
        {scope_filter} (r:LMSResource OR labels(r)[0] = "LMSResource")
        AND r.extraction_status IS NOT NULL
        AND r.extraction_status <> "ok"
        AND r.url IS NOT NULL AND r.url <> ""
        RETURN r.title AS title,
               r.extraction_status AS status,
               coalesce(r.process_error, "") AS reason,
               split(replace(replace(r.url, "https://", ""), "http://", ""), "/")[0] AS host
        ORDER BY r.processed_at DESC LIMIT 12
        """,
        params,
    )
    samples = [
        {"title": row[0], "status": row[1], "host": row[3],
         "reason": (row[2] or "")[:120]}
        for row in sample_rows.result_set
    ]

    total = sum(by_status.values())
    indexed = by_status.get("ok", 0)
    return {
        "student_email": email,
        "course_lms_id": course_lms_id,
        "totals": {
            "resources": total,
            "indexed": indexed,
            "pending": by_status.get("pending", 0),
            "failed": total - indexed - by_status.get("pending", 0),
            "coverage_pct": round((100.0 * indexed / total), 1) if total > 0 else 0.0,
        },
        "by_status": by_status,
        "by_host": by_host,
        "sample_failures": samples,
    }
