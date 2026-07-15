"""Brightspace LMS — serves course/module/assignment/resource data from Neo4j graph."""

import logging
import math
from datetime import date, datetime, timezone

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props


def _current_term_prefixes(today: date | None = None) -> set[str]:
    """Term-code prefixes considered 'active right now' for this student.

    Northeastern-style semester layout (matches NYU course-code conventions
    in the captured data):
        Aug-Dec → FA{yy}
        Jan-May → SP{yy} + J{yy}  (January term overlaps spring)
        Jun-Jul → SU{yy} + SP{yy} (summer + late-spring grace until grades close)
    """
    today = today or date.today()
    yy = today.year % 100
    m = today.month
    if 1 <= m <= 5:
        return {f"SP{yy:02d}", f"J{yy:02d}"}
    if 6 <= m <= 7:
        return {f"SU{yy:02d}", f"SP{yy:02d}"}
    return {f"FA{yy:02d}"}


def _code_in_current_term(code: str | None, prefixes: set[str]) -> bool:
    if not code:
        return False
    u = code.upper()
    return any(u.startswith(p) for p in prefixes)

logger = logging.getLogger(__name__)
router = APIRouter()


class BrightspaceConnectRequest(BaseModel):
    portal_url: str   # e.g. https://brightspace.nyu.edu
    api_token: str


@router.post("/brightspace/connect")
async def brightspace_connect(request: Request, body: BrightspaceConnectRequest):
    """Save a Brightspace API token so the agent can crawl the student's LMS."""
    student_email = _require_student(request)
    portal_url = body.portal_url.rstrip("/")
    university_domain = portal_url.split("//")[-1].split("/")[0]  # brightspace.nyu.edu
    now = datetime.now(timezone.utc).isoformat()

    graph = get_student_graph(student_email)
    graph.query("""
        MERGE (ps:PortalSession {student_email: $email, university_domain: $domain})
        SET ps.token_type    = 'bearer',
            ps.access_token  = $token,
            ps.portal_url    = $portal_url,
            ps.status        = 'active',
            ps.connected_at  = $now
        """, {"email": student_email, "domain": university_domain, "token": body.api_token, "portal_url": portal_url, "now": now})
    return {"connected": True, "university_domain": university_domain}


@router.get("/brightspace/session-status")
async def brightspace_session_status(request: Request):
    """Check whether the student has a Brightspace session saved."""
    student_email = _require_student(request)
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (ps:PortalSession {student_email: $email, status: 'active'})
        RETURN ps.portal_url AS portal_url, ps.university_domain AS domain
        LIMIT 1
        """, {"email": student_email})
    rec = first_dict(result)
    if rec:
        return {"connected": True, "portal_url": rec[0], "domain": rec[1]}
    return {"connected": False}


@router.post("/brightspace/crawl")
async def brightspace_crawl(request: Request):
    """Trigger a full crawl of the student's Brightspace courses."""
    student_email = _require_student(request)

    from app.config import settings
    try:
        async with httpx.AsyncClient(timeout=None) as client:
            await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "message": (
                        f"Crawl Brightspace for student {student_email}. "
                        "Strategy: (1) Use lms_detect to identify the LMS platform. "
                        "(2) Fetch all active courses via lms_api_fetch. "
                        "(3) For each course fetch modules, assignments, files, pages, and syllabus. "
                        "(4) Scan all content bodies for embedded resource links. "
                        "(5) Write everything to Neo4j via lms_graph_write incrementally. "
                        "Start immediately — do not wait for all courses before writing."
                    ),
                    "student_email": student_email,
                    "agent": "brightspace_agent",
                    "conversation_id": f"crawl-{student_email}",
                },
            )
    except Exception as e:
        logger.warning(f"Brightspace crawl trigger failed: {e}")

    return {"crawling": True}


def _require_student(request: Request) -> str:
    # Browser → session cookie. Tooling → X-Student-Email + X-Internal-Token
    # (single choke point in auth_utils; a bare header no longer authenticates).
    from app.auth_utils import get_session_email
    return get_session_email(request)


