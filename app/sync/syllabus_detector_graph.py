"""
SyllabusDetector — LangGraph that identifies which :LMSResource is the
syllabus for each course, when the resource title alone isn't a
giveaway. Replaces the brittle title-only filter in /syllabus/list,
which left every course showing "no syllabus detected" even when
syllabi were sitting in plain sight under modules named "Course
Information" or "SYLLABUS & CLASS CONTRACT".

Topology — per-course Send fan-out, each course runs its own cascade:

    START → load_courses → (Send per LMSCourse → score_course) → emit_complete → END

Inside score_course, signals are evaluated in this order (cheap → costly).
The FIRST signal to fire above its confidence threshold wins; the
remainder are short-circuited:

    H1  resource_title       contains "syllabus"                 conf 0.95
    H2  parent_module_title  contains "syllabus" / "course info" /
                              "start here" / "welcome" /
                              "class contract" / "course overview"  conf 0.80
    H3  resource_filename    matches syllabus|outline|course-info  conf 0.75
    H4  first item in first module (positional)                    conf 0.50
    H5  Qwen LLM classifies top-K chunked candidates (only if
        ContentExtractor has produced :LMSChunk for them)          conf 0.70+

The winner is persisted by SETting on the existing :LMSResource:

    SET r.kind = 'syllabus',
        r.material_kind = 'syllabus',   ← matches material_extractor schema
        r.detection_method = 'title' | 'module' | 'filename' | 'position' | 'llm',
        r.detection_confidence = <float>,
        r.detected_at = <iso8601>

This unblocks /syllabus/list and the dashboard syllabus tab, and gives
the StudyCoach a reliable syllabus signal per course.
"""

from __future__ import annotations

import logging
import operator
import re
import time
from datetime import datetime, timezone
from typing import Annotated, Any, TypedDict

from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
from langgraph.constants import Send
from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


# ─── State ───────────────────────────────────────────────────────────────


class CourseSig(TypedDict):
    lms_id: str
    title: str
    code: str | None


class Detection(TypedDict):
    course_lms_id: str
    course_title: str
    resource_id: str
    resource_title: str
    method: str          # title | module | filename | position | llm
    confidence: float
    reason: str


class TraceEntry(TypedDict):
    node: str
    at: float
    note: str


class State(TypedDict, total=False):
    student_email: str
    invocation_id: str
    use_llm: bool        # default False; set True for paid pass
    courses: list[CourseSig]
    detected: Annotated[list[Detection], operator.add]
    skipped: Annotated[list[dict[str, Any]], operator.add]
    trace: Annotated[list[TraceEntry], operator.add]
    errors: Annotated[list[dict[str, Any]], operator.add]
    outcome: dict[str, Any]


def _trace(node: str, note: str = "") -> list[TraceEntry]:
    return [{"node": node, "at": time.time(), "note": note}]


# ─── Signal helpers ──────────────────────────────────────────────────────

_SYL_TOKENS = ("syllabus", "syllabi", "syllabus.pdf")
_MODULE_TOKENS = (
    "syllabus", "syllabi",
    "course info", "course information", "course overview",
    "start here", "welcome",
    "class contract",          # NYU MPAVP-UG 1152 uses "SYLLABUS & CLASS CONTRACT"
    "course documents",
    "first day", "day one",
)
_FILENAME_PATTERNS = (
    re.compile(r"syllab", re.I),
    re.compile(r"course[-_ ]?info", re.I),
    re.compile(r"course[-_ ]?outline", re.I),
    re.compile(r"course[-_ ]?overview", re.I),
)


def _title_signal(title: str | None) -> tuple[float, str] | None:
    if not title:
        return None
    t = title.lower()
    for tok in _SYL_TOKENS:
        if tok in t:
            return (0.95, f"resource title contains {tok!r}")
    return None


def _module_signal(module_title: str | None) -> tuple[float, str] | None:
    if not module_title:
        return None
    m = module_title.lower()
    for tok in _MODULE_TOKENS:
        if tok in m:
            return (0.80, f"parent module {module_title!r} matches {tok!r}")
    return None


def _filename_signal(url: str | None) -> tuple[float, str] | None:
    if not url:
        return None
    # strip query string; take last path segment
    base = url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    for pat in _FILENAME_PATTERNS:
        if pat.search(base):
            return (0.75, f"filename {base!r} matches /{pat.pattern}/")
    return None


_MEDIA_TITLE_RE = re.compile(r"\b(video|audio|recording|podcast|mp3|mp4|youtube|vimeo)\b", re.I)
_MEDIA_URL_RE  = re.compile(r"\.(mp4|mov|avi|mkv|mp3|wav|m4a|webm)(\?|$)", re.I)


