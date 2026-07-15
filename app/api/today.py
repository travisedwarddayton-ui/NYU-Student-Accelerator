"""/api/today — the composed daily brief that the v5 "today" landing view renders.

Pedagogically opinionated: picks ONE concept that's the highest-yield
thing the student can spend attention on right now, then frames it
inside the day's schedule. Read across the student's whole semantic
graph — graded items where they lost points, upcoming assessments,
concept frequency in next-N psets / quizzes.

Cache key is per (student, date) so re-loading the page during the day
gives the same brief — composed once at the first request and reused.

Also hosts the broadest chat endpoint:
  POST /today/chat — "ask dio anything", retrieves across every
                     :LMSChunk in the student's graph. Used by the v5
                     today chat panel, week chat panel, and the
                     "+ new thread" dock CTA.
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)
router = APIRouter()


def _student_email(request: Request) -> str:
    email = get_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


def _pick_headline_concept(graph) -> dict | None:
    """Score concepts by yield:
       (weak signal × upcoming-assessment relevance × mention count).
    Returns the top one, or None if the student has no concepts yet.

    Yield model (v1 — kept legible so we can iterate):
      +3   weak (matches a graded item where the student scored <80%)
      +2   appears in a graded item at all (relevance proven)
      +N   N = mention_count + resource_breadth (signal density)
    """
    rows = graph.query(
        """
        MATCH (k:LMSConcept)
        OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
        WITH k, count(DISTINCT r) AS breadth
        RETURN k.name AS name, k.name_key AS key, k.description AS desc,
               k.course_lms_id AS course_lms_id,
               coalesce(k.mention_count, 0) AS mc,
               breadth
        """,
        {},
    )
    scored: list[dict] = []
    for row in rows.result_set:
        name, key, desc, course_lms_id, mc, breadth = row
        if not name or not key:
            continue
        # Weak signal — same heuristic as concepts.list
        is_weak = False
        relevant = False
        try:
            seed = (name or "").split()[0]
            if seed and course_lms_id:
                g_res = graph.query(
                    """
                    MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
                    WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
                    RETURN count(g), sum(CASE WHEN g.points_possible IS NOT NULL
                                              AND toFloat(g.points_earned) / toFloat(g.points_possible) < 0.8
                                              THEN 1 ELSE 0 END)
                    """,
                    {"cid": course_lms_id, "seed": seed},
                )
                if g_res.result_set:
                    total, weak_count = g_res.result_set[0]
                    relevant = (int(total or 0) > 0)
                    is_weak = (int(weak_count or 0) > 0)
        except Exception:
            pass
        score = int(mc or 0) + int(breadth or 0)
        if is_weak:
            score += 3
        elif relevant:
            score += 2
        scored.append({
            "name": name, "key": key, "tagline": (desc or "").strip(),
            "course_lms_id": course_lms_id,
            "weak": is_weak, "score": score,
        })
    if not scored:
        return None
    scored.sort(key=lambda c: c["score"], reverse=True)
    return scored[0]


def _today_schedule(graph, today: date) -> list[dict]:
    """Today's schedule rows. Pulls from :LMSCalendarEvent (course
    lectures), upcoming :LMSAssignment with due_date == today, and any
    :CalendarEvent the student has marked as a focus block."""
    rows: list[dict] = []
    iso_today = today.isoformat()
    # Class meetings + lab times (LMSCalendarEvent stored by the LMS sync)
    try:
        cal = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_CALENDAR_EVENT|HAS_MODULE*0..1]->(e:LMSCalendarEvent)
            WHERE e.start_at STARTS WITH $iso
            RETURN e.start_at, e.title, c.code, c.title, e.location
            ORDER BY e.start_at ASC
            """,
            {"iso": iso_today},
        )
        for row in cal.result_set:
            start, title, code, course_title, loc = row
            hhmm = (str(start) or "")[11:16]
            rows.append({
                "time": hhmm or "00:00",
                "name": f"{(code or '').lower()} · {(course_title or '').lower()}",
                "sub": (loc or title or ""),
                "kind": "class",
            })
    except Exception as e:
        logger.debug("today schedule LMSCalendarEvent skipped: %s", e)
    # Assignments due today
    try:
        asg = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.due_date STARTS WITH $iso
            RETURN a.title, c.code, a.due_date
            ORDER BY a.due_date ASC
            """,
            {"iso": iso_today},
        )
        for row in asg.result_set:
            atitle, code, due = row
            rows.append({
                "time": (str(due) or "")[11:16] or "23:59",
                "name": f"submit {atitle}" + (f" · {(code or '').lower()}" if code else ""),
                "sub": "due tonight",
                "kind": "submit",
            })
    except Exception as e:
        logger.debug("today schedule asg skipped: %s", e)
    rows.sort(key=lambda r: r["time"])
    return rows


def _asks_waiting(graph) -> list[dict]:
    """Open decisions the student needs to make. Reads from :StudentAlert
    nodes (created by the alert engine) where status='pending'."""
    out: list[dict] = []
    try:
        rows = graph.query(
            """
            MATCH (a:StudentAlert)
            WHERE coalesce(a.status, "pending") = "pending"
            RETURN a.title, a.body, a.kind, a.created_at
            ORDER BY a.created_at DESC LIMIT 4
            """,
            {},
        )
        for row in rows.result_set:
            title, body, kind, created = row
            out.append({
                "q": (title or body or "").strip(),
                "sub": kind or "",
                "actions": ["yes", "not yet"],
            })
    except Exception as e:
        logger.debug("asks skipped: %s", e)
    return out


@router.get("/reports")
async def get_reports(request: Request):
    """Term-wide week-first report via the TermReports LangGraph.

    Replaces the calendar grid (formerly /api/week, now /_legacy).
    Each weekly block stacks courses inside, listing deadlines + grades
    that landed in the week. Idempotent: keyed by (email, active_term).
    """
    email = _student_email(request)
    from app.today.reports_graph import run_reports_graph
    return await run_reports_graph(email)


@router.get("/week/_legacy")
async def get_week_legacy(request: Request):
    """LEGACY calendar-grid composer — kept ONLY as rollback while the
    new /reports view stabilises. Do not call from the dashboard."""
    email = _student_email(request)
    from app.today.week_graph import run_week_graph
    return await run_week_graph(email)


@router.get("/today")
async def get_today(request: Request):
    """Compose today's brief via the TodayBrief LangGraph.

    Idempotent: keyed by (student_email, today_iso) — re-calling within
    the same day returns the same brief, both because composition is
    deterministic and because the LangGraph's Mongo checkpointer short-
    circuits the second invocation. Read-only against the student's
    FalkorDB graph; never writes :LMSConcept or :LMSCourse back.

    The procedural composition that used to live inline here is now
    `app/today/today_graph.py`. The legacy helpers (_pick_headline_concept,
    _today_schedule, _asks_waiting) are kept below for any callers that
    still want them outside a graph context.
    """
    email = _student_email(request)
    from app.today.today_graph import run_today_graph
    return await run_today_graph(email)


@router.get("/today/_legacy")
async def get_today_legacy(request: Request):
    """LEGACY composer — kept ONLY as a one-step rollback if the new
    LangGraph misbehaves in production. Same response shape as /today.
    Do not call from the dashboard."""
    email = _student_email(request)
    graph = get_student_graph(email)
    today = datetime.now(timezone.utc).date()

    headline = _pick_headline_concept(graph)
    schedule = _today_schedule(graph, today)
    asks = _asks_waiting(graph)

    # Compose the brief paragraph deterministically from the headline
    # concept. Punchy, no Qwen — Qwen is reserved for chat where there's
    # real open-ended composition to do.
    brief = ""
    if headline:
        why = ""
        if headline["weak"]:
            why = (
                f" You've lost points on {headline['name']} before — same pattern "
                f"each time. Fix the pattern now and it stops bleeding points "
                f"on every future assessment in this course."
            )
        elif headline["score"] >= 5:
            why = (
                f" {headline['name']} shows up across {headline['score']} signals "
                f"in your course materials — it's a load-bearing idea for the "
                f"work in front of you."
            )
        else:
            why = (
                f" It's the highest-yield concept in your current materials — "
                f"the rest of today builds on it."
            )
        brief = f"Today, the work that matters is {headline['name']}.{why}"

    return {
        "date": today.isoformat(),
        "headline_concept": headline,
        "brief": brief,
        "schedule": schedule,
        "asks_waiting": asks,
        "footnote": (
            "I composed this brief by reading across your courses — "
            "gradebook, readings, and the calendar. The headline-"
            "concept pick is based on yield: weakness × frequency in "
            "upcoming work × cross-course relevance."
        ),
    }


# ─── POST /api/today/chat ──────────────────────────────────────────────────


class TodayChatRequest(BaseModel):
    question: str
    history: list[dict] | None = None
    top_k: int = 8


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb) if na and nb else 0.0


@router.post("/today/chat")
async def chat_today(body: TodayChatRequest, request: Request):
    """Cross-graph chat — broadest retrieval. Pulls from every
    :LMSChunk the student has indexed, regardless of course/concept.

    Mirrors the per-concept and per-syllabus chat plumbing
    (MiniLM 384-d query embedding, Qwen JSON-mode synthesis with
    citations) but with no scope filter on the chunk query.

    This is the v5 today + week chat panel's endpoint AND what the
    "+ new thread · ask anything" dock CTA fires into.
    """
    from app.graph.embedder import embed_text
    from app.qwen import chat_json, QwenError

    email = _student_email(request)
    question = (body.question or "").strip()
    if not question:
        raise HTTPException(400, "Empty question")
    graph = get_student_graph(email)

    # Single graph scan over every chunk with an embedding. At 10k students
    # this is per-student-graph so it's bounded — typical student has
    # a few hundred to a few thousand chunks. Cap returned candidates at
    # 800 to keep memory predictable even for the heaviest students.
    chunks_res = graph.query(
        """
        MATCH (r:LMSResource)-[:HAS_CHUNK]->(ch:LMSChunk)
        WHERE ch.embedding IS NOT NULL
        OPTIONAL MATCH (c:LMSCourse)-[:HAS_MODULE*1..3]->(:LMSModule)-[:HAS_ITEM]->(r)
        RETURN ch.id, ch.text, ch.embedding, r.title, c.code
        LIMIT 800
        """,
        {},
    )
    candidates = [
        {"id": x[0], "text": x[1] or "", "embedding": x[2] or [],
         "source_title": x[3], "course_code": x[4]}
        for x in chunks_res.result_set
    ]

    # Side-loaded context: announcements, recent grades, upcoming
    # assignments across ALL of the student's courses. Even when chunks
    # exist, these add signal Qwen otherwise misses (chunks only carry
    # reading/lecture text, not "Town Hall is Friday" or "Quiz 2 score
    # posted"). When chunks DON'T exist, this is the chat's only
    # context — without it, the agent dead-ends.
    aux_blocks: list[str] = []
    try:
        a_rows = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ANNOUNCEMENT]->(an:LMSAnnouncement)
            RETURN c.code, an.title, an.body, an.posted_at
            ORDER BY an.posted_at DESC LIMIT 12
            """,
            {},
        ).result_set
        if a_rows:
            lines = []
            for code, t, b, d in a_rows:
                body_snip = ((b or "").replace("\n", " ").strip())[:280]
                lines.append(f"- [{code or '?'}] ({d or '?'}) {t or '(untitled)'}"
                             + (f": {body_snip}" if body_snip else ""))
            aux_blocks.append("[Announcements across your courses]\n" + "\n".join(lines))
    except Exception:
        pass
    try:
        g_rows = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_GRADE]->(g:LMSGrade)
            WHERE g.points_possible IS NOT NULL
            RETURN c.code, g.item_name, g.points_earned, g.points_possible, g.letter_grade
            ORDER BY g.last_crawled_at DESC LIMIT 12
            """,
            {},
        ).result_set
        if g_rows:
            lines = []
            for code, item, pe, pp, letter in g_rows:
                try:
                    pct = f"{round(100.0 * float(pe) / float(pp), 1)}%" if pp else "—"
                except Exception:
                    pct = "—"
                lines.append(f"- [{code or '?'}] {item or '(item)'}: {pe}/{pp} ({pct})"
                             + (f" [{letter}]" if letter else ""))
            aux_blocks.append("[Your recent graded work]\n" + "\n".join(lines))
    except Exception:
        pass
    try:
        as_rows = graph.query(
            """
            MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE a.due_date IS NOT NULL
            RETURN c.code, a.title, a.due_date
            ORDER BY a.due_date ASC LIMIT 12
            """,
            {},
        ).result_set
        if as_rows:
            lines = [f"- [{code or '?'}] {t or '(assignment)'} (due {d or 'no date'})"
                     for code, t, d in as_rows]
            aux_blocks.append("[Upcoming assignments]\n" + "\n".join(lines))
    except Exception:
        pass

    aux_context = "\n\n".join(aux_blocks)

    if not candidates and not aux_blocks:
        # Empty-context branch — Qwen-synthesised, content-hash cached
        # per feedback_dio_no_static_prose.  Signals are all zero, so
        # the synthesizer will produce an honest re-sync nudge.
        from app.chat.fallback_synthesis import synthesize_fallback_answer
        synth = await synthesize_fallback_answer(
            student_email=email, surface="today", question=question,
            signals={
                "chunks_count": 0, "announcements_count": 0,
                "grades_count": 0, "upcoming_count": 0,
                "all_zero": True,
            },
        )
        return {
            "answer": synth or "",
            "citations": [],
            "context_used": 0,
        }

    # Conversation-aware retrieval: when there's history, embed the
    # trailing turns + question, not just the bare question.  Otherwise
    # follow-ups like "why" return chunks about the WORD "why" instead
    # of the prior topic.
    from app.chat.retrieval_query import compose_retrieval_query
    qvec = embed_text(compose_retrieval_query(question, body.history))
    if candidates:
        for c in candidates:
            c["score"] = _cosine(qvec, c["embedding"])
        candidates.sort(key=lambda x: x["score"], reverse=True)
        top = candidates[: int(body.top_k)]
    else:
        top = []   # answer purely from aux signals

    chunk_context = "\n\n".join(
        f"[{(c.get('course_code') or '')} · {c.get('source_title') or 'resource'}]\n{c['text'][:1600]}"
        for c in top if c["text"]
    )
    context = "\n\n".join(s for s in [chunk_context, aux_context] if s)

    system = (
        "/no_think\n"
        "You are Accelerator, a study assistant that reads across ALL of the "
        "student's enrolled courses. The context below may include "
        "reading/lecture passages, professor announcements, graded "
        "items, and upcoming assignments — use ALL of them. Cite "
        "course code + source/item when it adds meaning. If the "
        "question requires the student to decide between options, "
        "be direct. If the context truly doesn't cover the question, "
        "say so plainly.\n\n"
        "FORMATTING (critical for readability):\n"
        "- Break the answer into 2-4 short paragraphs separated by a "
        "  blank line.  No paragraph longer than ~3 sentences.\n"
        "- Lead with the direct answer, then ground it in the context, "
        "  then end with a concrete next step or implication.\n"
        "- Use a markdown bullet list when enumerating 3+ items.\n"
        "- Use **bold** sparingly for the 1-2 phrases that matter most.\n"
        "- Use \\n\\n (literal blank lines in the JSON string) between "
        "  paragraphs.\n\n"
        "Output ONLY a JSON object: {\"answer\": \"...\"}. "
        "No reasoning, no preamble, no code fences."
    )
    user_payload = (
        f"Retrieved context (across the student's whole graph):\n"
        f"---\n{context}\n---\n\n"
        f"Student question: {question}\n\n"
        "Reply with: {\"answer\": \"...\"}"
    )
    messages = [{"role": "system", "content": system}]
    for h in (body.history or [])[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_payload})

    try:
        result = await chat_json(messages, max_tokens=900)
        answer = (result.get("answer") or "(empty)").strip()
    except QwenError as e:
        raise HTTPException(503, f"Qwen error: {e}")
    except Exception as e:
        logger.exception("today chat generation failed")
        raise HTTPException(500, f"Generation failed: {e}")

    return {
        "answer": answer,
        "citations": [
            {"chunk_id": c["id"],
             "title": (c["course_code"] or "") + " · " + (c["source_title"] or "source")
                      if c.get("course_code") else c.get("source_title"),
             "preview": (c["text"] or "")[:240],
             "score": round(c["score"], 4)}
            for c in top
        ],
        "context_used": len(top) + len(aux_blocks),
    }
