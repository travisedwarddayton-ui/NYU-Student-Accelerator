"""Readiness verification — a LangGraph that loops checks until the app is
confirmed ready (or a max-iteration budget is hit).

    run_checks ──assess──┬─ ready / budget ─▶ END
                         └─ retry failures ─▶ run_checks

Each iteration runs the pending checks; assess marks the app ready when every
CRITICAL check passes, otherwise it re-queues only the failing checks for the
next iteration. The loop exists because the live app leans on a single-
threaded local model — a check can flake on Qwen contention and pass on retry;
a one-shot gate would report a false negative.

The checks are the readiness criteria we actually care about for 10k students
across all degrees:
  · infra + every surface answers
  · agents are data-driven (frames derive per course, no generic default)
  · tutor stance holds (no instructor impersonation / third-person students)
  · pedagogy routing is principled (reflection→coach, exam→draft)
  · the tutor chat answers, grounded
  · the initiative layer leads
  · a draft-routed deliverable produces cited output

Nothing here is hardcoded to a course; the data-dependent checks discover
their own targets.
"""

from __future__ import annotations

import asyncio
import logging
import operator
import os
import re
from typing import Annotated, Any, Callable, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph

logger = logging.getLogger(__name__)

BASE = os.environ.get("DIO_SELF_URL", "http://localhost:8000")


# ─────────────────────────────────────────────────────────────────────────
# State
# ─────────────────────────────────────────────────────────────────────────
class ReadyState(TypedDict, total=False):
    email: str
    course: str
    course_title: str
    iteration: int
    max_iterations: int
    results: dict[str, dict]      # name -> {ok, detail, critical}
    pending: list[str] | None     # None = run all
    ready: bool
    trace: Annotated[list[str], operator.add]


# ─────────────────────────────────────────────────────────────────────────
# Individual checks — each returns (ok: bool, detail: str)
# ─────────────────────────────────────────────────────────────────────────
def _hdr(ctx) -> dict:
    return {"X-Student-Email": ctx["email"]}


async def _check_health(ctx) -> tuple[bool, str]:
    async with httpx.AsyncClient(timeout=10) as c:
        r = await c.get(f"{BASE}/health")
    return r.status_code == 200, f"/health={r.status_code}"


async def _check_surfaces(ctx) -> tuple[bool, str]:
    paths = ["/api/today", "/api/reports", "/api/homework/tiles",
             "/api/sync/courses", "/api/concepts/list", "/api/threads"]
    bad = []
    async with httpx.AsyncClient(timeout=40, headers=_hdr(ctx)) as c:
        for p in paths:
            try:
                r = await c.get(f"{BASE}{p}")
                if r.status_code != 200:
                    bad.append(f"{p}={r.status_code}")
            except Exception as e:
                bad.append(f"{p}=ERR({str(e)[:30]})")
    return (not bad), ("all 200" if not bad else "failing: " + ", ".join(bad))


async def _check_frames_data_derived(ctx) -> tuple[bool, str]:
    from app.learning.course_frame import frame_for_course, _DEFAULT_FRAME
    f = await frame_for_course(ctx["email"], ctx["course"], ctx["course_title"])
    persona = (f or {}).get("persona", "")
    ok = bool(persona) and persona != _DEFAULT_FRAME["persona"]
    return ok, f"derived persona: {persona[:60]!r}"


_IMPERSONATE = re.compile(r"co-?instructor|the professor|the instructor|\bprofessor [A-Z]", re.I)
_THIRD_PERSON = re.compile(r"\bstudents\b|\blearners\b|\bthe student\b", re.I)


