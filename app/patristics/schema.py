"""patristic_data — the shared Patristics corpus schema.

A large, SHARED reference corpus of the Church Fathers that every student queries
from and that grounds paper drafts (the "totality of information we have"). It
lives in its OWN FalkorDB graph, ``patristic_data``, separate from the
per-student graphs.

Why not student-isolated? Student isolation is a hard rule for *student* data —
formation, coursework, identity. The Patristics corpus is a shared *library*
(reference material, read-only to students); isolating a copy per student would
be wrong (and unscalable at "huge database" size). So it is one shared graph,
queried read-only.

Graph shape
-----------
  (:Father {slug, name, epithet, tradition, region, born, died, era, bio})
        -[:WROTE]->
  (:Work {slug, title, father_slug, genre, language, composed,
          edition, translator, source, source_url})
        -[:HAS_CHUNK]->
  (:PatristicChunk {id, work_slug, father_slug, ordinal, ref,
                    text, embedding, dim, model})

  ref   canonical citation locus, e.g. "Ign. Eph. 5.2" — so a paper can cite the
        Father, not just "course material".

The PatristicChunk vector index uses the SAME embedding model/dim as the
student course chunks (see app.populi.embed_materials.EMBED_DIM) so a single
query vector ranks across BOTH corpora — that is what makes "grounded on the
totality" one retrieval, not two.
"""
from __future__ import annotations

import logging
import re

from app.neo4j_driver import falkor_client

logger = logging.getLogger(__name__)

GRAPH_NAME = "patristic_data"


def graph(graph_name: str | None = None):
    """A shared corpus graph (read-mostly; ingestion writes here). Defaults to
    the Eastern Patristics corpus; pass ``graph_name`` (e.g. ``western_data`` or
    an institution corpus) to target another same-shape corpus."""
    return falkor_client.select_graph(graph_name or GRAPH_NAME)


CORPUS_GRAPHS = (GRAPH_NAME, "western_data")


def ensure_corpus_indexes() -> None:
    """Idempotently (re)assert the corpus graphs' derived indexes: full-text on
    PatristicChunk.text and Father.category. FalkorDB indexes live only in graph
    memory + the last RDB save, so a crash that reloads an older dump silently
    drops them (2026-07-11: an OOM rollback ate the FT index and every probe
    degraded to an 8s label scan for two days). Called at boot; a missing FT
    index kicks off an async background build and returns immediately."""
    for gname in CORPUS_GRAPHS:
        g = graph(gname)
        for q in ("CALL db.idx.fulltext.createNodeIndex('PatristicChunk', 'text')",
                  "CREATE INDEX FOR (f:Father) ON (f.category)"):
            try:
                g.query(q)
                logger.info("[patristic] index ensured on %s: %s", gname, q)
            except Exception as e:
                msg = str(e).lower()
                if "already" not in msg:  # duplicate-create is the healthy case
                    logger.warning("[patristic] index ensure failed on %s: %s", gname, e)


def _embed_dim() -> int:
    # Single source of truth: match the student-chunk embedder so cross-corpus
    # cosine is comparable. Follows the co-residence migration automatically.
    try:
        from app.populi.embed_materials import EMBED_DIM
        return int(EMBED_DIM)
    except Exception:
        return 1024


def init_schema() -> dict:
    """Create indexes + the PatristicChunk vector index (idempotent)."""
    g = graph()
    made = []
    for stmt in (
        "CREATE INDEX FOR (f:Father) ON (f.slug)",
        "CREATE INDEX FOR (w:Work) ON (w.slug)",
        "CREATE INDEX FOR (k:PatristicChunk) ON (k.id)",
        "CREATE INDEX FOR (k:PatristicChunk) ON (k.work_slug)",
    ):
        try:
            g.query(stmt)
            made.append(stmt.split("ON")[-1].strip())
        except Exception:
            pass
    dim = _embed_dim()
    try:
        g.query("CREATE VECTOR INDEX FOR (k:PatristicChunk) ON (k.embedding) "
                f"OPTIONS {{dimension:{dim}, similarityFunction:'cosine'}}")
        made.append(f"vector({dim})")
    except Exception:
        pass
    return {"graph": GRAPH_NAME, "indexes": made, "embed_dim": dim}


def upsert_father(father: dict) -> None:
    g = graph()
    g.query(
        """
        MERGE (f:Father {slug:$slug})
        SET f.name=$name, f.epithet=$epithet, f.tradition=$tradition,
            f.region=$region, f.born=$born, f.died=$died, f.era=$era, f.bio=$bio
        """,
        {"slug": father["slug"], "name": father.get("name", ""),
         "epithet": father.get("epithet", ""), "tradition": father.get("tradition", ""),
         "region": father.get("region", ""), "born": father.get("born", ""),
         "died": father.get("died", ""), "era": father.get("era", ""),
         "bio": father.get("bio", "")})


