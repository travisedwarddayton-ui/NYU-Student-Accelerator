"""Tests for the coach planning-intent route (assignment master record).

Three layers:
  • pure routing logic (no I/O);
  • load_plan_facts against a seeded scratch FalkorDB graph covering BOTH
    writer shapes (Populi assignments-index vs agents crawler);
  • live-LLM tests (intent classification, full graph run) that exercise
    the real Qwen endpoint and the real HHEM gate — skipped automatically
    when those services are unreachable.

Run from a cwd WITHOUT the repo .env (pydantic-settings forbids its extra
keys), e.g.:
  cd /tmp && FALKOR_HOST=<falkor-ip> QWEN_URL=http://localhost:8000/v1 \
    QWEN_MODEL=qwen3-30b PYTHONPATH=/home/deathstar/code/Apostles \
    pytest /home/deathstar/code/Apostles/tests/test_coach_planning.py
"""

from __future__ import annotations

import asyncio
import os
from datetime import date, timedelta

import pytest

falkordb = pytest.importorskip("falkordb")

os.environ.setdefault("FALKOR_HOST", "localhost")

from app.config import settings  # noqa: E402
from app.grounding import coach_graph  # noqa: E402

HOST = os.environ.get("FALKOR_HOST", "localhost")
PORT = int(os.environ.get("FALKOR_PORT", "6379"))
# Derive from settings — forks override falkor_db_prefix (e.g. nyu_student_),
# and load_plan_facts resolves the graph through get_student_graph.
GRAPH_NAME = settings.falkor_db_prefix + "zz_plan_test_example_test"
EMAIL = "zz_plan_test@example.test"  # sanitises to GRAPH_NAME's suffix

TODAY = date.today()
DUE_SOON = (TODAY + timedelta(days=3)).isoformat()
DUE_LATER = (TODAY + timedelta(days=10)).isoformat()
DUE_PAST = (TODAY - timedelta(days=5)).isoformat()


def _run(coro):
    return asyncio.run(coro)


def _qwen_up() -> bool:
    import httpx
    try:
        r = httpx.get(os.environ.get("QWEN_URL", "http://172.17.0.1:8088/v1")
                      .rstrip("/") + "/models", timeout=3)
        return r.status_code == 200
    except Exception:
        return False


@pytest.fixture(scope="module")
def graph():
    try:
        client = falkordb.FalkorDB(host=HOST, port=PORT)
        g = client.select_graph(GRAPH_NAME)
        g.query("RETURN 1")
    except Exception as e:
        pytest.skip(f"FalkorDB unreachable at {HOST}:{PORT}: {e}")
    try:
        g.delete()
    except Exception:
        pass
    g = client.select_graph(GRAPH_NAME)
    g.query(
        """
        CREATE (c1:LMSCourse {lms_id: 'C1', code: 'PAT I'}),
               (c2:LMSCourse {lms_id: 'C2', code: 'DT I'}),
               // Populi assignments-index shape
               (a1:LMSAssignment {lms_id: 'A1', title: 'Covenant Essay',
                    due_date: $due_soon, points: 100, weight_pct: 25,
                    deliverable_kind: 'essay',
                    description_clean: 'Write 1500 words on covenant theology.'}),
               // agents-crawler shape; status 'open' (LMS-crawl vocabulary)
               // must NOT be filtered out — only explicit dropped/deleted are
               (a2:LMSAssignment {lms_id: 'A2', title: 'Reading Quiz 4',
                    due_date: $due_later, points_possible: 50, status: 'open',
                    submission_status: 'unsubmitted'}),
               // graded past work
               (a3:LMSAssignment {lms_id: 'A3', title: 'Midterm Reflection',
                    due_date: $due_past, points: 40,
                    submission_workflow: 'graded', submission_score: 88}),
               // dropped — must be excluded
               (a4:LMSAssignment {lms_id: 'A4', title: 'Dropped Task',
                    due_date: $due_soon, status: 'dropped'}),
               (c1)-[:HAS_ASSIGNMENT]->(a1),
               (c1)-[:HAS_ASSIGNMENT]->(a3),
               (c2)-[:HAS_ASSIGNMENT]->(a2),
               (c2)-[:HAS_ASSIGNMENT]->(a4)
        """,
        {"due_soon": DUE_SOON, "due_later": DUE_LATER, "due_past": DUE_PAST},
    )
    yield g
    g.delete()


# ── pure routing ─────────────────────────────────────────────────────────────

def test_route_after_classify_mapping():
    assert coach_graph.route_after_classify({"intent": "planning"}) == "load_plan_facts"
    assert coach_graph.route_after_classify({"intent": "content"}) == "retrieve"
    assert coach_graph.route_after_classify({}) == "retrieve"  # default = old path