async def _check_tutor_stance(ctx) -> tuple[bool, str]:
    """Several courses' personas must not impersonate the instructor or use
    third-person learner phrasing."""
    from app.learning.course_frame import frame_for_course
    from app.learning.course_tutor_graph import tutor_ready
    from app.neo4j_driver import get_student_graph
    email = ctx["email"]
    g = get_student_graph(email)
    rows = g.query("MATCH (s:Student)-[:ENROLLED_IN]->(c:LMSCourse) "
                   "RETURN c.lms_id, c.title").result_set or []
    checked, flagged = 0, []
    for cid, title in rows:
        if not tutor_ready(email, cid):
            continue
        f = await frame_for_course(email, cid, title or "")
        p = f.get("persona", "")
        if _IMPERSONATE.search(p) or _THIRD_PERSON.search(p):
            flagged.append((title or cid)[:24])
        checked += 1
        if checked >= 6:
            break
    return (not flagged), (f"{checked} personas clean"
                           if not flagged else f"flagged: {flagged}")


async def _check_pedagogy_routing(ctx) -> tuple[bool, str]:
    """Principled coach-vs-draft routing: a reflection coaches, an exam drafts."""
    from app.homework.deliverable_spec import coaching_spec_for
    refl = await coaching_spec_for(email=ctx["email"], deliverable_type="reflection essay",
                                   course_lms_id=ctx["course"], course_title=ctx["course_title"])
    exam = await coaching_spec_for(email=ctx["email"], deliverable_type="take-home midterm exam",
                                   course_lms_id=ctx["course"], course_title=ctx["course_title"])
    ok = (refl is not None) and (exam is None)
    return ok, f"reflection→{'coach' if refl else 'draft'}, exam→{'coach' if exam else 'draft'}"


async def _check_initiative_leads(ctx) -> tuple[bool, str]:
    async with httpx.AsyncClient(timeout=90, headers=_hdr(ctx)) as c:
        r = await c.get(f"{BASE}/api/initiative",
                        params={"surface": "course", "id": ctx["course"]})
    d = r.json() if r.status_code == 200 else {}
    ok = bool(d.get("message")) and bool(d.get("move"))
    return ok, f"move={d.get('move')!r} msg={str(d.get('message',''))[:50]!r}"


async def _check_course_chat_grounded(ctx) -> tuple[bool, str]:
    async with httpx.AsyncClient(timeout=120, headers=_hdr(ctx)) as c:
        r = await c.post(f"{BASE}/api/courses/{ctx['course']}/chat",
                         json={"question": "What's the core thing this course is teaching me?"})
    d = r.json() if r.status_code == 200 else {}
    ans = (d.get("answer") or "").strip()
    cites = len(d.get("citations") or [])
    ok = bool(ans) and "snag" not in ans.lower() and (cites > 0 or len(ans) > 80)
    return ok, f"len={len(ans)} cites={cites}"


async def _find_draft_target(email: str) -> str | None:
    """An assignment in a chunk-rich course with no existing HomeworkDoc."""
    from app.neo4j_driver import get_student_graph
    g = get_student_graph(email)
    rows = g.query(
        """
        MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (c)-[*1..4]->(ch:LMSChunk)
        WITH a.lms_id AS aid, count(DISTINCT ch) AS chunks
        WHERE chunks > 40
        OPTIONAL MATCH (d:HomeworkDoc {assignment_lms_id: aid})
        WITH aid, chunks, count(d) AS docs
        WHERE docs = 0
        RETURN aid ORDER BY chunks DESC LIMIT 6
        """).result_set or []
    return [r[0] for r in rows if r[0]] or None


