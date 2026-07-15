"""One-shot re-embedder: bring all :LMSChunk vectors to 768d Jina Code v2.

The first version of the material extractor used the local 384d MiniLM
embedder via /api/embed.  We've since switched chunk embeddings to the
workbench's Jina Code v2 server (768d) so chunks live in the same vector
space as the FalkorDB memory graph.  This script back-fills every chunk
whose embedding isn't already 768d.

Idempotent — safe to run multiple times.  Skips chunks that are already
at the target dimension.

Usage:
    docker exec pac-student-platform-web-1 python /app/scripts/reembed_chunks_to_jina.py
"""

from __future__ import annotations

import os
import sys
import time

import httpx

sys.path.insert(0, "/app")
from app.neo4j_driver import get_neo4j

JINA_EMBED_URL = os.environ.get("JINA_EMBED_URL", "http://172.17.0.1:8089/v1/embeddings")
JINA_EMBED_MODEL = os.environ.get("JINA_EMBED_MODEL", "jina-code-v2")
TARGET_DIM = 768
BATCH = 16


def _embed(texts: list[str]) -> list[list[float]]:
    with httpx.Client(timeout=120) as c:
        r = c.post(JINA_EMBED_URL,
                   json={"model": JINA_EMBED_MODEL, "input": texts})
        r.raise_for_status()
        data = r.json()
    return [d["embedding"] for d in data.get("data", [])]


def main() -> None:
    driver = get_neo4j()
    # 1. Inventory
    with driver.session() as s:
        total = s.run(
            "MATCH (k:LMSChunk) RETURN count(k) AS n"
        ).single()["n"]
        wrong_dim = s.run(
            "MATCH (k:LMSChunk) "
            "WHERE k.embedding IS NULL OR size(k.embedding) <> $dim "
            "RETURN count(k) AS n",
            dim=TARGET_DIM,
        ).single()["n"]
    print(f"[inventory] total chunks={total}  needing re-embed={wrong_dim}  target_dim={TARGET_DIM}")
    if wrong_dim == 0:
        print("[done] all chunks already at target dim — nothing to do")
        return

    processed = 0
    while True:
        # 2. Pull one batch at a time so we don't load the whole graph into RAM
        with driver.session() as s:
            rows = s.run(
                """
                MATCH (k:LMSChunk)
                WHERE k.embedding IS NULL OR size(k.embedding) <> $dim
                RETURN k.id AS id, k.text AS text
                LIMIT $batch
                """,
                dim=TARGET_DIM, batch=BATCH,
            ).data()
        if not rows:
            break
        ids = [r["id"] for r in rows]
        texts = [r["text"] or "" for r in rows]
        # Replace empties with a placeholder so the embed server doesn't choke
        texts = [t if t.strip() else "(empty)" for t in texts]

        try:
            vecs = _embed(texts)
        except Exception as e:
            print(f"[error] embed batch failed: {e} — sleeping 10s and retrying")
            time.sleep(10)
            continue

        if len(vecs) != len(ids):
            print(f"[error] dim mismatch: got {len(vecs)} vecs for {len(ids)} ids — aborting")
            break

        # 3. Write back
        with driver.session() as s:
            s.run(
                """
                UNWIND $items AS it
                MATCH (k:LMSChunk {id: it.id})
                SET k.embedding = it.vec, k.embedding_model = $model
                """,
                items=[{"id": ids[i], "vec": vecs[i]} for i in range(len(ids))],
                model=JINA_EMBED_MODEL,
            )
        processed += len(ids)
        print(f"[progress] re-embedded {processed}/{wrong_dim}")

    # 4. Final report
    with driver.session() as s:
        good = s.run(
            "MATCH (k:LMSChunk) WHERE size(k.embedding) = $dim RETURN count(k) AS n",
            dim=TARGET_DIM,
        ).single()["n"]
        bad = s.run(
            "MATCH (k:LMSChunk) WHERE k.embedding IS NULL OR size(k.embedding) <> $dim "
            "RETURN count(k) AS n",
            dim=TARGET_DIM,
        ).single()["n"]
    print(f"[done] at_target_dim={good}  still_off={bad}")


if __name__ == "__main__":
    main()