def _is_documenty(resource_type: str | None, url: str | None, title: str | None = None) -> bool:
    """PDFs / Office / Google Docs — types a syllabus is realistically stored as.
    Rejects obvious media items even when resource_type='file', because
    Brightspace stores embedded videos as type='file' too."""
    if title and _MEDIA_TITLE_RE.search(title):
        return False
    if url and _MEDIA_URL_RE.search(url):
        return False
    if (resource_type or "").lower() == "file":
        return True
    if not url:
        return False
    u = url.lower()
    return (
        u.endswith(".pdf") or u.endswith(".docx") or u.endswith(".doc")
        or "docs.google.com/document" in u
    )


# ─── Nodes ───────────────────────────────────────────────────────────────


async def load_courses(state: State) -> dict[str, Any]:
    """Enumerate every LMSCourse for this student."""
    g = get_student_graph(state["student_email"])
    r = g.query(
        """
        MATCH (c:LMSCourse {student_email: $email})
        RETURN c.lms_id AS lms_id, c.title AS title, c.code AS code
        ORDER BY c.title
        """,
        {"email": state["student_email"]},
    )
    courses: list[CourseSig] = []
    for row in r.result_set:
        lms_id, title, code = row
        if not lms_id:
            continue
        courses.append({"lms_id": str(lms_id), "title": title or "(untitled)", "code": code})
    return {
        "courses": courses,
        "trace": _trace("load_courses", f"{len(courses)} courses to score"),
    }


def _fetch_candidates(student_email: str, course_lms_id: str) -> list[dict[str, Any]]:
    """All resources for this course paired with their parent-module title
    and position (1-indexed). One row per resource."""
    g = get_student_graph(student_email)
    r = g.query(
        """
        MATCH (c:LMSCourse {lms_id: $cid, student_email: $email})
        OPTIONAL MATCH (c)-[:HAS_MODULE*1..3]->(m:LMSModule)-[:HAS_ITEM]->(res:LMSResource)
        WITH c, m, res
        WHERE res IS NOT NULL
        RETURN res.resource_id  AS resource_id,
               coalesce(res.title, '(untitled)') AS res_title,
               res.url           AS url,
               res.resource_type AS rtype,
               coalesce(res.kind, res.material_kind, '') AS kind,
               coalesce(m.title, '') AS module_title,
               coalesce(m.position, 999) AS module_position
        """,
        {"email": student_email, "cid": course_lms_id},
    )
    out: list[dict[str, Any]] = []
    for row in r.result_set:
        rid, rtitle, url, rtype, kind, mtitle, mpos = row
        if not rid:
            continue
        out.append({
            "resource_id": str(rid),
            "title": rtitle, "url": url,
            "resource_type": rtype, "kind": kind,
            "module_title": mtitle,
            "module_position": int(mpos) if isinstance(mpos, (int, float)) else 999,
        })
    return out


def _has_chunks(student_email: str, resource_id: str) -> bool:
    g = get_student_graph(student_email)
    r = g.query(
        """
        MATCH (res:LMSResource {resource_id: $rid})-[:HAS_CHUNK]->(ch:LMSChunk)
        RETURN count(ch) AS n
        """,
        {"rid": resource_id},
    )
    if not r.result_set:
        return False
    n = r.result_set[0][0]
    return bool(n and int(n) > 0)


def _load_resource_text(student_email: str, resource_id: str, max_chars: int = 6000) -> str:
    g = get_student_graph(student_email)
    r = g.query(
        """
        MATCH (res:LMSResource {resource_id: $rid})-[:HAS_CHUNK]->(ch:LMSChunk)
        RETURN ch.text AS text, coalesce(ch.position, 0) AS pos
        ORDER BY pos ASC
        LIMIT 8
        """,
        {"rid": resource_id},
    )
    parts: list[str] = []
    for row in r.result_set:
        t = row[0]
        if t:
            parts.append(str(t))
    text = "\n\n".join(parts)
    return text[:max_chars]


async def _llm_classify_syllabus(*, course_title: str, resource_title: str, content: str) -> tuple[float, str]:
    """Returns (confidence_0_to_1, reason)."""
    from app.qwen import chat_json, QwenError

    system = (
        "/no_think You are a precise academic content classifier. "
        "Respond with ONLY a single JSON object with the keys: "
        "is_syllabus (boolean), confidence (float 0..1), reason (one short sentence). "
        "A syllabus contains course meta-data: instructor + contact, course schedule by week, "
        "grading rubric, learning objectives, required readings, attendance policy. "
        "It is NOT a lecture-slide deck, an assignment brief, a single reading, or an exam."
    )
    user = (
        f"Course: {course_title}\n"
        f"Resource title: {resource_title}\n\n"
        f"Excerpt (first chunks):\n---\n{content}\n---\n\n"
        f"Respond with ONLY the JSON object."
    )
    try:
        resp = await chat_json(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=200,
            temperature=0.0,
        )
    except QwenError as e:
        return (0.0, f"llm error: {e}")
    is_syl = bool(resp.get("is_syllabus"))
    conf = float(resp.get("confidence") or 0.0)
    reason = str(resp.get("reason") or "")[:200]
    if not is_syl:
        return (0.0, f"llm said not syllabus: {reason}")
    return (max(0.0, min(1.0, conf)), f"llm: {reason}")