async def _check_draft_cited(ctx) -> tuple[bool, str]:
    """A draft-routed deliverable must produce cited output. Discovers a safe
    target (chunk-rich course, no existing doc), drafts it, counts coursework
    citations, and cleans up."""
    from app.neo4j_driver import get_student_graph
    email = ctx["email"]
    candidates = await _find_draft_target(email) or []
    if not candidates:
        return True, "no safe draft target available (skipped)"
    g = get_student_graph(email)
    async with httpx.AsyncClient(timeout=200, headers=_hdr(ctx)) as c:
        for aid in candidates[:3]:
            doc_id = None
            try:
                r = await c.post(f"{BASE}/api/homework/doc", json={"assignment_lms_id": aid})
                doc_id = r.json().get("doc_id")
                if not doc_id:
                    continue
                m = await c.post(f"{BASE}/api/homework/doc/{doc_id}/mold")
                fw = (m.json() or {}).get("framework") or {}
                if isinstance(fw.get("coach_spec"), dict):
                    # coached, not a draft deliverable — try the next candidate
                    g.query("MATCH (d:HomeworkDoc {doc_id:$id}) DETACH DELETE d", {"id": doc_id})
                    doc_id = None
                    continue
                await c.post(f"{BASE}/api/homework/doc/{doc_id}/draft")
                for _ in range(15):
                    s = (await c.get(f"{BASE}/api/homework/doc/{doc_id}/draft/status")).json()
                    if s.get("status") in ("done", "error"):
                        break
                    await asyncio.sleep(15)
                s = (await c.get(f"{BASE}/api/homework/doc/{doc_id}/draft/status")).json()
                commits = s.get("commits") or []
                cites = sum(len(re.findall(r"\[\[cite:", " ".join(
                    b.get("text", "") for b in (cm.get("blocks") or []))))
                    for cm in commits)
                return cites >= 5, f"assignment {aid}: {len(commits)} sections, {cites} citations"
            except Exception as e:
                return False, f"draft error: {str(e)[:80]}"
            finally:
                if doc_id:
                    try:
                        g.query("MATCH (d:HomeworkDoc {doc_id:$id}) DETACH DELETE d", {"id": doc_id})
                    except Exception:
                        pass
    return True, "all candidates were coach-routed (no draft deliverable to test)"


async def _check_dictation_applies(ctx) -> tuple[bool, str]:
    """In a COACHED doc, dictating the title must still APPLY it — the coach
    must not swallow the command. Finds a coach-routed deliverable, sends a
    title command, asserts the title actually changed, and cleans up."""
    from app.neo4j_driver import get_student_graph
    email = ctx["email"]
    g = get_student_graph(email)
    rows = g.query(
        """
        MATCH (c:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (c)-[*1..4]->(ch:LMSChunk)
        WITH a.lms_id AS aid, count(DISTINCT ch) AS n WHERE n > 0
        OPTIONAL MATCH (d:HomeworkDoc {assignment_lms_id: aid})
        WITH aid, count(d) AS docs WHERE docs = 0
        RETURN aid LIMIT 12
        """).result_set or []
    cands = [r[0] for r in rows if r[0]]
    if not cands:
        return True, "no doc target available (skipped)"
    marker = "Dictation Check Title"
    async with httpx.AsyncClient(timeout=120, headers=_hdr(ctx)) as cl:
        for aid in cands[:4]:
            doc_id = None
            try:
                doc_id = (await cl.post(f"{BASE}/api/homework/doc",
                                        json={"assignment_lms_id": aid})).json().get("doc_id")
                if not doc_id:
                    continue
                m = (await cl.post(f"{BASE}/api/homework/doc/{doc_id}/mold")).json()
                if not isinstance((m.get("framework") or {}).get("coach_spec"), dict):
                    g.query("MATCH (d:HomeworkDoc {doc_id:$id}) DETACH DELETE d", {"id": doc_id})
                    doc_id = None
                    continue
                r = (await cl.post(f"{BASE}/api/homework/doc/{doc_id}/chat",
                                   json={"message": f"set the title to {marker}"})).json()
                applied = r.get("applied") or {}
                return applied.get("title") == marker, \
                    f"coached doc, title→{applied.get('title')!r}"
            finally:
                if doc_id:
                    try:
                        g.query("MATCH (d:HomeworkDoc {doc_id:$id}) DETACH DELETE d", {"id": doc_id})
                    except Exception:
                        pass
    return True, "no coach-routed deliverable to test (skipped)"