@router.get("/brightspace/courses")
async def get_courses(request: Request):
    student_email = _require_student(request)
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
        OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (c)-[:HAS_MODULE]->(m:LMSModule)
        WITH c,
             count(DISTINCT a) AS assignment_count,
             count(DISTINCT m) AS module_count,
             min(CASE WHEN a.due_date IS NOT NULL AND a.due_date > toString(date()) THEN a.due_date END) AS next_due
        RETURN c.lms_id AS lms_id, c.title AS title, c.code AS code,
               c.term AS term, c.instructor AS instructor, c.color AS color,
               c.lms_url AS lms_url, c.credits AS credits,
               c.description AS description,
               c.last_crawled_at AS last_crawled_at, c.crawl_status AS crawl_status,
               assignment_count, module_count, next_due
        ORDER BY c.title ASC
        """, {"email": student_email})
    courses = []
    for row in result.result_set:
        last_crawled = row[8]  # last_crawled_at
        if hasattr(last_crawled, "iso_format"):
            last_crawled = last_crawled.iso_format()
        courses.append({
            "lms_id": row[0], "title": row[1], "code": row[2],
            "term": row[3], "instructor": row[4],
            "color": row[6] or "#4A90D9", "lms_url": row[7],
            "credits": row[8], "description": row[9],
            "last_crawled_at": last_crawled,
            "crawl_status": row[10],
            "assignment_count": row[11] or 0,
            "module_count": row[12] or 0,
            "next_due": row[13],
        })
    return {"courses": courses, "count": len(courses)}


def _letter_for_pct(pct: float | None) -> str | None:
    """Map a 0–100 percentage to a US letter grade. Returns None if pct is None."""
    if pct is None:
        return None
    if pct >= 93: return "A"
    if pct >= 90: return "A-"
    if pct >= 87: return "B+"
    if pct >= 83: return "B"
    if pct >= 80: return "B-"
    if pct >= 77: return "C+"
    if pct >= 73: return "C"
    if pct >= 70: return "C-"
    if pct >= 67: return "D+"
    if pct >= 63: return "D"
    if pct >= 60: return "D-"
    return "F"


@router.get("/courses/workbench")
async def workbench_courses(request: Request):
    """Course-portal data shaped for the Workbench course view.

    Returns each enrolled course with a current cumulative grade (sum
    earned / sum possible across LMSGrade items), a derived letter, the
    next upcoming assignment title + due date, and counts. Plus a flat
    recent-activity stream from grade postings and announcements.
    """
    student_email = _require_student(request)
    graph = get_student_graph(student_email)

    # ── courses + grade roll-up + next assignment ────────────────────────────
    res = graph.query("""
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
        OPTIONAL MATCH (c)-[:HAS_GRADE]->(g:LMSGrade)
        WITH c,
             sum(coalesce(toFloat(g.points_earned), 0.0))   AS earned,
             sum(coalesce(toFloat(g.points_possible), 0.0)) AS possible,
             count(g)                                       AS grade_count
        OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.due_date IS NOT NULL AND a.due_date >= toString(date())
        WITH c, earned, possible, grade_count, a
        ORDER BY a.due_date ASC
        WITH c, earned, possible, grade_count, collect(a)[0..1] AS next_list
        OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(allA:LMSAssignment)
        WITH c, earned, possible, grade_count, next_list, count(allA) AS asg_total
        OPTIONAL MATCH (c)-[:HAS_MODULE]->(m:LMSModule)
        RETURN c.lms_id      AS lms_id,
               c.title       AS title,
               c.code        AS code,
               c.term        AS term,
               c.instructor  AS instructor,
               c.color       AS color,
               c.lms_url     AS lms_url,
               c.credits     AS credits,
               earned, possible, grade_count,
               next_list,
               asg_total,
               count(DISTINCT m) AS module_count
        ORDER BY c.title ASC
    """, {"email": student_email})

    courses = []
    for row in res.result_set:
        earned, possible, grade_count = float(row[8] or 0), float(row[9] or 0), int(row[10] or 0)
        pct = (100.0 * earned / possible) if possible > 0 else None
        # next_list is a Cypher list of node objects; FalkorDB returns them as
        # raw nested lists ([id, labels, properties, ...]). Use node_props.
        next_a = None
        nxt_raw = row[11] or []
        if nxt_raw:
            try:
                p = node_props(nxt_raw[0])
                next_a = {"title": p.get("title"), "due_date": p.get("due_date"), "lms_id": p.get("lms_id")}
            except Exception:
                next_a = None
        courses.append({
            "lms_id": row[0],
            "title": row[1],
            "code": row[2],
            "term": row[3],
            "instructor": row[4],
            "color": row[5] or "#57068C",
            "lms_url": row[6],
            "credits": row[7],
            "current_pct": round(pct, 1) if pct is not None else None,
            "current_letter": _letter_for_pct(pct),
            "grade_count": grade_count,
            "assignment_count": int(row[12] or 0),
            "module_count": int(row[13] or 0),
            "next_assignment": next_a,
        })

    # ── recent activity (grade postings + announcements) ─────────────────────
    activity: list[dict] = []
    try:
        grade_res = graph.query("""
            MATCH (c:LMSCourse)-[:HAS_GRADE]->(g:LMSGrade)
            WHERE g.last_crawled_at IS NOT NULL
            RETURN c.code, c.title, g.item_name, g.points_earned,
                   g.points_possible, g.letter_grade, g.last_crawled_at
            ORDER BY g.last_crawled_at DESC LIMIT 8
        """)
        for r in grade_res.result_set:
            code, title, item, pe, pp, letter, ts = r
            try:
                pct_one = (100.0 * float(pe) / float(pp)) if pp else None
            except Exception:
                pct_one = None
            activity.append({
                "kind": "grade",
                "course": code or title,
                "text": f"grade posted: {item or 'item'}" + (f" · {int(pe)}/{int(pp)}" if pp else ""),
                "letter": letter or _letter_for_pct(pct_one),
                "ts": str(ts) if ts else None,
            })
    except Exception as e:
        logger.debug("grade activity skipped: %s", e)

    try:
        ann_res = graph.query("""
            MATCH (c:LMSCourse)-[:HAS_ANNOUNCEMENT]->(an:LMSAnnouncement)
            WHERE an.posted_at IS NOT NULL
            RETURN c.code, c.title, an.title, an.posted_at
            ORDER BY an.posted_at DESC LIMIT 6
        """)
        for r in ann_res.result_set:
            code, title, atitle, ts = r
            activity.append({
                "kind": "announcement",
                "course": code or title,
                "text": atitle or "new announcement",
                "letter": None,
                "ts": str(ts) if ts else None,
            })
    except Exception as e:
        logger.debug("announcement activity skipped: %s", e)

    activity.sort(key=lambda a: a["ts"] or "", reverse=True)
    activity = activity[:14]

    # ── filter to current semester + sort by grade desc ──────────────────────
    show_all = request.query_params.get("term") == "all"
    prefixes = _current_term_prefixes()
    if not show_all:
        courses = [c for c in courses if _code_in_current_term(c.get("code"), prefixes)]
    # Highest grade first; courses with no grade (current_pct is None) go last.
    courses.sort(key=lambda c: (c.get("current_pct") if c.get("current_pct") is not None else -1.0),
                 reverse=True)

    return {
        "courses": courses,
        "activity": activity,
        "term": sorted(prefixes)[0] if prefixes else None,
        "term_prefixes": sorted(prefixes),
        "filtered": not show_all,
        "total_courses": len(courses),
        "total_credits": sum(c.get("credits") or 0 for c in courses),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Course detail for the workbench course-detail modal — every captured material
# (modules, resources, assignments, announcements, discussions, grades) plus
# stats for the "chat with this course" entry point.
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/courses/{lms_id}/detail")
async def workbench_course_detail(lms_id: str, request: Request):
    """Course-detail payload via the CourseIntelligence LangGraph.

    Idempotent: keyed by (student_email, lms_id) — re-opening the same
    course returns the same composed payload via Mongo checkpointing.
    Read-only against the student's FalkorDB graph.

    The procedural composer is parked at
    /api/courses/{lms_id}/detail/_legacy for rollback.
    """
    student_email = _require_student(request)
    from app.courses.course_intelligence_graph import run_course_graph
    payload = await run_course_graph(student_email, lms_id)
    if payload is None:
        raise HTTPException(404, "Course not found or not enrolled")
    return payload


@router.get("/courses/{lms_id}/detail/_legacy")
async def workbench_course_detail_legacy(lms_id: str, request: Request):
    """LEGACY procedural composer — kept ONLY as one-step rollback.
    Same response shape as /detail. Don't call from the dashboard."""
    student_email = _require_student(request)
    graph = get_student_graph(student_email)

    cr = graph.query(
        """
        MATCH (s:Student {email: $e})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $lid})
        RETURN c.lms_id, c.title, c.code, c.term, c.instructor, c.color,
               c.lms_url, c.credits, c.description
        """,
        {"e": student_email, "lid": lms_id},
    )
    if not cr.result_set:
        raise HTTPException(404, "Course not found or not enrolled")
    r = cr.result_set[0]
    course = {
        "lms_id": r[0], "title": r[1], "code": r[2], "term": r[3],
        "instructor": r[4], "color": r[5] or "#57068C",
        "lms_url": r[6], "credits": r[7], "description": r[8],
    }

    # Modules with items (resources + assignments via HAS_ITEM).
    # The two label-shapes use different ID properties — LMSResource has
    # resource_id ("d2l:503010:topic:12247309") and LMSAssignment has
    # lms_id ("gb:536899:1686925" or just a numeric id). We emit a unified
    # `id` so the UI never has to branch on label to construct a URL.
    mod_res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_MODULE]->(m:LMSModule)
        OPTIONAL MATCH (m)-[:HAS_ITEM]->(item)
            WHERE item:LMSResource OR item:LMSAssignment
        OPTIONAL MATCH (item)-[:HAS_CHUNK]->(ch:LMSChunk)
        WITH m, item, count(ch) AS chunks_via_rel
        ORDER BY coalesce(item.position, 9999), coalesce(item.resource_id, item.lms_id)
        WITH m, collect({
            kind: labels(item)[0],
            id: coalesce(item.resource_id, item.lms_id),
            title: coalesce(item.title, item.name),
            due_date: item.due_date,
            html_url: item.html_url,
            url: item.url,
            material_kind: item.material_kind,
            resource_type: item.resource_type,
            points: item.points,
            chunk_count: chunks_via_rel
        }) AS items
        RETURN m.lms_id, m.title, m.position, items
        ORDER BY coalesce(m.position, 9999) ASC, m.title ASC
        """,
        {"lid": lms_id},
    )
    modules = []
    for row in mod_res.result_set:
        items = [it for it in (row[3] or []) if it and it.get("kind") and it.get("id")]
        # Keep lms_id alias for legacy callers (course-detail JS reads both).
        for it in items:
            it["lms_id"] = it["id"]
        modules.append({
            "lms_id": row[0], "title": row[1] or "(untitled module)",
            "position": row[2] or 0, "items": items, "item_count": len(items),
        })

    # Standalone assignments not attached to any module (safety net)
    sa_res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        WHERE NOT (a)<-[:HAS_ITEM]-(:LMSModule)
        RETURN a.lms_id, a.title, a.due_date, a.html_url, a.points
        ORDER BY a.due_date DESC
        """,
        {"lid": lms_id},
    )
    standalone_assignments = [
        {"kind": "LMSAssignment", "id": x[0], "lms_id": x[0], "title": x[1],
         "due_date": x[2], "html_url": x[3], "points": x[4]}
        for x in sa_res.result_set
    ]

    ann_res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_ANNOUNCEMENT]->(an:LMSAnnouncement)
        RETURN an.lms_id, an.title, an.posted_at, an.body_html, an.body_plain
        ORDER BY an.posted_at DESC LIMIT 50
        """,
        {"lid": lms_id},
    )
    announcements = [
        {"lms_id": x[0], "title": x[1] or "(announcement)",
         "posted_at": str(x[2]) if x[2] else None,
         "body_html": x[3], "body_plain": x[4]}
        for x in ann_res.result_set
    ]

    disc_res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_DISCUSSION]->(d:LMSDiscussion)
        RETURN d.lms_id, d.title, d.posted_at, d.html_url
        ORDER BY d.posted_at DESC LIMIT 50
        """,
        {"lid": lms_id},
    )
    discussions = [
        {"lms_id": x[0], "title": x[1], "posted_at": str(x[2]) if x[2] else None,
         "html_url": x[3]}
        for x in disc_res.result_set
    ]

    gr_res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_GRADE]->(g:LMSGrade)
        RETURN g.item_name, g.points_earned, g.points_possible, g.letter_grade,
               g.last_crawled_at
        ORDER BY g.last_crawled_at DESC
        """,
        {"lid": lms_id},
    )
    grades = [
        {"item": x[0], "earned": x[1], "possible": x[2], "letter": x[3],
         "ts": str(x[4]) if x[4] else None}
        for x in gr_res.result_set
    ]

    # Counts for header pills
    def _scalar(q):
        try: return int(graph.query(q, {"lid": lms_id}).result_set[0][0] or 0)
        except Exception: return 0
    chunk_count = _scalar(
        "MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_MODULE]->(:LMSModule)-[:HAS_ITEM]->"
        "(r:LMSResource)-[:HAS_CHUNK]->(ch:LMSChunk) RETURN count(DISTINCT ch)"
    )
    concept_count = _scalar(
        "MATCH (c:LMSCourse {lms_id: $lid}) "
        "MATCH (c)-[:HAS_MODULE|HAS_ASSIGNMENT*1..3]->()-[:MENTIONS]->(k:LMSConcept) "
        "RETURN count(DISTINCT k)"
    )

    # ── intelligence: doors + trail + footnote sources ──────────────────────
    # Doors are the 4 highest-priority concepts to surface as "open this idea"
    # prompts. We score each concept by:
    #   • mention_count                (graph signal — how dense in the materials)
    #   • distinct resources mentioning it (breadth — appears in many sources)
    #   • recency of last_seen_at      (currency — recently touched)
    # Top 12 form (doors[:4], trail[4:12]).
    intelligence = {"doors": [], "trail": [], "footnote": {}}
    try:
        c_res = graph.query(
            """
            MATCH (k:LMSConcept) WHERE k.course_lms_id = $lid
            OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
            WITH k, count(DISTINCT r) AS resource_breadth
            RETURN k.name AS name,
                   k.description AS description,
                   coalesce(k.mention_count, 0) AS mention_count,
                   resource_breadth,
                   k.last_seen_at AS last_seen_at
            ORDER BY (coalesce(k.mention_count, 0) + resource_breadth) DESC,
                     k.last_seen_at DESC
            LIMIT 12
            """,
            {"lid": lms_id},
        )
        # Resolve "now"/"weak" cohort: a concept is "now" if mentioned in a
        # resource updated in the trailing 14 days. "weak" if it appears in
        # many sources without a high single-source mention_count (broad but
        # shallow → student likely keeps brushing past it).
        from datetime import datetime, timedelta, timezone
        recent_cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()

        concepts_ranked = []
        for row in c_res.result_set:
            name, desc, mc, breadth, last_seen = row
            ls = str(last_seen) if last_seen else ""
            is_recent = bool(ls and ls > recent_cutoff)
            concepts_ranked.append({
                "name": name or "(unnamed concept)",
                "description": (desc or "").strip(),
                "mention_count": int(mc or 0),
                "resource_breadth": int(breadth or 0),
                "last_seen_at": ls or None,
                "is_recent": is_recent,
            })

        # Pick state for the top 4
        doors = []
        for i, k in enumerate(concepts_ranked[:4]):
            score = k["mention_count"] + k["resource_breadth"]
            if k["resource_breadth"] >= 3 and k["mention_count"] <= 2:
                state = "weak"
                why = f"appears in {k['resource_breadth']} of your sources"
            elif k["is_recent"]:
                state = "now"
                why = "in your most recent materials"
            elif score >= 3:
                state = ""  # default — solid pillar
                why = f"mentioned {score} time{'s' if score != 1 else ''} in this course"
            else:
                state = ""
                why = "from your course materials"
            doors.append({
                "name": k["name"],
                "frame": k["description"] or "Open this idea — the coach has every source that mentions it.",
                "why": why,
                "state": state,
            })

        intelligence["doors"] = doors
        intelligence["trail"] = [
            {"name": k["name"], "context": _trail_chip_context(k["mention_count"], k["resource_breadth"])}
            for k in concepts_ranked[4:12]
        ]
    except Exception as e:
        logger.debug("intelligence skipped for %s: %s", lms_id, e)

    # Footnote: tell the student exactly what the coach can see for this course.
    src_counts: dict = {}
    try:
        for kind, count in graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_MODULE]->(:LMSModule)-[:HAS_ITEM]->(r:LMSResource)
            RETURN coalesce(r.material_kind, '(other)') AS kind, count(DISTINCT r) AS n
            """,
            {"lid": lms_id},
        ).result_set:
            src_counts[kind or "other"] = int(count or 0)
    except Exception:
        pass
    intelligence["footnote"] = {
        "by_kind": src_counts,
        "graded_items": len(grades),
        "modules": len(modules),
        "chunks": chunk_count,
        "concepts": concept_count,
    }

    return {
        "course": course,
        "modules": modules,
        "standalone_assignments": standalone_assignments,
        "announcements": announcements,
        "discussions": discussions,
        "grades": grades,
        "chunk_count": chunk_count,
        "concept_count": concept_count,
        "module_count": len(modules),
        "resource_count": sum(1 for m in modules for it in m["items"] if it["kind"] == "LMSResource"),
        "assignment_count": sum(1 for m in modules for it in m["items"] if it["kind"] == "LMSAssignment") + len(standalone_assignments),
        "intelligence": intelligence,
    }


