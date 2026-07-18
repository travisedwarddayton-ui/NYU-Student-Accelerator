"""Integration tests for app.graph.knn against a real FalkorDB.

Seeds a scratch student graph (student_zz_knn_test_example_test) with a
known shape — one course reached via HAS_RESOURCE, one via
HAS_MODULE→HAS_ITEM, one orphan resource, one assignment linked to a
concept — plus deterministic 4096-d embeddings, then checks every scope
of retrieve() in both semantic and lexical mode against a brute-force
cosine baseline.

Needs a reachable FalkorDB: set FALKOR_HOST / FALKOR_PORT (defaults
localhost:6379). Skips cleanly when the DB is unreachable.
"""

from __future__ import annotations

import asyncio
import math
import os

import pytest

falkordb = pytest.importorskip("falkordb")

from app.graph import knn  # noqa: E402

DIM = 4096
GRAPH_NAME = "student_zz_knn_test_example_test"
HOST = os.environ.get("FALKOR_HOST", "localhost")
PORT = int(os.environ.get("FALKOR_PORT", "6379"))


def _axis(i: int, scale: float = 1.0) -> list[float]:
    v = [0.0] * DIM
    v[i] = scale
    return v


# chunk id → (axis, text)
CHUNKS = {
    "ch1": (0, "The covenant of grace binds Israel to the promise."),
    "ch2": (1, "Module reading on the exodus narrative and wilderness."),
    "ch3": (2, "Orphan resource text about unrelated library policies."),
    "ch4": (3, "Assignment brief: essay on covenant theology sources."),
}

# Query vector weights → expected semantic order ch1 > ch2 > ch4 > ch3.
QV_WEIGHTS = {0: 0.9, 1: 0.5, 3: 0.3, 2: 0.1}


def _query_vector() -> list[float]:
    v = [0.0] * DIM
    for axis, w in QV_WEIGHTS.items():
        v[axis] = w
    return v


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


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
        pass  # didn't exist
    g = client.select_graph(GRAPH_NAME)

    g.query(
        "CREATE VECTOR INDEX FOR (n:LMSChunk) ON (n.embedding) "
        f"OPTIONS {{dimension: {DIM}, similarityFunction: 'cosine'}}"
    )
    g.query("""
        CREATE (c:LMSCourse {lms_id: 'C1', code: 'TST'}),
               (m:LMSModule {lms_id: 'M1'}),
               (r1:LMSResource {resource_id: 'R1', title: 'Covenant Reader'}),
               (r2:LMSResource {resource_id: 'R2', name: 'Exodus Notes'}),
               (r3:LMSResource {resource_id: 'R3', title: 'Orphan Doc'}),
               (a1:LMSAssignment {lms_id: 'A1', course_lms_id: 'C1',
                                  title: 'Covenant Essay'}),
               (k1:LMSConcept {name_key: 'covenant',
                               student_email: 'zz@test'}),
               (c)-[:HAS_RESOURCE]->(r1),
               (c)-[:HAS_MODULE]->(m)-[:HAS_ITEM]->(r2),
               (c)-[:HAS_ASSIGNMENT]->(a1),
               (a1)-[:MENTIONS]->(k1),
               (r1)-[:MENTIONS]->(k1)
    """)
    for cid, (axis, text) in CHUNKS.items():
        parent = {"ch1": "R1", "ch2": "R2", "ch3": "R3"}.get(cid)
        if parent:
            match = ("MATCH (p:LMSResource {resource_id: $pid}) ")
            params = {"pid": parent}
        else:
            match = ("MATCH (p:LMSAssignment {lms_id: 'A1'}) ")
            params = {}
        g.query(
            match
            + "CREATE (n:LMSChunk {id: $cid, text: $text}) "
              "SET n.embedding = vecf32($v) "
              "CREATE (p)-[:HAS_CHUNK]->(n)",
            {**params, "cid": cid, "text": text, "v": _axis(axis)},
        )
    assert g.query("MATCH (n:LMSChunk) RETURN count(n)").result_set[0][0] == 4

    yield g
    g.delete()


def _run(coro):
    return asyncio.run(coro)