async def score_course(state: State) -> dict[str, Any]:
    """Per-course cascade.  Picks the single best syllabus candidate (if
    one beats the confidence floor), persists kind='syllabus' on it."""
    course = state["_course"]  # injected by Send
    email = state["student_email"]
    use_llm = bool(state.get("use_llm"))

    try:
        candidates = _fetch_candidates(email, course["lms_id"])
    except Exception as e:
        logger.exception("[syllabus-detector] candidate fetch failed for %s", course["lms_id"])
        return {
            "errors": [{"course": course["lms_id"], "where": "fetch_candidates", "error": str(e)[:300]}],
            "trace": _trace("score_course", f"course={course['lms_id']}: fetch failed"),
        }

    if not candidates:
        return {
            "skipped": [{"course_lms_id": course["lms_id"], "reason": "no resources"}],
            "trace": _trace("score_course", f"course={course['lms_id']}: no resources"),
        }

    # Filter to only document-typed candidates for the heuristic + llm
    # cascade.  Non-document links (videos, external sites) are not
    # plausible syllabi.
    docs = [c for c in candidates if _is_documenty(c.get("resource_type"), c.get("url"), c.get("title"))]

    best: tuple[float, str, str, dict[str, Any]] | None = None  # (conf, method, reason, candidate)

    def _consider(cand: dict[str, Any], conf: float, method: str, reason: str):
        nonlocal best
        if best is None or conf > best[0]:
            best = (conf, method, reason, cand)

    # H1: resource title
    for c in candidates:  # title signal works even for non-doc types (a Google Doc link)
        sig = _title_signal(c.get("title"))
        if sig:
            _consider(c, sig[0], "title", sig[1])
            break  # title is the strongest signal; first hit wins

    # H2: parent module title
    if not best or best[0] < 0.80:
        for c in docs or candidates:
            sig = _module_signal(c.get("module_title"))
            if sig:
                _consider(c, sig[0], "module", sig[1])
                break

    # H3: filename
    if not best or best[0] < 0.75:
        for c in docs:
            sig = _filename_signal(c.get("url"))
            if sig:
                _consider(c, sig[0], "filename", sig[1])
                break

    # H4: position (first item under first module)
    if not best or best[0] < 0.50:
        positional = sorted(docs, key=lambda c: c.get("module_position") or 999)
        if positional:
            head = positional[0]
            if (head.get("module_position") or 999) <= 1:
                _consider(head, 0.50, "position", f"first item under module position {head.get('module_position')}")

    # H5: LLM (only if no heuristic fired AND opt-in AND chunks exist)
    if use_llm and (not best or best[0] < 0.70):
        # try up to 3 chunked candidates, prefer documenty ones
        ranked = sorted(
            docs, key=lambda c: (c.get("module_position") or 999, c.get("title") or "")
        )[:3]
        for c in ranked:
            if not _has_chunks(email, c["resource_id"]):
                continue
            text = _load_resource_text(email, c["resource_id"])
            if not text:
                continue
            conf, reason = await _llm_classify_syllabus(
                course_title=course["title"],
                resource_title=c["title"],
                content=text,
            )
            if conf >= 0.6:
                _consider(c, conf, "llm", reason)
                break  # accept first LLM-confirmed candidate

    if not best:
        return {
            "skipped": [{
                "course_lms_id": course["lms_id"],
                "course_title": course["title"],
                "reason": "no signal above floor",
                "candidate_count": len(candidates),
                "doc_candidate_count": len(docs),
            }],
            "trace": _trace("score_course", f"course={course['lms_id']}: no candidate beat floor"),
        }

    conf, method, reason, winner = best
    now = datetime.now(timezone.utc).isoformat()
    g = get_student_graph(email)
    try:
        # Idempotency: clear any prior detector-set syllabus tag on this
        # course's resources before tagging the winner. Re-runs must not
        # leave stale syllabi behind (the FIRST run might pick X@0.50, a
        # refinement run might pick Y@0.95 — without this clear both would
        # show in /syllabus/list).  We only clear resources whose
        # material_kind was previously set by US (detection_method is
        # one of our methods); we never strip kind from resources that
        # carry it from the title heuristic OR from the upstream LMS.
        g.query(
            """
            MATCH (c:LMSCourse {lms_id: $cid, student_email: $email})
                  -[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r:LMSResource)
            WHERE r.detection_method IN ['title','module','filename','position','llm']
            SET r.material_kind = null,
                r.kind = null,
                r.detection_method = null,
                r.detection_confidence = null,
                r.detection_reason = null,
                r.detected_at = null
            """,
            {"cid": course["lms_id"], "email": email},
        )
        g.query(
            """
            MATCH (r:LMSResource {resource_id: $rid})
            SET r.kind = 'syllabus',
                r.material_kind = 'syllabus',
                r.detection_method = $method,
                r.detection_confidence = $conf,
                r.detection_reason = $reason,
                r.detected_at = $now
            """,
            {
                "rid": winner["resource_id"],
                "method": method,
                "conf": float(conf),
                "reason": reason,
                "now": now,
            },
        )
    except Exception as e:
        logger.exception("[syllabus-detector] persist failed for %s", winner["resource_id"])
        return {
            "errors": [{"course": course["lms_id"], "where": "persist", "error": str(e)[:300]}],
            "trace": _trace("score_course", f"course={course['lms_id']}: persist failed"),
        }

    detection: Detection = {
        "course_lms_id": course["lms_id"],
        "course_title": course["title"],
        "resource_id": winner["resource_id"],
        "resource_title": winner["title"],
        "method": method,
        "confidence": float(conf),
        "reason": reason,
    }
    return {
        "detected": [detection],
        "trace": _trace(
            "score_course",
            f"course={course['lms_id']!r}: WIN {method}@{conf:.2f} → {winner['title']!r}",
        ),
    }