def _trail_chip_context(mc: int, breadth: int) -> str:
    """Short 'where you saw it' hint for the trail chips."""
    if breadth >= 3:
        return f"{breadth} sources"
    if mc >= 2:
        return f"mentioned {mc}×"
    return "indexed"


class CourseChatRequest(BaseModel):
    question: str
    history: list[dict] | None = None
    top_k: int = 8


@router.post("/courses/{lms_id}/chat")
async def workbench_course_chat(lms_id: str, body: CourseChatRequest, request: Request):
    """RAG-grounded chat for a whole course: cosine-search every LMSChunk
    in the course's resources, take top-K, send to Qwen for synthesis.

    Uses the local 384-dim MiniLM embedder (matches chunk embedding dim).
    Returns {answer, citations[], context_used}.
    """
    from app.graph.embedder import embed_text

    student_email = _require_student(request)
    question = (body.question or "").strip()
    if not question:
        raise HTTPException(400, "Empty question")
    graph = get_student_graph(student_email)

    course_row = graph.query(
        "MATCH (c:LMSCourse {lms_id: $lid}) RETURN c.title, c.code",
        {"lid": lms_id},
    ).result_set
    if not course_row:
        raise HTTPException(404, "Course not found")
    title, code = course_row[0]

    # Adaptive course-tutor graph: maintains a persistent learner model,
    # surfaces grounded facts, and names what to work on.  Enabled for any
    # course with enough indexed substance (chunks + concepts); thinner
    # courses keep the flat RAG path below.
    from app.learning.course_tutor_graph import tutor_ready, run_learning_turn
    if tutor_ready(student_email, lms_id):
        try:
            res = await run_learning_turn(
                email=student_email, course_lms_id=lms_id,
                course_title=title, message=question, history=body.history)
            cites = [
                {"chunk_id": c.get("chunk_id"),
                 "title": c.get("material_title"),
                 "url": None,
                 "preview": c.get("preview"),
                 "score": c.get("score")}
                for c in (res.get("citations") or [])
            ]
            return {
                "answer": res.get("reply") or "",
                "citations": cites,
                "context_used": len(cites),
                "course": {"title": title, "code": code},
                # extra structured signals from the tutor graph
                "facts": res.get("facts") or [],
                "focus_areas": res.get("focus_areas") or [],
                "learner": res.get("learner") or {},
            }
        except Exception:
            logger.exception("tutor graph failed; falling back to flat RAG")
            # fall through to the standard RAG path below

    from app.chat.retrieval_query import compose_retrieval_query
    qvec = embed_text(compose_retrieval_query(question, body.history))

    chunks_res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_MODULE]->(:LMSModule)
             -[:HAS_ITEM]->(r:LMSResource)-[:HAS_CHUNK]->(ch:LMSChunk)
        WHERE ch.embedding IS NOT NULL
        RETURN ch.id, ch.text, ch.embedding, r.title, r.lms_id, r.html_url
        """,
        {"lid": lms_id},
    )
    candidates = [
        {"id": x[0], "text": x[1] or "", "embedding": x[2] or [],
         "title": x[3], "resource_id": x[4], "url": x[5]}
        for x in chunks_res.result_set
    ]

    # ── Side-loaded context: every signal we have for this course, even
    # if zero chunks. Surfaces announcements / grades / assignments /
    # calendar events so a course like ACE-UE 110 (no chunked content,
    # only 5 announcements) can still answer "what did the professor
    # post about ending paragraphs?". Otherwise the chat dead-ends on
    # chunk-only retrieval and the student gets an empty-state reply
    # while the graph in fact has rich data.
    aux_blocks: list[str] = []
    try:
        a_rows = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_ANNOUNCEMENT]->(an:LMSAnnouncement)
            RETURN an.title, an.body, an.posted_at
            ORDER BY an.posted_at DESC LIMIT 5
            """,
            {"lid": lms_id},
        ).result_set
        if a_rows:
            lines = []
            for t, b, d in a_rows:
                body_snip = ((b or "").replace("\n", " ").strip())[:400]
                lines.append(f"- ({d or '?'}) {t or '(untitled)'}"
                             + (f": {body_snip}" if body_snip else ""))
            aux_blocks.append("[Announcements from the professor]\n" + "\n".join(lines))
    except Exception:
        pass
    try:
        g_rows = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_GRADE]->(g:LMSGrade)
            WHERE g.points_possible IS NOT NULL
            RETURN g.item_name, g.points_earned, g.points_possible, g.letter_grade
            ORDER BY g.last_crawled_at DESC LIMIT 8
            """,
            {"lid": lms_id},
        ).result_set
        if g_rows:
            lines = []
            for item, pe, pp, letter in g_rows:
                try:
                    pct = f"{round(100.0 * float(pe) / float(pp), 1)}%" if pp else "—"
                except Exception:
                    pct = "—"
                lines.append(f"- {item or '(item)'}: {pe}/{pp} ({pct})"
                             + (f" [{letter}]" if letter else ""))
            aux_blocks.append("[Recent graded work]\n" + "\n".join(lines))
    except Exception:
        pass
    try:
        as_rows = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $lid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            RETURN a.title, a.due_date
            ORDER BY a.due_date ASC LIMIT 8
            """,
            {"lid": lms_id},
        ).result_set
        if as_rows:
            lines = [f"- {t or '(assignment)'} (due {d or 'no date'})"
                     for t, d in as_rows]
            aux_blocks.append("[Assignments]\n" + "\n".join(lines))
    except Exception:
        pass

    aux_context = "\n\n".join(aux_blocks)

    if not candidates and not aux_blocks:
        from app.chat.fallback_synthesis import synthesize_fallback_answer
        # Re-derive whatever counters we have so the synthesizer can
        # name them concretely.  Each query is guarded — same idempotency
        # contract as the upstream aux_blocks pulls.
        email = _student_email(request)
        ann_n = grade_n = upcoming_n = 0
        try:
            g_ = get_student_graph(email)  # module-level import (see top of file)
            r1 = g_.query(
                "MATCH (c:LMSCourse {lms_id:$cid})"
                "-[:HAS_ANNOUNCEMENT]->(a) RETURN count(a)",
                {"cid": lms_id}).result_set
            ann_n = int((r1 and r1[0] and r1[0][0]) or 0)
            r2 = g_.query(
                "MATCH (c:LMSCourse {lms_id:$cid})-[:HAS_GRADE]->(g)"
                " RETURN count(g)",
                {"cid": lms_id}).result_set
            grade_n = int((r2 and r2[0] and r2[0][0]) or 0)
            r3 = g_.query(
                "MATCH (c:LMSCourse {lms_id:$cid})"
                "-[:HAS_ASSIGNMENT]->(a) WHERE a.due_date IS NOT NULL"
                " RETURN count(a)",
                {"cid": lms_id}).result_set
            upcoming_n = int((r3 and r3[0] and r3[0][0]) or 0)
        except Exception:
            pass
        synth = await synthesize_fallback_answer(
            student_email=email, surface="course", question=question,
            signals={
                "chunks_count": 0,
                "announcements_count": ann_n,
                "grades_count": grade_n,
                "upcoming_count": upcoming_n,
                "course_title": title, "course_code": code,
                "all_zero": (ann_n + grade_n + upcoming_n) == 0,
            },
        )
        return {
            "answer": synth or "",
            "citations": [],
            "context_used": 0,
            "course": {"title": title, "code": code},
        }

    def cos(a, b):
        if not a or not b or len(a) != len(b):
            return 0.0
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
        return dot / (na * nb) if na and nb else 0.0

    if candidates:
        scored = [{**c, "score": cos(qvec, c["embedding"])} for c in candidates]
        scored.sort(key=lambda x: x["score"], reverse=True)
        top = scored[: body.top_k]
    else:
        top = []  # no chunked materials — answer purely from aux signals

    chunk_context = "\n\n".join(
        f"[Source: {c['title'] or 'resource'}]\n{c['text'][:1800]}"
        for c in top if c["text"]
    )
    # Merge chunk + aux context — Qwen sees ALL signals the graph has.
    context = "\n\n".join(s for s in [chunk_context, aux_context] if s)

    # Generate answer via Qwen (local vLLM)
    try:
        from app.qwen import chat_json, QwenError
    except Exception as e:
        raise HTTPException(503, f"Qwen client unavailable: {e}")

    system = (
        "/no_think\n"
        "You are a study coach grounded in the data of one college "
        "course. The retrieved context below may include reading/"
        "lecture passages, professor announcements, graded items, and "
        "assignment due dates — use ALL of them. Answer the student's "
        "question using ONLY this context.\n\n"
        "FORMATTING (critical for readability):\n"
        "- Break the answer into 2-4 short paragraphs separated by a "
        "  blank line.  No paragraph longer than ~3 sentences.\n"
        "- Lead with the direct answer, then ground it in the context, "
        "  then end with a concrete next step.\n"
        "- Use a markdown bullet list when enumerating 3+ items.\n"
        "- Use **bold** sparingly for the 1-2 phrases that matter most.\n"
        "- Use \\n\\n (literal blank lines in the JSON string) between "
        "  paragraphs.\n\n"
        "Be concrete; cite the "
        "specific announcement / passage / item you drew from. If the "
        "context truly doesn't cover the question, say so plainly and "
        "suggest what to look up next. "
        "Output ONLY a JSON object: {\"answer\": \"...\"}. No reasoning, "
        "no preamble, no code fences."
    )
    user_payload = (
        f"Course: {title} ({code})\n\n"
        f"Retrieved context:\n---\n{context}\n---\n\n"
        f"Student question: {question}\n\n"
        "Reply with: {\"answer\": \"...\"}"
    )
    messages = [{"role": "system", "content": system}]
    for h in (body.history or [])[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_payload})

    try:
        result = await chat_json(messages, max_tokens=700)
        answer = (result.get("answer") or "(empty)").strip()
    except QwenError as e:
        raise HTTPException(503, f"Qwen error: {e}")
    except Exception as e:
        logger.exception("course chat generation failed")
        raise HTTPException(500, f"Generation failed: {e}")

    return {
        "answer": answer,
        "citations": [
            {"chunk_id": c["id"], "title": c["title"], "url": c.get("url"),
             "preview": (c["text"] or "")[:240], "score": round(c["score"], 4)}
            for c in top
        ],
        # context_used counts ALL signals Qwen had access to: chunks + aux
        # blocks (announcements / grades / assignments). The dashboard uses
        # this to decide whether the reply is "grounded" (eligible for the
        # contextual chart strip in its bubble).
        "context_used": len(top) + len(aux_blocks),
        "course": {"title": title, "code": code},
    }


