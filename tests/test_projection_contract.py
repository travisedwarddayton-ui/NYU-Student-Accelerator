"""Acceptance tests for the universal :LMSChunk projection contract.

The platform's promise is that every graph node it reasons over is
findable via semantic retrieval through the canonical embed +
rerank path.  These tests fail if a future pipeline lands a new
node type without projecting it.

Driven by env var DIO_TEST_STUDENT_EMAIL — defaults to the seeded
fixture student.  Marked `slow` because each query is a Voyage
embed + rerank round-trip; not part of the unit-test PR gate, but
should be green nightly + before any retrieval-touching merge.

Run:
    DIO_TEST_STUDENT_EMAIL=ksm6079@nyu.edu pytest -m slow \\
        tests/test_projection_contract.py -v

The five contract queries (see app/graph/agent_projection.py + the
projection plan in commit 2ae1f44):

  Q  →  expected source_kind(s) in top-3
  ──────────────────────────────────────────────────
  when is my next exam?               syllabus_event
  where does song analysis meet?      syllabus_class_meeting
  what courses am I in?               lms_course
  what was my midterm grade?          lms_grade
  what books does my hip hop class    syllabus_external_meta
       require?
"""

from __future__ import annotations

import math
import os

import pytest

pytestmark = pytest.mark.slow


#
# Each query lists the set of source_kinds that *legitimately* answer it.
# Multiple kinds are listed because the platform deliberately has overlap:
# an exam date can come from a syllabus_event (extracted from PDF) OR from
# an lms_calendar_event (LMS feed) — both are valid answers and both flow
# through the same semantic-retrieval path.  The test passes as long as
# the top-5 includes any one of them, which proves the data is findable.
#
# If you ADD a new node type the platform should reason over, add a query
# here whose expected set is the new source_kind. Then run the test. If
# it fails, your new pipeline forgot to project — see
# app/graph/agent_projection.py.
#
CONTRACT_QUERIES: list[tuple[str, set[str]]] = [
    ("when is my next exam?",
        {"syllabus_event", "lms_calendar_event"}),
    ("where does song analysis class meet?",
        {"syllabus_class_meeting", "lms_calendar_event", "lms_chunk"}),
    ("what courses am I in?",
        {"lms_course"}),
    ("what was my midterm grade?",
        {"lms_grade"}),
    ("what books does my hip hop class require?",
        {"syllabus_external_meta", "syllabus_external"}),
]


def _student_email() -> str:
    return os.environ.get("DIO_TEST_STUDENT_EMAIL", "").strip() or pytest.skip(
        "DIO_TEST_STUDENT_EMAIL not set — see test docstring")


def _cos(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


@pytest.fixture(scope="module")
def retrievable_chunks():
    """Pull every chunk the chat agents can actually see.

    The retrieval pool isn't just projection chunks — it's every
    :LMSChunk with a voyage-3-large embedding, which is what
    semantic_search.py filters on.  Includes:
      * raw content chunks (PDFs / URL fetches)         source_kind=lms_chunk, syllabus_external
      * is_projection=true chunks (structured nodes)    source_kind=lms_course, lms_grade, syllabus_event, …
    Both flow through the same retrieval path, so the test pool
    matches what an agent actually sees.
    """
    from app.neo4j_driver import get_student_graph
    email = _student_email()
    graph = get_student_graph(email)
    rows = graph.query(
        "MATCH (k:LMSChunk) "
        "WHERE k.embedding_model = 'voyage-3-large' "
        "RETURN k.id, k.text, k.embedding, "
        "       coalesce(k.source_kind, 'lms_chunk') AS kind"
    ).result_set
    if not rows:
        pytest.skip(f"no retrievable chunks for {email} — pipelines may "
                    "not have run yet")
    return [
        {"id": r[0], "text": r[1] or "", "embedding": r[2] or [],
         "kind": r[3] or ""}
        for r in rows
    ]


@pytest.mark.parametrize("query, expected_kinds", CONTRACT_QUERIES,
                         ids=[q for q, _ in CONTRACT_QUERIES])
def test_projection_retrieval(retrievable_chunks, query, expected_kinds):
    """Top-5 after cosine→rerank must include ≥1 chunk of the expected
    kind.  Pool: top-50 cosine then rerank-2.5.

    This is the trust contract from the engineering plan: if it fails,
    a node type the platform reasons over has been written without a
    projection — find the pipeline that wrote it and add a project()
    call in its write step.
    """
    from app.graph.embedder import embed_text
    from app.graph import reranker

    qvec = embed_text(query, input_type="query")
    scored = sorted(
        ({"id": c["id"], "text": c["text"], "kind": c["kind"],
          "cos": _cos(qvec, c["embedding"])} for c in retrievable_chunks),
        key=lambda x: x["cos"], reverse=True,
    )[:50]
    rr_scores = reranker.score(query, [s["text"] for s in scored])
    for s, r in zip(scored, rr_scores):
        s["rr"] = r
    scored.sort(key=lambda s: s["rr"], reverse=True)

    top5 = scored[:5]
    top_kinds = {s["kind"] for s in top5}
    assert top_kinds & expected_kinds, (
        f"\nQuery: {query!r}\n"
        f"Expected one of {expected_kinds} in top-5, got {top_kinds}\n"
        f"Top-5:\n"
        + "\n".join(f"  rr={s['rr']:.3f}  [{s['kind']}]  {s['text'][:90]}"
                    for s in top5)
        + "\n\n→ Likely a pipeline wrote nodes of the expected kind "
        "without projecting them. See app/graph/agent_projection.py."
    )