def upsert_work(work: dict) -> None:
    g = graph()
    g.query(
        """
        MERGE (w:Work {slug:$slug})
        SET w.title=$title, w.father_slug=$father_slug, w.genre=$genre,
            w.language=$language, w.composed=$composed, w.edition=$edition,
            w.translator=$translator, w.source=$source, w.source_url=$source_url
        WITH w
        MATCH (f:Father {slug:$father_slug})
        MERGE (f)-[:WROTE]->(w)
        """,
        {"slug": work["slug"], "title": work.get("title", ""),
         "father_slug": work["father_slug"], "genre": work.get("genre", ""),
         "language": work.get("language", ""), "composed": work.get("composed", ""),
         "edition": work.get("edition", ""), "translator": work.get("translator", ""),
         "source": work.get("source", ""), "source_url": work.get("source_url", "")})


def upsert_chunks(work_slug: str, father_slug: str, chunks: list[dict]) -> int:
    """chunks: [{ordinal, ref, text, embedding(optional), model(optional)}]."""
    if not chunks:
        return 0
    g = graph()
    dim = _embed_dim()
    payload = [{"id": f"{work_slug}:{c['ordinal']}", "ordinal": c["ordinal"],
                "ref": c.get("ref", ""), "text": c.get("text", ""),
                "vec": c.get("embedding"), "model": c.get("model", "")}
               for c in chunks]
    # write text first (always), embeddings only when present (fail-open)
    g.query(
        """
        MATCH (w:Work {slug:$ws})
        UNWIND $chunks AS ch
        MERGE (w)-[:HAS_CHUNK]->(k:PatristicChunk {id: ch.id})
        SET k.work_slug=$ws, k.father_slug=$fs, k.ordinal=ch.ordinal,
            k.ref=ch.ref, k.text=ch.text
        """,
        {"ws": work_slug, "fs": father_slug, "chunks": payload})
    with_vec = [p for p in payload if p["vec"]]
    if with_vec:
        g.query(
            """
            UNWIND $chunks AS ch
            MATCH (k:PatristicChunk {id: ch.id})
            SET k.embedding = vecf32(ch.vec), k.dim=$dim, k.model=ch.model
            """,
            {"chunks": with_vec, "dim": dim})
    return len(payload)


async def ingest_chunks(
    work_slug: str,
    father_slug: str,
    chunks: list[dict],
    *,
    extract: bool = True,
    tradition: str = "eastern_orthodox",
) -> dict:
    """Ingest patristic chunks AND build their concept layer in one call.

    This is the entrypoint new-material loaders should use instead of
    ``upsert_chunks`` directly, so concept extraction runs AUTOMATICALLY on every
    ingest (parity with the coursework path). Both halves are idempotent:
      * upsert MERGEs each chunk by id (re-ingest overwrites text, no dupes);
      * extraction is guarded by the per-chunk content hash (unchanged text is
        skipped without re-hitting the LLM), so re-ingesting identical material
        is a cheap no-op.
    Returns ``{"upserted": n, "extraction": <sweep summary or None>}``.
    """
    n = upsert_chunks(work_slug, father_slug, chunks)
    result: dict = {"upserted": n, "extraction": None}
    if extract and chunks:
        # pass the exact ids we just wrote; the hash-guard makes this idempotent
        from app.patristics.extraction import sweep
        ids = [f"{work_slug}:{c['ordinal']}" for c in chunks]
        result["extraction"] = await sweep(chunk_ids=ids, tradition=tradition)
    return result


# shelf filter fragments (see app.patristics.shelves): a lens searches the
# authority shelves (plus not-yet-classified authors, so nothing silently
# vanishes mid-classification); a context shelf searches ONLY its category.
_AUTH_CATS = ["patristic", "liturgical", "scripture_adjacent"]


def _cat_where(category: str | None) -> tuple[str, str, dict]:
    """(early_fragment, late_fragment, params). A shelf filters EARLY (its
    small author set shrinks the whole scan); the authority filter runs LATE
    — only on rows that already scored — because an IS-NULL/IN disjunction
    evaluated across 637k chunks times the query out."""
    if category:
        return "AND f.category = $fcat ", "", {"fcat": category}
    return ("", "AND (f.category IS NULL OR f.category IN $fauth) ",
            {"fauth": _AUTH_CATS})