def test_run_coach_never_caches_planning(monkeypatch):
    stored = []

    async def fake_resolve(_email):
        return [{"key": "coursework", "kind": "coursework"}], []

    class FakeGraph:
        async def ainvoke(self, _state):
            return {"result": {
                "ok": True, "answer": "plan", "citations": [], "references": [],
                "sections": [], "synthesis": "", "grounded": True,
                "abstained": False, "intent": "planning",
                "faithfulness": {"verdict": "faithful", "unsupported": []},
            }}

    async def fake_get(_key):
        return None

    async def fake_put(*a, **k):
        stored.append(a)

    from app.grounding import coach_cache
    monkeypatch.setattr(coach_graph, "_resolve_active", fake_resolve)
    monkeypatch.setattr(coach_graph, "_graph", lambda: FakeGraph())
    monkeypatch.setattr(coach_cache, "get", fake_get)
    monkeypatch.setattr(coach_cache, "put", fake_put)

    result = _run(coach_graph.run_coach(EMAIL, "what is due next?"))
    assert result["intent"] == "planning" and result["answer"] == "plan"
    assert stored == []          # planning answers must never be cached


# ── master-record facts node ─────────────────────────────────────────────────

def test_load_plan_facts_both_writer_shapes(graph):
    out = _run(coach_graph.load_plan_facts({"email": EMAIL}))
    block = out["context_blocks"]

    assert f"today is {TODAY.isoformat()}" in block
    # Populi shape: points + weight + kind + requirements
    assert '"Covenant Essay" (PAT I) — due ' + DUE_SOON in block
    assert "100 points" in block and "25% of course grade" in block
    assert "type: essay" in block
    assert "Write 1500 words on covenant theology." in block
    # Crawler shape: points_possible + submission_status coalesced
    assert '"Reading Quiz 4" (DT I) — due ' + DUE_LATER in block
    assert "50 points" in block and "submission: unsubmitted" in block
    # Graded past work is present but in the PAST section
    up, _, past = block.partition("PAST / SUBMITTED")
    assert "Covenant Essay" in up and "Midterm Reflection" in past
    assert "score 88" in past
    # Dropped assignments never appear
    assert "Dropped Task" not in block
    # Upcoming ordered soonest-first
    assert up.index("Covenant Essay") < up.index("Reading Quiz 4")
    # Citations link each upcoming assertion to its record
    ids = [c["chunk_id"] for c in out["citations"]]
    assert "assignment:A1" in ids and "assignment:A2" in ids
    assert all(c["kind"] == "assignment" for c in out["citations"])
    assert len(out["plan_facts"]) == 3


def test_load_plan_facts_empty_graph_routes_to_abstain(graph):
    empty_email = "zz_plan_empty@example.test"
    client = falkordb.FalkorDB(host=HOST, port=PORT)
    g = client.select_graph(settings.falkor_db_prefix + "zz_plan_empty_example_test")
    try:
        out = _run(coach_graph.load_plan_facts({"email": empty_email}))
        assert out["context_blocks"] == "" and out["plan_facts"] == []
        assert coach_graph.route_after_assemble(
            {"intent": "planning", **out}) == "abstain"
    finally:
        try:
            g.delete()
        except Exception:
            pass


# ── live-LLM layers ──────────────────────────────────────────────────────────

@pytest.mark.skipif(not _qwen_up(), reason="Qwen endpoint unreachable")
def test_classify_intent_live_qwen():
    planning = [
        "What should I focus on for my next assignment?",
        "What's due this week?",
        "Which of my assignments is worth the most points?",
    ]
    content = [
        "What does Ignatius say about the eucharist?",
        "Help me understand justification by faith.",
        "Explain the Nicene view of the Trinity.",
    ]
    for q in planning:
        out = _run(coach_graph.classify_intent({"question": q, "history": []}))
        assert out["intent"] == "planning", q
    for q in content:
        out = _run(coach_graph.classify_intent({"question": q, "history": []}))
        assert out["intent"] == "content", q


@pytest.mark.skipif(not _qwen_up(), reason="Qwen endpoint unreachable")
def test_planning_end_to_end_graph(graph):
    """Full graph run: real Qwen classify + generate, real HHEM gate if
    HHEM_URL is reachable (fail-open otherwise → real LLM judge)."""
    state = _run(coach_graph.build_graph().ainvoke({
        "email": EMAIL,
        "question": "What should I focus on for my next assignment?",
        "history": [], "top_k": 8, "retried": False, "retry_extra": "",
        # pre-resolved, as run_coach does — planning ignores corpus sources
        "sources": [{"key": "coursework", "kind": "coursework",
                     "label": "Coursework"}],
        "traditions": [],
    }))
    result = state.get("result") or {}
    assert result.get("intent") == "planning"
    assert result.get("answer"), "planning run produced no answer"
    ids = [c["chunk_id"] for c in result.get("citations", [])]
    assert "assignment:A1" in ids
    # The record's literal facts must surface in the prose.
    assert "Covenant Essay" in result["answer"]
    print("\n--- planning answer ---\n", result["answer"],
          "\n--- grounding:", result.get("grounding"),
          "faithfulness:", result.get("faithfulness"))