@router.get("/brightspace/course/{lms_id}")
async def get_course_detail(lms_id: str, request: Request):
    """Return everything the LangGraph chain has captured for one course:
      - course meta (incl SyllabusDetector tag if any)
      - per-module item list (resources via the CORRECT HAS_ITEM rel)
      - standalone assignments
      - announcements / discussions / grades / calendar events
      - syllabus card (the LMSResource SyllabusDetector chose)
      - extraction state per resource (chunk_count, processed_at)
      - rollup counts so the UI can render header pills
    The dashboard's drill-down panel consumes this in one round-trip.
    """
    student_email = _require_student(request)
    graph = get_student_graph(student_email)
    r = graph.query("""
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $lms_id})
        RETURN c.lms_id AS lms_id, c.title AS title, c.code AS code,
               c.term AS term, c.instructor AS instructor,
               c.color AS color, c.lms_url AS lms_url, c.credits AS credits
        """, {"email": student_email, "lms_id": lms_id}).result_set
    if not r:
        raise HTTPException(404, "Course not found")
    r0 = r[0]
    course = {"lms_id": r0[0], "title": r0[1], "code": r0[2],
              "term": r0[3], "instructor": r0[4],
              "color": r0[5] or "#4A90D9", "lms_url": r0[6],
              "credits": r0[7]}

    # Per-module roll-up. Writers (agents/src/course-graph/_persist.ts):
    #   (c:LMSCourse)-[:HAS_MODULE]->(m:LMSModule)-[:HAS_ITEM]->(:LMSResource)
    #   (c:LMSCourse)-[:HAS_MODULE]->(m:LMSModule)-[:HAS_ITEM]->(:LMSAssignment)
    # Resources count their chunks so the UI can show extraction progress.
    mod_result = graph.query("""
        MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_MODULE]->(m:LMSModule)
        OPTIONAL MATCH (m)-[:HAS_ITEM]->(a:LMSAssignment)
        OPTIONAL MATCH (a)-[:MENTIONS]->(k:LMSConcept)
        WITH m, a, count(DISTINCT k) AS a_concept_count
        ORDER BY a.due_date ASC
        WITH m, collect(
            CASE WHEN a IS NOT NULL THEN {
                lms_id: a.lms_id, title: a.title, due_date: a.due_date,
                points: a.points, html_url: a.html_url, description: a.description,
                has_summary: (a.summary IS NOT NULL AND a.summary <> ''),
                synthesized: coalesce(a.synthesized, false),
                processed_at: a.processed_at,
                submission_score: a.submission_score,
                submission_workflow: a.submission_workflow,
                completed_at: a.completed_at,
                concept_count: a_concept_count
            } END
        ) AS assignments
        OPTIONAL MATCH (m)-[:HAS_ITEM]->(res:LMSResource)
        OPTIONAL MATCH (res)-[:HAS_CHUNK]->(ch:LMSChunk)
        WITH m, assignments, res, count(DISTINCT ch) AS chunk_count
        ORDER BY res.title ASC
        WITH m, assignments, collect(
            CASE WHEN res IS NOT NULL THEN {
                resource_id: res.resource_id,
                title: res.title,
                resource_type: res.resource_type,
                url: res.url,
                material_kind: coalesce(res.material_kind, res.kind),
                detection_method: res.detection_method,
                detection_confidence: res.detection_confidence,
                processed_at: res.processed_at,
                process_error: res.process_error,
                chunk_count: chunk_count
            } END
        ) AS resources
        RETURN m.lms_id AS lms_id, m.title AS title, m.position AS position,
               m.state AS state, m.unlock_date AS unlock_date,
               [a IN assignments WHERE a IS NOT NULL] AS assignments,
               [r IN resources WHERE r IS NOT NULL] AS resources
        ORDER BY m.position ASC
        """, {"lms_id": lms_id})
    modules = []
    for row in mod_result.result_set:
        modules.append({
            "lms_id": row[0], "title": row[1], "position": row[2],
            "state": row[3], "unlock_date": row[4],
            "assignments": row[5],
            "resources": row[6],
        })

    # Standalone assignments — those hung directly off the course, not under
    # any module. (NYU D2L: nearly all assignments are standalone via
    # HAS_ASSIGNMENT; some Canvas/D2L courses nest them via HAS_ITEM.)
    standalone_result = graph.query("""
        MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (m:LMSModule)-[:HAS_ITEM]->(a)
        WITH a, count(DISTINCT m) AS module_count
        WHERE module_count = 0
        OPTIONAL MATCH (a)-[:MENTIONS]->(k:LMSConcept)
        WITH a, count(DISTINCT k) AS concept_count
        RETURN a.lms_id AS lms_id, a.title AS title,
               a.due_date AS due_date, a.points AS points,
               a.html_url AS html_url, a.description AS description,
               (a.summary IS NOT NULL AND a.summary <> '') AS has_summary,
               coalesce(a.synthesized, false) AS synthesized,
               a.processed_at AS processed_at,
               a.submission_score AS submission_score,
               a.submission_workflow AS submission_workflow,
               a.completed_at AS completed_at,
               concept_count
        ORDER BY a.due_date ASC
        """, {"lms_id": lms_id})
    standalone = []
    for row in standalone_result.result_set:
        standalone.append({
            "lms_id": row[0], "title": row[1],
            "due_date": row[2], "points": row[3], "html_url": row[4], "description": row[5],
            "has_summary": row[6],
            "synthesized": row[7],
            "processed_at": row[8],
            "submission_score": row[9],
            "submission_workflow": row[10],
            "completed_at": row[11],
            "concept_count": row[12],
        })

    ann_r = graph.query(
        "MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_ANNOUNCEMENT]->(a:LMSAnnouncement) "
        "RETURN a.lms_id AS lms_id, a.title AS title, a.body AS body, "
        "       a.posted_at AS posted_at, a.author AS author "
        "ORDER BY a.posted_at DESC",
        {"lms_id": lms_id},
    )
    announcements = [
        {"lms_id": r[0], "title": r[1], "body": r[2], "posted_at": r[3], "author": r[4]}
        for r in ann_r.result_set
    ]

    disc_r = graph.query(
        "MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_DISCUSSION]->(d:LMSDiscussion) "
        "RETURN d.lms_id AS lms_id, d.title AS title, d.body AS body, "
        "       d.posted_at AS posted_at, d.reply_count AS reply_count "
        "ORDER BY d.posted_at DESC",
        {"lms_id": lms_id},
    )
    discussions = [
        {"lms_id": r[0], "title": r[1], "body": r[2], "posted_at": r[3], "reply_count": r[4]}
        for r in disc_r.result_set
    ]

    grade_r = graph.query(
        "MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_GRADE]->(g:LMSGrade) "
        "RETURN g.lms_id AS lms_id, g.item_name AS item_name, "
        "       g.points_earned AS points_earned, g.points_possible AS points_possible, "
        "       g.letter_grade AS letter_grade, g.weighted_pct AS weighted_pct "
        "ORDER BY g.item_name ASC",
        {"lms_id": lms_id},
    )
    grades = [
        {"lms_id": r[0], "item_name": r[1], "points_earned": r[2],
         "points_possible": r[3], "letter_grade": r[4], "weighted_pct": r[5]}
        for r in grade_r.result_set
    ]

    cal_r = graph.query(
        "MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_CALENDAR_EVENT]->(ev:LMSCalendarEvent) "
        "RETURN ev.lms_id AS lms_id, ev.title AS title, ev.start AS start, "
        "       ev.end AS end, ev.location AS location, ev.description AS description "
        "ORDER BY ev.start ASC",
        {"lms_id": lms_id},
    )
    calendar_events = [
        {"lms_id": r[0], "title": r[1], "start": r[2], "end": r[3],
         "location": r[4], "description": r[5]}
        for r in cal_r.result_set
    ]

    # Quizzes — modules sometimes carry LMSQuiz via HAS_ITEM; the
    # CourseAgent doesn't currently write any HAS_QUIZ edges. Look in
    # both places for forward-compat.
    quiz_r = graph.query(
        "MATCH (c:LMSCourse {lms_id: $lms_id}) "
        "OPTIONAL MATCH (c)-[:HAS_QUIZ]->(q1:LMSQuiz) "
        "OPTIONAL MATCH (c)-[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(q2:LMSQuiz) "
        "WITH collect(DISTINCT q1) + collect(DISTINCT q2) AS qs "
        "UNWIND qs AS q "
        "WITH DISTINCT q WHERE q IS NOT NULL "
        "RETURN q.lms_id AS lms_id, q.title AS title, q.due_date AS due_date, "
        "       q.start_date AS start_date, q.attempts_allowed AS attempts_allowed, "
        "       q.time_limit_min AS time_limit_min, q.points_possible AS points_possible "
        "ORDER BY q.due_date ASC",
        {"lms_id": lms_id},
    )
    quizzes = [
        {"lms_id": r[0], "title": r[1], "due_date": r[2], "start_date": r[3],
         "attempts_allowed": r[4], "time_limit_min": r[5], "points_possible": r[6]}
        for r in quiz_r.result_set
    ]

    # Syllabus card — first :LMSResource tagged kind='syllabus' (set by
    # SyllabusDetector). Includes its chunk count so the UI knows whether
    # /api/syllabus/{id}/text will return extracted text or fall back to
    # inline-PDF render.
    syl_r = graph.query(
        """
        MATCH (c:LMSCourse {lms_id: $lms_id})-[:HAS_MODULE*1..3]->(:LMSModule)
              -[:HAS_ITEM]->(res:LMSResource)
        WHERE toLower(coalesce(res.material_kind, res.kind, '')) = 'syllabus'
           OR toLower(coalesce(res.title, '')) CONTAINS 'syllabus'
        OPTIONAL MATCH (res)-[:HAS_CHUNK]->(ch:LMSChunk)
        RETURN coalesce(res.resource_id, res.id) AS resource_id,
               res.title AS title, res.url AS url,
               coalesce(res.resource_type, res.type) AS file_type,
               res.detection_method AS detection_method,
               res.detection_confidence AS detection_confidence,
               count(ch) AS chunk_count
        ORDER BY coalesce(res.detection_confidence, 0) DESC
        LIMIT 1
        """,
        {"lms_id": lms_id},
    )
    syllabus = None
    if syl_r.result_set:
        sr = syl_r.result_set[0]
        syllabus = {
            "resource_id": sr[0], "title": sr[1], "url": sr[2],
            "file_type": sr[3],
            "detection_method": sr[4], "detection_confidence": sr[5],
            "chunk_count": int(sr[6] or 0),
        }

    counts = {
        "modules": len(modules),
        "assignments": len(standalone) + sum(len(m.get("assignments", [])) for m in modules),
        "resources": sum(len(m.get("resources", [])) for m in modules),
        "announcements": len(announcements),
        "discussions": len(discussions),
        "grades": len(grades),
        "calendar_events": len(calendar_events),
        "quizzes": len(quizzes),
        "has_syllabus": syllabus is not None,
        "chunks": sum(r.get("chunk_count", 0) for m in modules for r in m.get("resources", [])),
    }

    return {
        "course": course,
        "modules": modules,
        "standalone_assignments": standalone,
        "announcements": announcements,
        "discussions": discussions,
        "grades": grades,
        "calendar_events": calendar_events,
        "quizzes": quizzes,
        "syllabus": syllabus,
        "counts": counts,
    }

