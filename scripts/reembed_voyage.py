"""One-shot Voyage reembed — bypasses the buggy iterative fetch in
scripts/reembed_all.py.

Pulls the COMPLETE list of pending (id, text) pairs in one query per
label, embeds in 128-batches against Voyage, writes each row with
inline verification. No re-fetch loop, no snapshot reuse, no silent
write swallowing.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.graph.embedder import embed_texts, MODEL_NAME  # noqa: E402
from app.neo4j_driver import get_student_graph  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                    force=True)
log = logging.getLogger("reembed_voyage")


SPECS = [
    {"label": "LMSChunk",
     "text_expr": "coalesce(n.text, '')",
     "key_expr": "n.id"},
    {"label": "LMSAnnouncement",
     "text_expr": "coalesce(n.title,'') + ' | ' + coalesce(n.body,'')",
     "key_expr": "n.lms_id"},
    {"label": "LMSDiscussion",
     "text_expr": "coalesce(n.title,'') + ' | ' + coalesce(n.body,'')",
     "key_expr": "n.lms_id"},
    {"label": "LMSAssignment",
     "text_expr": ("coalesce(n.title,'') + ' | ' + coalesce(n.description,'') "
                   "+ ' | ' + coalesce(n.body_plain,'')"),
     "key_expr": "n.lms_id"},
    {"label": "LMSResource",
     "text_expr": "coalesce(n.title,'') + ' | ' + coalesce(n.summary,'')",
     "key_expr": "coalesce(n.resource_id, n.id)"},
]


def reembed_label(graph, spec: dict, batch: int = 128) -> dict:
    label, text_expr, key_expr = spec["label"], spec["text_expr"], spec["key_expr"]
    log.info("[%s] fetching all pending…", label)
    rows = graph.query(
        f"MATCH (n:{label}) "
        f"WHERE {text_expr} <> '' "
        f"  AND coalesce(n.embedding_model, '') <> '{MODEL_NAME}' "
        f"RETURN {key_expr} AS k, {text_expr} AS t"
    ).result_set
    pairs = [(r[0], (r[1] or "").strip()) for r in rows
             if r[0] is not None and (r[1] or "").strip()]
    total = len(pairs)
    log.info("[%s] %d pending", label, total)
    if not pairs:
        return {"label": label, "total": 0, "written": 0, "skipped": 0}

    written = 0
    skipped = 0
    for i in range(0, total, batch):
        chunk = pairs[i : i + batch]
        keys = [p[0] for p in chunk]
        texts = [p[1] for p in chunk]
        vecs = embed_texts(texts)
        for k, v in zip(keys, vecs):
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
                skipped += 1
        log.info("[%s] %d/%d (written=%d, skipped=%d)",
                 label, min(i + batch, total), total, written, skipped)
    return {"label": label, "total": total, "written": written, "skipped": skipped}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", required=True)
    ap.add_argument("--labels", default=",".join(s["label"] for s in SPECS),
                    help="comma-separated label list (default: all)")
    args = ap.parse_args()

    only = set(args.labels.split(","))
    graph = get_student_graph(args.email)
    results = []
    for spec in SPECS:
        if spec["label"] not in only:
            continue
        try:
            r = reembed_label(graph, spec)
        except Exception as e:
            log.exception("[%s] FAILED top-level: %s", spec["label"], e)
            r = {"label": spec["label"], "error": str(e)}
        results.append(r)

    log.info("=== SUMMARY ===")
    for r in results:
        log.info("  %s", r)


if __name__ == "__main__":
    main()