async def emit_complete(state: State) -> dict[str, Any]:
    detected = state.get("detected") or []
    skipped = state.get("skipped") or []
    errors = state.get("errors") or []
    by_method: dict[str, int] = {}
    for d in detected:
        by_method[d["method"]] = by_method.get(d["method"], 0) + 1
    outcome = {
        "kind": "ok",
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "courses_total": len(state.get("courses") or []),
        "detected_count": len(detected),
        "skipped_count": len(skipped),
        "error_count": len(errors),
        "by_method": by_method,
    }
    return {
        "outcome": outcome,
        "trace": _trace(
            "emit_complete",
            f"detected={len(detected)} skipped={len(skipped)} errs={len(errors)} {by_method}",
        ),
    }


# ─── Routers ─────────────────────────────────────────────────────────────


def dispatch_per_course(state: State):
    courses = state.get("courses") or []
    if not courses:
        return "emit_complete"
    return [
        Send("score_course", {**state, "_course": c})
        for c in courses
    ]


# ─── Build ───────────────────────────────────────────────────────────────


def build_syllabus_detector_graph(checkpointer: AsyncMongoDBSaver | None = None):
    g = StateGraph(State)
    g.add_node("load_courses", load_courses)
    g.add_node("score_course", score_course)
    g.add_node("emit_complete", emit_complete)
    g.add_edge(START, "load_courses")
    g.add_conditional_edges(
        "load_courses",
        dispatch_per_course,
        ["score_course", "emit_complete"],
    )
    g.add_edge("score_course", "emit_complete")
    g.add_edge("emit_complete", END)
    if checkpointer is not None:
        return g.compile(checkpointer=checkpointer)
    return g.compile()


async def run_syllabus_detector(
    student_email: str,
    *,
    use_llm: bool = False,
) -> dict[str, Any]:
    invocation_id = f"{int(time.time() * 1000)}"
    async with AsyncMongoDBSaver.from_conn_string(settings.mongo_uri, db_name="dio") as checkpointer:
        graph = build_syllabus_detector_graph(checkpointer)
        config = {
            "configurable": {"thread_id": f"syllabus-detect-{student_email}-{invocation_id}"},
            "recursion_limit": 200,
        }
        result = await graph.ainvoke({
            "student_email": student_email,
            "invocation_id": invocation_id,
            "use_llm": use_llm,
            "detected": [],
            "skipped": [],
            "trace": [],
            "errors": [],
        }, config=config)
    logger.info(
        "[syllabus-detector] %s outcome=%s",
        student_email, (result or {}).get("outcome"),
    )
    return result


async def enqueue_syllabus_detector(student_email: str, *, use_llm: bool = False):
    """BackgroundTask-friendly entry point — never raises."""
    try:
        await run_syllabus_detector(student_email, use_llm=use_llm)
    except Exception as e:
        logger.exception("[syllabus-detector] crashed for %s: %s", student_email, e)