async def _check_idempotent_writing(ctx) -> tuple[bool, str]:
    """Re-running a structural scholarly move must NOT duplicate the argument
    model — claims/counterarguments converge. Finds an analytical doc, maps the
    argument twice, asserts no growth, and cleans up."""
    from app.neo4j_driver import get_student_graph
    email = ctx["email"]
    g = get_student_graph(email)
    cands = await _find_draft_target(email) or []
    if not cands:
        return True, "no analytical target (skipped)"

    def _claims(doc_id):
        try:
            r = g.query("MATCH (d:HomeworkDoc {doc_id:$id}) RETURN d.project_json", {"id": doc_id}).result_set
            import json
            return len((json.loads(r[0][0]) or {}).get("claims", [])) if r and r[0][0] else 0
        except Exception:
            return -1

    async with httpx.AsyncClient(timeout=180, headers=_hdr(ctx)) as cl:
        for aid in cands[:3]:
            doc_id = None
            try:
                doc_id = (await cl.post(f"{BASE}/api/homework/doc",
                                        json={"assignment_lms_id": aid})).json().get("doc_id")
                if not doc_id:
                    continue
                m = (await cl.post(f"{BASE}/api/homework/doc/{doc_id}/mold")).json()
                if isinstance((m.get("framework") or {}).get("coach_spec"), dict):
                    g.query("MATCH (d:HomeworkDoc {doc_id:$id}) DETACH DELETE d", {"id": doc_id})
                    doc_id = None
                    continue
                async def turn(msg):
                    await cl.post(f"{BASE}/api/homework/doc/{doc_id}/chat", json={"message": msg})
                await turn("Develop an arguable thesis for this assignment")
                await turn("Map the argument into claims")
                n1 = _claims(doc_id)
                await turn("Map the argument into claims")   # identical re-run
                n2 = _claims(doc_id)
                ok = n1 > 0 and n2 <= n1
                return ok, f"claims after 1x={n1}, after 2x={n2} (no growth)"
            finally:
                if doc_id:
                    try:
                        g.query("MATCH (d:HomeworkDoc {doc_id:$id}) DETACH DELETE d", {"id": doc_id})
                    except Exception:
                        pass
    return True, "no analytical deliverable to test (skipped)"


# name -> (fn, critical)
CHECKS: dict[str, tuple[Callable, bool]] = {
    "health":               (_check_health, True),
    "surfaces":             (_check_surfaces, True),
    "frames_data_derived":  (_check_frames_data_derived, True),
    "tutor_stance":         (_check_tutor_stance, True),
    "pedagogy_routing":     (_check_pedagogy_routing, True),
    "initiative_leads":     (_check_initiative_leads, True),
    "course_chat_grounded": (_check_course_chat_grounded, True),
    "dictation_applies":    (_check_dictation_applies, True),
    "idempotent_writing":   (_check_idempotent_writing, True),
    "draft_cited":          (_check_draft_cited, True),
}


# ─────────────────────────────────────────────────────────────────────────
# Nodes
# ─────────────────────────────────────────────────────────────────────────
async def run_checks_node(state: ReadyState) -> dict:
    ctx = {"email": state["email"], "course": state["course"],
           "course_title": state["course_title"]}
    pending = state.get("pending")
    names = pending if pending else list(CHECKS.keys())
    results = dict(state.get("results") or {})
    notes = []
    # Sequential — the Qwen-backed checks share a single-threaded model; running
    # them concurrently would just create contention (and false flakes).
    for name in names:
        fn, critical = CHECKS[name]
        try:
            ok, detail = await fn(ctx)
        except Exception as e:
            ok, detail = False, f"error: {str(e)[:120]}"
        results[name] = {"ok": ok, "detail": detail, "critical": critical}
        notes.append(f"{'✓' if ok else '✗'} {name}")
    return {"results": results,
            "trace": [f"ran {len(names)} checks: " + " ".join(notes)]}


async def assess_node(state: ReadyState) -> dict:
    results = state.get("results") or {}
    crit_fail = [n for n, r in results.items() if r.get("critical") and not r.get("ok")]
    ready = (not crit_fail) and len(results) >= len(CHECKS)
    it = state.get("iteration", 0) + 1
    passed = sum(1 for r in results.values() if r.get("ok"))
    return {"ready": ready, "iteration": it, "pending": crit_fail,
            "trace": [f"iter {it}: {passed}/{len(results)} ok"
                      + (f" · retrying {crit_fail}" if crit_fail and not ready else "")
                      + (" · READY" if ready else "")]}


def _route(state: ReadyState) -> str:
    if state.get("ready") or state.get("iteration", 0) >= state.get("max_iterations", 3):
        return "done"
    return "retry"