@router.get("/brightspace/assignment/{lms_id}/resources")
async def get_assignment_resources(lms_id: str, request: Request):
    student_email = _require_student(request)
    graph = get_student_graph(student_email)
    a = graph.query("""
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id: $lms_id})
        RETURN a.title AS title, a.description AS description,
               a.due_date AS due_date, a.points AS points, a.html_url AS html_url
        LIMIT 1
        """, {"email": student_email, "lms_id": lms_id}).result_set[0]
    if not a:
        raise HTTPException(404, "Assignment not found")
    assignment = {"title": a[0], "description": a[1],
                  "due_date": a[2], "points": a[3], "html_url": a[4]}

    res_result = graph.query("""
        MATCH (a:LMSAssignment {lms_id: $lms_id})-[:HAS_RESOURCE]->(r:LMSResource)
        RETURN r.lms_id AS lms_id, r.title AS title, r.type AS type,
               r.url AS url, r.content AS content,
               r.file_size AS file_size, r.mime_type AS mime_type
        ORDER BY r.type ASC, r.title ASC
        """, {"lms_id": lms_id})
    resources = []
    for row in res_result.result_set:
        resources.append({
            "lms_id": row[0], "title": row[1], "type": row[2],
            "url": row[3], "content": row[4],
            "file_size": row[5], "mime_type": row[6],
        })

    return {"assignment": assignment, "resources": resources}


@router.get("/brightspace/crawl-status")
async def get_crawl_status(request: Request):
    student_email = _require_student(request)
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (s:Student {email: $email})
        OPTIONAL MATCH (s)-[:ENROLLED_IN]->(c:LMSCourse)
        OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (a)-[:HAS_RESOURCE]->(r:LMSResource)
        RETURN count(DISTINCT c) AS courses,
               count(DISTINCT a) AS assignments,
               count(DISTINCT r) AS resources
        """, {"email": student_email})
    rec = first_dict(result)
    counts = {
        "courses": rec[0] if rec else 0,
        "assignments": rec[1] if rec else 0,
        "resources": rec[2] if rec else 0,
    }
    return {"crawl_status": counts, "has_data": counts["courses"] > 0}