def _rerank_coverage(terms: list[str], cands: list[dict], k: int) -> list[dict]:
    """Coverage-first re-rank of a full-text candidate pool.

    RediSearch scores an OR query by raw term frequency, so a passage saturated
    with a ubiquitous query word ("sacrament") outranks the on-point passage that
    also matches the rare discriminating word ("confession"). This re-rank makes
    the PRIMARY key the count of DISTINCT query terms a passage matches, so a
    passage covering {sacrament, confession} beats one covering only {sacrament}
    however many times it repeats it. Per-term frequency is capped (saturated) so
    it can only break ties, never dominate; the original FT score is the final
    tiebreak. No extra DB query — computed from the candidate texts in hand, so it
    scales to any corpus size. General: helps every query where a common query
    word would otherwise drown the rare one that identifies the right passage."""
    if not terms or not cands:
        return cands[:k]

    def _score(c: dict) -> tuple:
        lt = (c.get("text") or "").lower()
        matched = [t for t in terms if t in lt]
        coverage = len(matched)
        sat_tf = sum(min(lt.count(t), 3) for t in matched)   # capped: ties only
        return (coverage, sat_tf, c.get("score") or 0.0)

    return sorted(cands, key=_score, reverse=True)[:k]


def _fulltext_search(query: str, k: int, graph_name: str | None,
                     category: str | None) -> list[dict] | None:
    """RediSearch full-text path — milliseconds instead of a 637k-chunk scan.
    Returns None when the FT index is absent/still building (caller falls
    back to the scan) — never an empty result masquerading as an answer."""
    terms = re.findall(r"[A-Za-z\u0370-\u03ff\u1f00-\u1fff]{3,}", query)
    if not terms:
        return None
    # Coverage re-rank must count only CONTENT terms \u2014 stopwords ("the", "what",
    # "why") are in every chunk and would saturate coverage, hiding the rare
    # discriminating word. Reuse the paper-grounding stopword-filtered unigrams;
    # fall back to the raw terms only if filtering leaves nothing.
    from app.homework.paper_grounding import _terms as _content_terms
    content_uni, _content_bi = _content_terms(query)
    uniq_terms = content_uni or list(dict.fromkeys(t.lower() for t in terms))
    ftq = "|".join(uniq_terms)
    _early, _late, _cp = _cat_where(category)
    # Fetch a WIDE candidate pool: RediSearch ranks an OR query by raw term
    # frequency, so a chunk saturated with a ubiquitous query word ("sacrament")
    # outranks the on-point chunk that also matches the rare discriminating word
    # ("confession"). Re-ranking coverage-first (below) needs the on-point chunks
    # to be present, so pull far more than k before re-ranking.
    wide = max(48, k * 8)
    try:
        res = graph(graph_name).query(
            """
            CALL db.idx.fulltext.queryNodes('PatristicChunk', $q) YIELD node, score
            MATCH (f:Father)-[:WROTE]->(w:Work)-[:HAS_CHUNK]->(node)
            WHERE true """ + _early + _late + """
            RETURN node.text AS text, f.name AS father, w.title AS work,
                   node.ref AS ref, score
            ORDER BY score DESC LIMIT $wide
            """, {"q": ftq, "wide": wide, **_cp})
    except Exception as e:
        logger.debug("[patristic] fulltext unavailable (%s) — scan fallback", e)
        return None
    cands = []
    for t, fa, wk, rf, sc in res.result_set:
        mat = (wk or "Patristics")
        if fa:
            mat = f"{fa}, {wk}" if wk else fa
        cands.append({"text": t or "", "material": mat, "course": "Patristics",
                      "ref": rf or "", "score": sc, "father": fa or "", "work": wk or ""})
    out = _rerank_coverage(uniq_terms, cands, k)
    # [] is a legitimate answer (index live, no matches) — returning None here
    # would send every zero-hit query into the 637k-chunk scan fallback.
    return out


def keyword_search(query: str, k: int = 6, graph_name: str | None = None,
                   category: str | None = None) -> list[dict]:
    """Keyword retrieval over the corpus. Returns passages tagged with the
    Father/Work so a paper cites the source, not 'course material'. Semantic
    KNN drops in later once chunks are embedded (same contract).

    ``graph_name`` selects which same-shape corpus to search (default: Eastern
    patristic_data; e.g. ``western_data`` for the Summa)."""
    ft = _fulltext_search(query, k, graph_name, category)
    if ft is not None:
        return ft
    from app.homework.paper_grounding import _terms
    uni, bi = _terms(query)
    if not uni:
        return []
    _early, _late, _cp = _cat_where(category)
    try:
        res = graph(graph_name).query(
            """
            MATCH (f:Father)-[:WROTE]->(w:Work)-[:HAS_CHUNK]->(k:PatristicChunk)
            WHERE true """ + _early + """
            WITH k, f, w, toLower(k.text) AS lt
            WITH k, f, w,
                 size([t IN $uni WHERE lt CONTAINS t]) AS u,
                 size([b IN $bi  WHERE lt CONTAINS b]) AS b2
            WITH k, f, w, u + 3*b2 AS score
            WHERE score > 0 """ + _late + """
            RETURN k.text AS text, f.name AS father, w.title AS work,
                   k.ref AS ref, score
            ORDER BY score DESC LIMIT $k
            """, {"uni": uni, "bi": bi, "k": k, **_cp})
    except Exception:
        return []
    out = []
    for t, fa, wk, rf, s in res.result_set:
        mat = (wk or "Patristics")
        if fa:
            mat = f"{fa}, {wk}" if wk else fa
        out.append({"text": t or "", "material": mat, "course": "Patristics",
                    "ref": rf or "", "score": s, "father": fa or "",
                    "work": wk or "", "kind": "patristic"})
    return out