def test_semantic_all_scope_matches_bruteforce(graph):
    qv = _query_vector()
    rows, mode = _run(knn.retrieve(graph, query_text="", k=4, query_vec=qv))
    assert mode == "semantic"
    got = [r["id"] for r in rows]

    expected = sorted(
        CHUNKS, key=lambda c: _cosine(qv, _axis(CHUNKS[c][0])), reverse=True)
    assert got == expected == ["ch1", "ch2", "ch4", "ch3"]
    # Semantic score is 1 − cosine distance == cosine similarity here.
    for r in rows:
        want = _cosine(qv, _axis(CHUNKS[r["id"]][0]))
        assert abs(r["score"] - want) < 1e-3
    # Row furniture: title from coalesce(title, name), course via any path.
    by_id = {r["id"]: r for r in rows}
    assert by_id["ch1"]["title"] == "Covenant Reader"
    assert by_id["ch2"]["title"] == "Exodus Notes"
    assert by_id["ch1"]["course_code"] == "TST"
    assert by_id["ch2"]["course_code"] == "TST"   # via HAS_MODULE→HAS_ITEM
    assert by_id["ch3"]["course_code"] is None    # orphan


def test_semantic_course_scope_excludes_orphan(graph):
    rows, mode = _run(knn.retrieve(
        graph, query_text="", k=4, query_vec=_query_vector(),
        course_lms_id="C1"))
    assert mode == "semantic"
    assert [r["id"] for r in rows] == ["ch1", "ch2", "ch4"]
    assert all(r["course_code"] == "TST" for r in rows)


def test_semantic_assignment_scope_own_plus_concept_siblings(graph):
    rows, mode = _run(knn.retrieve(
        graph, query_text="", k=4, query_vec=_query_vector(),
        assignment_lms_id="A1"))
    assert mode == "semantic"
    # Own chunk (ch4) + concept-linked same-course sibling (ch1 via r1).
    assert sorted(r["id"] for r in rows) == ["ch1", "ch4"]


def test_semantic_resource_scope_single_material(graph):
    rows, mode = _run(knn.retrieve(
        graph, query_text="", k=4, query_vec=_query_vector(),
        resource_id="R1"))
    assert mode == "semantic"
    assert [r["id"] for r in rows] == ["ch1"]

    # An assignment addressed by lms_id works through the same scope.
    rows, _ = _run(knn.retrieve(
        graph, query_text="", k=4, query_vec=_query_vector(),
        resource_id="A1"))
    assert [r["id"] for r in rows] == ["ch4"]
    assert rows[0]["source"] == "LMSAssignment"


def test_semantic_concept_scope(graph):
    rows, mode = _run(knn.retrieve(
        graph, query_text="", k=4, query_vec=_query_vector(),
        concept_name_key="covenant", student_email="zz@test"))
    assert mode == "semantic"
    assert sorted(r["id"] for r in rows) == ["ch1", "ch4"]

    # Wrong student email → belt-and-suspenders filter yields nothing
    # semantic; lexical also scoped out → 'none'.
    rows, mode = _run(knn.retrieve(
        graph, query_text="covenant grace", k=4, query_vec=_query_vector(),
        concept_name_key="covenant", student_email="other@test"))
    assert rows == [] and mode == "none"


def test_lexical_fallback_when_embedder_away(graph, monkeypatch):
    async def _no_vec(_text):
        return None
    monkeypatch.setattr(knn, "_query_vec", _no_vec)

    rows, mode = _run(knn.retrieve(
        graph, query_text="the covenant of grace in israel", k=4))
    assert mode == "lexical"
    assert rows[0]["id"] == "ch1"          # unigrams + bigram hits
    assert rows[0]["score"] > 0

    # Stopword-only question → no terms → honest ([], 'none').
    rows, mode = _run(knn.retrieve(graph, query_text="why", k=4))
    assert rows == [] and mode == "none"


def test_lexical_scoped(graph, monkeypatch):
    async def _no_vec(_text):
        return None
    monkeypatch.setattr(knn, "_query_vec", _no_vec)

    rows, mode = _run(knn.retrieve(
        graph, query_text="covenant essay theology", k=4,
        assignment_lms_id="A1"))
    assert mode == "lexical"
    assert sorted(r["id"] for r in rows) == ["ch1", "ch4"]