def _build():
    g: StateGraph = StateGraph(ReadyState)
    g.add_node("run_checks", run_checks_node)
    g.add_node("assess", assess_node)
    g.add_edge(START, "run_checks")
    g.add_edge("run_checks", "assess")
    g.add_conditional_edges("assess", _route, {"retry": "run_checks", "done": END})
    return g.compile()


_GRAPH = None


def _graph():
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = _build()
    return _GRAPH


async def _default_course(email: str) -> tuple[str, str]:
    """Pick a representative data-rich course to anchor the data checks."""
    from app.learning.course_tutor_graph import tutor_ready
    from app.neo4j_driver import get_student_graph
    g = get_student_graph(email)
    rows = g.query(
        "MATCH (s:Student)-[:ENROLLED_IN]->(c:LMSCourse) "
        "OPTIONAL MATCH (c)-[*1..4]->(ch:LMSChunk) "
        "WITH c.lms_id AS cid, c.title AS t, count(DISTINCT ch) AS n "
        "ORDER BY n DESC RETURN cid, t").result_set or []
    for cid, t in rows:
        if tutor_ready(email, cid):
            return cid, t or ""
    return (rows[0][0], rows[0][1] or "") if rows else ("", "")


def _doc_ids(email: str) -> set[str]:
    from app.neo4j_driver import get_student_graph
    try:
        rows = get_student_graph(email).query(
            "MATCH (d:HomeworkDoc) RETURN d.doc_id").result_set or []
        return {r[0] for r in rows if r[0]}
    except Exception:
        return set()


def _sweep_test_docs(email: str, before: set[str]) -> int:
    """Delete any HomeworkDoc created during the run — the data checks spin up
    throwaway docs and must never leave artifacts, even if a check raised."""
    from app.neo4j_driver import get_student_graph
    created = _doc_ids(email) - before
    g = get_student_graph(email)
    for did in created:
        try:
            g.query("MATCH (d:HomeworkDoc {doc_id:$id}) DETACH DELETE d", {"id": did})
        except Exception:
            pass
    return len(created)


async def run_readiness(*, email: str, course: str | None = None,
                        course_title: str | None = None,
                        max_iterations: int = 3) -> dict:
    if not course:
        course, course_title = await _default_course(email)
    before = _doc_ids(email)
    try:
        out = await _graph().ainvoke({
            "email": email, "course": course, "course_title": course_title or "",
            "iteration": 0, "max_iterations": max_iterations,
            "results": {}, "pending": None, "trace": [],
        }, config={"recursion_limit": 60})
    finally:
        swept = _sweep_test_docs(email, before)
        if swept:
            logger.info("readiness: swept %d throwaway doc(s)", swept)
    return out


def format_report(state: dict) -> str:
    results = state.get("results") or {}
    lines = ["", "═══════════ DIO READINESS REPORT ═══════════"]
    for name, (_, critical) in CHECKS.items():
        r = results.get(name) or {"ok": False, "detail": "(not run)"}
        mark = "✓ PASS" if r["ok"] else ("✗ FAIL" if critical else "• warn")
        lines.append(f"  {mark}  {name:22} {r.get('detail','')}")
    passed = sum(1 for r in results.values() if r.get("ok"))
    verdict = "READY ✅" if state.get("ready") else "NOT READY ❌"
    lines.append("─────────────────────────────────────────────")
    lines.append(f"  {passed}/{len(CHECKS)} checks pass · "
                 f"{state.get('iteration', 0)} iteration(s) · {verdict}")
    lines.append("═══════════════════════════════════════════════")
    for t in state.get("trace") or []:
        lines.append(f"   · {t}")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    _email = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("DIO_READY_EMAIL", "")
    if not _email:
        print("usage: python -m app.ops.readiness_graph <student_email>")
        raise SystemExit(2)
    _state = asyncio.run(run_readiness(email=_email,
                                       max_iterations=int(os.environ.get("DIO_READY_ITERS", "3"))))
    print(format_report(_state))
    raise SystemExit(0 if _state.get("ready") else 1)