async def semantic_search(query: str, k: int = 6, graph_name: str | None = None,
                          category: str | None = None) -> list[dict]:
    """4096-d KNN over the corpus when the embedder is resident; otherwise
    keyword. Same return shape as ``keyword_search`` so callers are agnostic.
    Live retrieval usually lands on keyword (the chat model owns the card); the
    semantic path lights up whenever the 8B embedder is resident (batch, or a
    second GPU).

    ``graph_name`` selects which same-shape corpus to search (default: Eastern
    patristic_data; e.g. ``western_data`` for the Summa)."""
    from app.populi.embed_materials import embed_texts, embedder_ready
    if not await embedder_ready():
        return keyword_search(query, k, graph_name, category=category)
    _early, _late, _cp = _cat_where(category)
    try:
        qv = (await embed_texts([query], is_query=True))[0]
        res = graph(graph_name).query(
            """
            CALL db.idx.vector.queryNodes('PatristicChunk','embedding',$fetch, vecf32($qv))
                 YIELD node, score
            MATCH (f:Father)-[:WROTE]->(w:Work)-[:HAS_CHUNK]->(node)
            WHERE true """ + _early + _late + """
            RETURN node.text AS text, f.name AS father, w.title AS work,
                   node.ref AS ref, score
            ORDER BY score ASC LIMIT $k
            """, {"qv": qv, "fetch": max(40, k * 6), "k": k, **_cp})
    except Exception as e:
        logger.warning("[patristic] semantic search failed, keyword fallback: %s", e)
        return keyword_search(query, k, graph_name, category=category)
    out = []
    for t, fa, wk, rf, s in res.result_set:
        mat = f"{fa}, {wk}" if (fa and wk) else (fa or wk or "Patristics")
        out.append({"text": t or "", "material": mat, "course": "Patristics",
                    "ref": rf or "", "score": s, "father": fa or "",
                    "work": wk or "", "kind": "patristic"})
    return out


async def embed_corpus(batch: int = 48, limit: int | None = None) -> dict:
    """Embed PatristicChunks that don't yet have a vector (4096-d, same model as
    the student course chunks — one comparable space). Requires the 8B embedder
    resident (:8002); caller swaps the card via the gpu_swap service first.
    Idempotent and resumable: only fills missing embeddings, so re-running after
    a swap-back picks up exactly where it stopped."""
    from app.populi.embed_materials import embed_texts, EMBED_DIM, EmbedderDown
    g = graph()
    lim = f"LIMIT {int(limit)}" if limit else ""
    rows = g.query(
        f"MATCH (k:PatristicChunk) WHERE k.embedding IS NULL AND k.text <> '' "
        f"RETURN k.id AS id, k.text AS text {lim}")
    todo = [(r[0], r[1]) for r in rows.result_set]
    done = failed = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        try:
            vecs = await embed_texts([t for _, t in chunk], is_query=False)
        except EmbedderDown as e:
            logger.warning("[patristic embed] batch failed (fail-closed): %s", e)
            failed += len(chunk)
            break  # embedder went away (likely swapped) — stop, resume later
        payload = [{"id": cid, "vec": v} for (cid, _), v in zip(chunk, vecs)]
        g.query(
            """
            UNWIND $chunks AS ch
            MATCH (k:PatristicChunk {id: ch.id})
            SET k.embedding = vecf32(ch.vec), k.dim=$dim, k.model=$model
            """, {"chunks": payload, "dim": EMBED_DIM, "model": "qwen3-embedding-8b"})
        done += len(payload)
    remaining = g.query("MATCH (k:PatristicChunk) WHERE k.embedding IS NULL RETURN count(k)")
    return {"embedded": done, "failed": failed,
            "remaining": remaining.result_set[0][0], "dim": EMBED_DIM}


def corpus_stats() -> dict:
    g = graph()
    try:
        r = g.query("MATCH (f:Father) WITH count(f) AS fathers "
                    "MATCH (w:Work) WITH fathers, count(w) AS works "
                    "MATCH (k:PatristicChunk) RETURN fathers, works, count(k) AS chunks")
        if r.result_set:
            f, w, c = r.result_set[0]
            return {"fathers": f, "works": w, "chunks": c}
    except Exception:
        pass
    return {"fathers": 0, "works": 0, "chunks": 0}
