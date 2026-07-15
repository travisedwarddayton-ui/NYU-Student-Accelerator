"""Re-embed every text-bearing node in every student graph with the
current embedder (app.graph.embedder.VECTOR_DIMENSIONS).

Touches: LMSChunk, LMSAnnouncement, LMSDiscussion, LMSAssignment.
Idempotent: re-running picks up where it left off via the
`n.embedding_model` marker so already-fresh rows are skipped.

Use after swapping MODEL_NAME in app/graph/embedder.py — otherwise
question-embeddings will mismatch chunk embeddings on dim, and cosine
retrieval will silently return zeros.

Run from inside the web container:
    docker compose exec web python -m scripts.reembed_all
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Iterable

# Make sure the app module is on sys.path when run with `-m`.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.graph.embedder import (  # noqa: E402
    embed_texts,
    MODEL_NAME,
    VECTOR_DIMENSIONS,
)
from app.neo4j_driver import get_student_graph  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
logger = logging.getLogger("reembed_all")


# Each entry: (label, text-fields-coalesced-cypher, identifying-key).
# The text expression is what the embedder sees. The key is what we
# MATCH on to write the embedding back.
NODE_SPECS = [
    {
        "label": "LMSChunk",
        "text_expr": "coalesce(n.text, '')",
        "key_expr": "n.id",
    },
    {
        "label": "LMSAnnouncement",
        "text_expr": "coalesce(n.title, '') + ' | ' + coalesce(n.body, '')",
        "key_expr": "n.lms_id",
    },
    {
        "label": "LMSDiscussion",
        "text_expr": "coalesce(n.title, '') + ' | ' + coalesce(n.body, '')",
        "key_expr": "n.lms_id",
    },
    {
        "label": "LMSAssignment",
        # Assignments have html_body / description / title — fold whatever's there.
        "text_expr": ("coalesce(n.title, '') + ' | ' + "
                      "coalesce(n.description, '') + ' | ' + "
                      "coalesce(n.body_plain, '')"),
        "key_expr": "n.lms_id",
    },
    {
        "label": "LMSResource",
        # Resources span syllabi, slide decks, PDFs — title + summary is
        # the canonical embed body. resource_id (or id) is the stable key.
        "text_expr": "coalesce(n.title, '') + ' | ' + coalesce(n.summary, '')",
        "key_expr": "coalesce(n.resource_id, n.id)",
    },
]


def list_student_graphs() -> list[str]:
    """Read FalkorDB's `GRAPH.LIST` to find every per-student graph."""
    import redis
    cli = redis.Redis(host=os.environ.get("FALKORDB_HOST", "falkordb"),
                       port=int(os.environ.get("FALKORDB_PORT", "6379")),
                       decode_responses=True)
    names = cli.execute_command("GRAPH.LIST")
    return [n for n in names if n.startswith("student_")]


def _student_email_from_graph_name(name: str) -> str:
    # student_ksm6079_nyu_edu → ksm6079@nyu.edu (one @ at the first underscore
    # after the netid). FalkorDB key-safe transform inverted heuristically.
    body = name[len("student_"):]
    if "_" not in body:
        return body
    head, tail = body.split("_", 1)
    return head + "@" + tail.replace("_", ".")


def reembed_label(graph, spec: dict, batch_size: int = 32,
                  refresh: bool = False) -> int:
    """Re-embed every node of one label that's missing or stale."""
    label = spec["label"]
    text_expr = spec["text_expr"]
    key_expr = spec["key_expr"]

    where_clauses = [f"{text_expr} <> ''"]
    if not refresh:
        # NULL <> 'x' is NULL (not TRUE) in Cypher, so use coalesce —
        # otherwise the existing-but-pre-tag nodes get silently skipped.
        where_clauses.append(
            f"coalesce(n.embedding_model, '') <> '{MODEL_NAME}'"
        )
    where = " AND ".join(where_clauses)

    fetch_cypher = (
        f"MATCH (n:{label}) WHERE {where} "
        f"RETURN {key_expr} AS k, {text_expr} AS t "
        f"LIMIT $lim"
    )
    written = 0
    batch_n = 0
    while True:
        rows = graph.query(fetch_cypher, {"lim": batch_size}).result_set
        if not rows:
            print(f"[{label}] fetch empty — done", flush=True)
            break
        keys = [r[0] for r in rows if r[0] is not None]
        texts = [(r[1] or "").strip() for r in rows if r[0] is not None]
        pairs = [(k, t) for k, t in zip(keys, texts) if t]
        if not pairs:
            print(f"[{label}] all texts empty — done", flush=True)
            break
        keys, texts = zip(*pairs)
        batch_n += 1
        print(f"[{label}] batch {batch_n}: fetched {len(rows)} rows, "
              f"{len(keys)} non-empty, embedding…", flush=True)
        vecs = embed_texts(list(texts))
        # Write back one at a time (FalkorDB doesn't UNWIND well with vectors)
        for k, v in zip(keys, vecs):
            try:
                res = graph.query(
                    f"MATCH (n:{label}) WHERE {key_expr} = $k "
                    f"SET n.embedding = $v, n.embedding_model = $m "
                    f"RETURN count(n) AS hit",
                    {"k": k, "v": v, "m": MODEL_NAME},
                )
                hit = res.result_set[0][0] if res.result_set else 0
                if hit > 0:
                    written += 1
                else:
                    logger.warning("write MISSED (no match) for %s key=%r",
                                   label, str(k)[:80])
            except Exception as e:
                logger.warning("write FAILED for %s/%s: %s",
                               label, str(k)[:60], e)
        print(f"[{label}] batch {batch_n}: wrote {written} cumulative",
              flush=True)
        # If we got fewer than batch_size, we're done.
        if len(rows) < batch_size:
            print(f"[{label}] last batch — done", flush=True)
            break
    return written


def reembed_student(email: str, refresh: bool = False) -> dict:
    graph = get_student_graph(email)
    out = {}
    for spec in NODE_SPECS:
        n = reembed_label(graph, spec, refresh=refresh)
        out[spec["label"]] = n
        logger.info("[%s] %s: %d re-embedded", email, spec["label"], n)
    return out


def main(argv: list[str]) -> int:
    refresh = "--refresh" in argv
    student_filter = next((a for a in argv if a.startswith("--email=")), None)
    if student_filter:
        emails = [student_filter[len("--email="):]]
    else:
        emails = [
            _student_email_from_graph_name(g)
            for g in list_student_graphs()
        ]
    logger.info("Re-embedding %d student graph(s) with model=%s dim=%d (refresh=%s)",
                len(emails), MODEL_NAME, VECTOR_DIMENSIONS, refresh)
    totals: dict[str, int] = {}
    for email in emails:
        result = reembed_student(email, refresh=refresh)
        for k, v in result.items():
            totals[k] = totals.get(k, 0) + v
    logger.info("DONE. Totals across all students: %s", totals)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
