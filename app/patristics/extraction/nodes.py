"""Extraction graph nodes.

Iteration 1 implements the testable vertical slice:
  E0 select_batch -> E1 preprocess -> E2 candidate_concepts (Qwen) ->
  E11 write_back (idempotent) -> E12 audit (fail-closed).

Later iterations insert E3 grounding, E4 grounder-verify, E5 canonicalize,
E6 taxonomy-link, E7 relationships, E8 certainty, E9 coverage, E10 ambiguity,
E13 HITL — between E2 and E11. Each is a pure function of ExtractionState.
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timezone

from app.patristics.schema import graph


def _corpus_graph(state):
    """The corpus graph this run targets. Defaults to the Eastern
    ``patristic_data`` (schema.graph()) so every existing caller is unchanged;
    the East↔West work passes ``graph_name='western_data'`` to run the SAME
    extraction pipeline over the Summa, isolated in its own graph."""
    name = state.get("graph_name")
    if not name:
        return graph()
    from app.neo4j_driver import falkor_client
    return falkor_client.select_graph(name)
from app.qwen import chat_json, QwenError
from .state import ExtractionState

logger = logging.getLogger(__name__)

GREEK_RE = re.compile(r"[Ͱ-Ͽἀ-῿]")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()




# ---------------------------------------------------------------------------
# E0 — Corpus Selector / Batcher (idempotency gate)
# ---------------------------------------------------------------------------
async def select_batch(state: ExtractionState) -> ExtractionState:
    """Pull chunks that have text and have NOT been concept-extracted yet.
    Idempotent: a chunk carrying `concepts_extracted_at` is skipped, so a
    re-run never re-processes or duplicates."""
    g = _corpus_graph(state)
    batch = int(state.get("batch_size", 25))
    ids = state.get("chunk_ids")
    if ids:
        # targeted (re)processing — bypasses the NULL marker, but the E2 hash
        # guard still skips chunks whose text is unchanged since last extraction.
        res = g.query(
            """
            MATCH (k:PatristicChunk) WHERE k.id IN $ids
            RETURN k.id, k.text, k.ref, k.work_slug, k.father_slug, k.concepts_hash
            """,
            {"ids": list(ids)},
        )
    else:
        res = g.query(
            """
            MATCH (w:Work)-[:HAS_CHUNK]->(k:PatristicChunk)
            WHERE k.text IS NOT NULL AND k.text <> ''
              AND k.concepts_extracted_at IS NULL
            RETURN k.id, k.text, k.ref, k.work_slug, k.father_slug, k.concepts_hash
            LIMIT $lim
            """,
            {"lim": batch},
        )
    chunks = [
        {"id": r[0], "text": r[1], "ref": r[2], "work": r[3], "father": r[4], "stored_hash": r[5]}
        for r in (res.result_set or [])
    ]
    logger.info("[E0] selected %d unprocessed chunks", len(chunks))
    return {"chunks": chunks, "processed": [], "errors": []}


# ---------------------------------------------------------------------------
# E1 — Preprocess / Normalize (locus + language)
# ---------------------------------------------------------------------------
async def preprocess(state: ExtractionState) -> ExtractionState:
    """Enrich each chunk with language, a canonical locus, and a diacritic-free
    snippet. Cheap, deterministic; makes every downstream concept anchorable."""
    for c in state.get("chunks", []):
        text = c.get("text") or ""
        c["lang"] = "grc" if GREEK_RE.search(text) else "en"
        # canonical locus: prefer the editorial ref, else work:id
        c["locus"] = (c.get("ref") or "").strip() or c.get("id")
        c["norm_snippet"] = text[:160].lower()
        # content hash — the idempotency key. Unchanged text => same hash =>
        # E2 skips the LLM, E11 leaves the existing concepts untouched.
        c["content_hash"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {"chunks": state["chunks"]}


# ---------------------------------------------------------------------------
# E2 — Candidate Concept Generation (Qwen, quote-grounded)
# ---------------------------------------------------------------------------
_E2_SYS = (
    "You extract theological concepts that are EXPLICITLY discussed in a passage "
    "from a Church Father. Return ONLY concepts actually present in the text — never "
    "invent. For each concept give: a canonical English name (e.g. 'theosis', "
    "'hypostatic union'), a one-sentence definition, and a short VERBATIM supporting "
    "quote copied from the passage. Output JSON: "
    '{"concepts":[{"name":"...","definition":"...","quote":"..."}]}. '
    "Keep each definition to one sentence and each quote short. "
    "If no clear theological concept is present, return {\"concepts\":[]}."
)


# Grammar-constrained decoding for E2 (vLLM json_schema). Guarantees output is
# exactly {"concepts":[{name,definition,quote}]} — no prose, fences, or invented
# keys — so "no parseable JSON block" cannot occur (only truncation, mitigated by
# the max_tokens budget). Verified against vLLM 0.21.0.
_E2_SCHEMA = {
    "type": "object",
    "properties": {
        "concepts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "definition": {"type": "string"},
                    "quote": {"type": "string"},
                },
                "required": ["name", "definition", "quote"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["concepts"],
    "additionalProperties": False,
}


async def candidate_concepts(state: ExtractionState) -> ExtractionState:
    """One Qwen call per chunk. Quote requirement is proto-grounding; the strict
    span check + second-LLM verify arrive in E3/E4."""
    processed: list[dict] = []
    skipped = 0
    for c in state.get("chunks", []):
        entry = {"chunk_id": c["id"], "locus": c.get("locus"), "concepts": [], "status": "ok"}
        # Hash guard: if this exact text was already extracted, skip the LLM and
        # leave the prior concepts in place. Makes the chunk_ids reprocess path
        # idempotent for unchanged content (no re-hitting Qwen, no drift).
        if c.get("stored_hash") and c.get("stored_hash") == c.get("content_hash"):
            entry["status"] = "skipped_unchanged"
            entry["content_hash"] = c.get("content_hash")
            processed.append(entry)
            skipped += 1
            continue
        entry["content_hash"] = c.get("content_hash")
        text = (c.get("text") or "")[:4000]
        try:
            out = await chat_json(
                [
                    {"role": "system", "content": _E2_SYS + " /no_think"},
                    {"role": "user", "content": f"Passage (locus {c.get('locus')}):\n\n{text}"},
                ],
                max_tokens=1100,          # headroom so grammar-constrained JSON never truncates
                temperature=0.1,
                schema=_E2_SCHEMA,        # constrained decoding → always-parseable output
            )
            raw = out.get("concepts") if isinstance(out, dict) else None
            for k in (raw or []):
                name = (k.get("name") or "").strip()
                if not name:
                    continue
                # E2 only proposes; grounding (E3) and verification (E4) decide.
                entry["concepts"].append({
                    "name": name,
                    "definition": (k.get("definition") or "").strip(),
                    "quote": (k.get("quote") or "").strip(),
                })
        except (QwenError, Exception) as e:  # fail-open per chunk; E12 catches systemic failure
            entry["status"] = "error"
            entry["error"] = str(e)[:200]
            logger.warning("[E2] chunk %s failed: %s", c["id"], e)
        processed.append(entry)
    n = sum(len(p["concepts"]) for p in processed)
    logger.info("[E2] produced %d candidate concepts across %d chunks (%d skipped unchanged)",
                n, len(processed), skipped)
    return {"processed": processed}


def _text_map(state: ExtractionState) -> dict[str, str]:
    return {c["id"]: (c.get("text") or "") for c in state.get("chunks", [])}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip().lower()


# ---------------------------------------------------------------------------
# E3 — Evidence Grounding / Attestation (strict span)
# ---------------------------------------------------------------------------
async def ground_spans(state: ExtractionState) -> ExtractionState:
    """A concept survives only if its supporting quote is a real (normalized)
    substring of the source chunk. Records the char span so the concept is
    citable to an exact locus+offset. No span -> not grounded."""
    tmap = _text_map(state)
    kept = grounded = 0
    for p in state.get("processed", []):
        src = tmap.get(p["chunk_id"], "")
        src_n = _norm(src)
        for c in p["concepts"]:
            kept += 1
            q = _norm(c.get("quote", ""))
            pos = src_n.find(q) if len(q) >= 12 else -1
            c["grounded"] = pos >= 0
            c["span"] = [pos, pos + len(q)] if pos >= 0 else None
            if c["grounded"]:
                grounded += 1
    logger.info("[E3] %d/%d candidates span-grounded", grounded, kept)
    return {"processed": state["processed"]}


# ---------------------------------------------------------------------------
# E4 — Grounder Verification (second-LLM, batched per chunk)
# ---------------------------------------------------------------------------
_E4_SYS = (
    "You are a strict verifier. Given a passage and a list of candidate theological "
    "concepts, return ONLY the concept names that the passage genuinely discusses or "
    "teaches (not merely mentions in passing, not inferred). "
    'Output JSON {"supported":["name", ...]}. Be conservative — when in doubt, exclude.'
)


async def verify_grounder(state: ExtractionState) -> ExtractionState:
    """ODKE+ Grounder pattern: a separate LLM confirms each grounded concept is
    actually supported by its source. One call per chunk (cheaper than per-concept).
    Only span-grounded concepts are eligible; the rest are verified=False."""
    tmap = _text_map(state)
    ok = total = 0
    for p in state.get("processed", []):
        cands = [c for c in p["concepts"] if c.get("grounded")]
        for c in p["concepts"]:
            c["verified"] = False
        if not cands:
            continue
        names = [c["name"] for c in cands]
        text = (tmap.get(p["chunk_id"], ""))[:4000]
        try:
            out = await chat_json(
                [
                    {"role": "system", "content": _E4_SYS + " /no_think"},
                    {"role": "user", "content":
                        f"Passage:\n{text}\n\nCandidate concepts: {names}"},
                ],
                max_tokens=300, temperature=0.0,
            )
            supported = {_norm(n) for n in (out.get("supported") or [])} if isinstance(out, dict) else set()
        except (QwenError, Exception) as e:
            logger.warning("[E4] verify failed for %s: %s", p["chunk_id"], e)
            supported = {_norm(n) for n in names}  # fail-open: don't silently drop on LLM error
        for c in cands:
            total += 1
            c["verified"] = _norm(c["name"]) in supported
            if c["verified"]:
                ok += 1
    logger.info("[E4] %d/%d grounded concepts verified-supported", ok, total)
    return {"processed": state["processed"]}


# ---------------------------------------------------------------------------
# E5 — Canonicalization / Entity Resolution (LLM-verified synonym merge)
# ---------------------------------------------------------------------------
_E5_SYS = (
    "You canonicalize theological concept names. Given a list of names, map each to a "
    "single canonical form, merging ONLY true synonyms for the SAME concept "
    "(e.g. deification/divinization/theosis -> theosis; 'the Trinity'/'Triune God' -> Trinity). "
    "Do NOT merge merely related concepts. Return JSON "
    '{"canonical": {"input name": "Canonical Name", ...}} covering every input.'
)


async def canonicalize(state: ExtractionState) -> ExtractionState:
    """Merge surface variants to one canonical :Concept before write-back
    (EDC-style LLM-verified merge). Only grounded+verified concepts participate."""
    names = sorted({
        c["name"] for p in state.get("processed", []) for c in p["concepts"]
        if c.get("grounded") and c.get("verified")
    })
    mapping = {}
    if names:
        try:
            out = await chat_json(
                [
                    {"role": "system", "content": _E5_SYS + " /no_think"},
                    {"role": "user", "content": f"Names: {names}"},
                ],
                max_tokens=500, temperature=0.0,
            )
            raw = out.get("canonical") if isinstance(out, dict) else {}
            mapping = {_norm(k): (v or "").strip() for k, v in (raw or {}).items() if v}
        except (QwenError, Exception) as e:
            logger.warning("[E5] canonicalize failed, using identity: %s", e)
    for p in state.get("processed", []):
        for c in p["concepts"]:
            c["canonical"] = mapping.get(_norm(c["name"])) or c["name"]
    merged = len({m for m in mapping.values()})
    logger.info("[E5] %d distinct names -> %d canonical", len(names), merged or len(names))
    return {"processed": state["processed"]}


# Controlled vocabulary of Eastern Orthodox theological loci (E6).
LOCI = [
    "Triadology", "Christology", "Pneumatology", "Soteriology", "Ecclesiology",
    "Sacramentology", "Ascetical-Mystical", "Anthropology", "Mariology",
    "Eschatology", "Angelology-Demonology", "Scriptural-Exegesis", "Ethics-Virtues",
]


# ---------------------------------------------------------------------------
# E6 — Taxonomy / Locus Linking (controlled vocabulary; council links gated)
# ---------------------------------------------------------------------------
async def assign_loci(state: ExtractionState) -> ExtractionState:
    """Classify each canonical concept into exactly one theological locus from a
    fixed vocabulary. (The council/dogma-linking half of E6 stays gated on the
    canonical-source curation and is intentionally not populated here.)"""
    concepts = sorted({
        (c.get("canonical") or c["name"])
        for p in state.get("processed", []) for c in p["concepts"]
        if c.get("grounded") and c.get("verified")
    })
    mapping = {}
    if concepts:
        try:
            out = await chat_json(
                [
                    {"role": "system", "content":
                        "Classify each theological concept into EXACTLY ONE locus from this "
                        f"fixed list: {LOCI}. If none fits, use 'Unclassified'. "
                        'Return JSON {"loci": {"concept": "Locus", ...}} covering every input. /no_think'},
                    {"role": "user", "content": f"Concepts: {concepts}"},
                ],
                max_tokens=500, temperature=0.0,
            )
            raw = out.get("loci") if isinstance(out, dict) else {}
            valid = set(LOCI) | {"Unclassified"}
            mapping = {_norm(k): (v if v in valid else "Unclassified") for k, v in (raw or {}).items()}
        except (QwenError, Exception) as e:
            logger.warning("[E6] locus tagging failed: %s", e)
    for p in state.get("processed", []):
        for c in p["concepts"]:
            c["locus_tag"] = mapping.get(_norm(c.get("canonical") or c["name"]), "Unclassified")
    tagged = sum(1 for v in mapping.values() if v != "Unclassified")
    logger.info("[E6] tagged %d/%d concepts into loci", tagged, len(concepts))
    return {"processed": state["processed"]}


# ---------------------------------------------------------------------------
# E7 — Relationship Extraction (typed, passage-grounded)
# ---------------------------------------------------------------------------
_REL_MAP = {"prerequisite": "PREREQUISITE_OF", "part_of": "PART_OF",
            "opposes": "OPPOSES", "related": "RELATED_TO"}


async def extract_relations(state: ExtractionState) -> ExtractionState:
    """Per chunk, extract typed relations the passage supports among its own
    grounded+verified concepts. Conservative — only relations actually stated."""
    tmap = _text_map(state)
    relations: list[dict] = []
    for p in state.get("processed", []):
        names = sorted({
            (c.get("canonical") or c["name"]) for c in p["concepts"]
            if c.get("grounded") and c.get("verified")
        })
        if len(names) < 2:
            continue
        text = (tmap.get(p["chunk_id"], ""))[:3500]
        try:
            out = await chat_json(
                [
                    {"role": "system", "content":
                        "Given concepts discussed together in one passage, list ONLY typed "
                        "relations the passage actually supports. Types: prerequisite, part_of, "
                        'opposes, related. Return JSON {"relations":[{"src":"","type":"","dst":""}]}. '
                        "Empty list if none are clearly stated. /no_think"},
                    {"role": "user", "content": f"Passage:\n{text}\n\nConcepts: {names}"},
                ],
                max_tokens=400, temperature=0.0,
            )
            nameset = {_norm(n) for n in names}
            for r in (out.get("relations") or []) if isinstance(out, dict) else []:
                s, t, d = _norm(r.get("src", "")), (r.get("type") or "").lower(), _norm(r.get("dst", ""))
                if s in nameset and d in nameset and s != d and t in _REL_MAP:
                    relations.append({"src": r["src"].strip(), "type": _REL_MAP[t],
                                      "dst": r["dst"].strip(), "chunk_id": p["chunk_id"]})
        except (QwenError, Exception) as e:
            logger.warning("[E7] relation extraction failed for %s: %s", p["chunk_id"], e)
    logger.info("[E7] extracted %d typed relations", len(relations))
    return {"relations": relations}


# ---------------------------------------------------------------------------
# E8 — Certainty Tagging (STRUCTURE ONLY — content-gated)
# ---------------------------------------------------------------------------
async def assign_certainty(state: ExtractionState) -> ExtractionState:
    """Dogma/theologoumenon/heresy tagging requires the curated normative registry
    (Councils + dogmatic definitions), which is NOT yet sourced. So we DO NOT
    fabricate certainty tags — every concept is 'unassessed' and flagged gated.
    We DO derive `scope` (doctrinal vs incidental) from the locus, which needs no
    external content. This node is wired and ready; it upgrades to real tagging
    the moment the registry exists."""
    for p in state.get("processed", []):
        for c in p["concepts"]:
            if not (c.get("grounded") and c.get("verified")):
                continue
            c["scope"] = "doctrinal" if c.get("locus_tag", "Unclassified") != "Unclassified" else "incidental"
            c["certainty"] = "unassessed"
            c["certainty_gated"] = True
    return {"processed": state["processed"]}


# ---------------------------------------------------------------------------
# E9 — Coverage / Completeness Check
# ---------------------------------------------------------------------------
async def coverage_check(state: ExtractionState) -> ExtractionState:
    """For chunks that produced 0 concepts, decide WHY: genuinely concept-free
    (front matter, contents, too short) vs a real extraction miss (the passage
    is doctrinal but nothing was extracted). Only the latter is a defect."""
    tmap = _text_map(state)
    misses = 0
    for p in state.get("processed", []):
        if p.get("status") == "skipped_unchanged":
            p["coverage"] = "skipped_unchanged"     # already extracted; not re-judged
            continue
        if p.get("status") == "error":
            p["coverage"] = "error"                 # left for retry; error_rate surfaces it
            continue
        kept = [c for c in p["concepts"] if c.get("grounded") and c.get("verified")]
        if kept:
            p["coverage"] = "covered"
            continue
        text = (tmap.get(p["chunk_id"], "") or "").strip()
        if len(text) < 80:
            p["coverage"] = "concept_free_confirmed"   # front matter / stub
            continue
        try:
            out = await chat_json(
                [
                    {"role": "system", "content":
                        "Does this passage contain substantive theological or doctrinal content "
                        "(teaching about God, salvation, the spiritual life, or doctrine)? "
                        'Return JSON {"doctrinal": true|false}. /no_think'},
                    {"role": "user", "content": text[:2000]},
                ],
                max_tokens=40, temperature=0.0,
            )
            doctrinal = bool(out.get("doctrinal")) if isinstance(out, dict) else False
        except (QwenError, Exception):
            doctrinal = False
        p["coverage"] = "possible_miss" if doctrinal else "concept_free_confirmed"
        if doctrinal:
            misses += 1
    logger.info("[E9] coverage: %d possible misses", misses)
    return {"processed": state["processed"]}


# ---------------------------------------------------------------------------
# E10 — Ambiguity / Confidence Gate
# ---------------------------------------------------------------------------
async def ambiguity_gate(state: ExtractionState) -> ExtractionState:
    """Route uncertain items to review rather than committing silently:
    coverage misses, and grounded concepts that couldn't be placed in a locus."""
    queue: list[dict] = []
    for p in state.get("processed", []):
        if p.get("coverage") == "possible_miss":
            queue.append({"kind": "possible_miss", "chunk_id": p["chunk_id"], "name": ""})
        for c in p["concepts"]:
            if c.get("grounded") and c.get("verified") and c.get("locus_tag") == "Unclassified":
                queue.append({"kind": "unclassified_concept", "chunk_id": p["chunk_id"],
                              "name": c.get("canonical") or c["name"]})
    logger.info("[E10] %d items flagged for review", len(queue))
    return {"review_queue": queue}


# ---------------------------------------------------------------------------
# E11 — Graph Write-Back (idempotent)
# ---------------------------------------------------------------------------
async def write_back(state: ExtractionState) -> ExtractionState:
    """MERGE global :Concept (keyed by name_key) into the shared patristic graph,
    link MENTIONS from the chunk, and stamp the chunk processed. Idempotent."""
    g = _corpus_graph(state)
    now = _now()
    written = {"concepts": 0, "mentions": 0, "loci": 0, "relations": 0, "chunks_marked": 0}
    if state.get("dry_run"):
        return {"written": written}
    for p in state.get("processed", []):
        cid = p["chunk_id"]
        # unchanged text was skipped in E2 — leave its existing concepts & marker
        # exactly as they are. Re-stamping would zero concept_count for a chunk
        # that legitimately has concepts.
        if p.get("status") == "skipped_unchanged":
            continue
        # transient extraction failure (e.g. vLLM down) — do NOT stamp the chunk
        # processed; leave concepts_extracted_at NULL so the next sweep retries it.
        # Otherwise a blip would permanently mark real doctrine as concept-free.
        if p.get("status") == "error":
            continue
        kept = [c for c in p["concepts"] if c.get("grounded") and c.get("verified")]
        for c in kept:
            cname = c.get("canonical") or c["name"]
            g.query(
                """
                MATCH (k:PatristicChunk {id:$cid})
                MERGE (con:Concept {name_key: toLower($name)})
                  ON CREATE SET con.name=$name, con.definition=$def,
                                con.created_at=$now, con.mention_count=0
                ON MATCH SET con.definition = coalesce(con.definition, $def)
                SET con.mention_count = con.mention_count + 1, con.last_seen_at=$now,
                    con.scope=$scope, con.certainty=$cert, con.certainty_gated=$gated
                MERGE (k)-[m:MENTIONS]->(con)
                  ON CREATE SET m.quote=$quote, m.locus=$locus, m.span=$span
                """,
                {"cid": cid, "name": cname, "def": c["definition"],
                 "quote": c["quote"], "locus": p.get("locus"),
                 "span": c.get("span") or [-1, -1], "now": now,
                 "scope": c.get("scope", "incidental"),
                 "cert": c.get("certainty", "unassessed"),
                 "gated": c.get("certainty_gated", True)},
            )
            written["concepts"] += 1
            written["mentions"] += 1
            # E6 locus link (BELONGS_TO), skipping Unclassified
            locus = c.get("locus_tag")
            if locus and locus != "Unclassified":
                g.query(
                    """
                    MATCH (con:Concept {name_key: toLower($name)})
                    MERGE (l:Locus {name_key: toLower($locus)})
                      ON CREATE SET l.name=$locus
                    MERGE (con)-[:BELONGS_TO]->(l)
                    """,
                    {"name": cname, "locus": locus},
                )
                written["loci"] += 1
        # stamp the chunk processed (idempotency marker) even if 0 concepts,
        # recording concept_free honestly so E12 can tell empty from unprocessed.
        g.query(
            """
            MATCH (k:PatristicChunk {id:$cid})
            SET k.concepts_extracted_at=$now, k.concept_count=$n,
                k.concept_free=$free, k.extract_status=$st,
                k.concepts_hash=$hash
            """,
            {"cid": cid, "now": now, "n": len(kept),
             "free": len(kept) == 0, "st": p.get("status", "ok"),
             "hash": p.get("content_hash")},
        )
        written["chunks_marked"] += 1
    # E7 relations — MERGE both endpoints by name_key (canonical), typed REL edge.
    for rel in state.get("relations", []):
        g.query(
            """
            MERGE (a:Concept {name_key: toLower($s)})
            MERGE (b:Concept {name_key: toLower($d)})
            MERGE (a)-[r:REL {type:$t}]->(b)
              ON CREATE SET r.created_at=$now, r.chunk_id=$cid
            """,
            {"s": rel["src"], "d": rel["dst"], "t": rel["type"],
             "cid": rel.get("chunk_id"), "now": now},
        )
        written["relations"] += 1
    logger.info("[E11] wrote %s", written)
    return {"written": written}


# ---------------------------------------------------------------------------
# E13 — Human-in-the-Loop Queue (persist flagged items; no fake review)
# ---------------------------------------------------------------------------
async def hitl_queue(state: ExtractionState) -> ExtractionState:
    """Persist E10's flagged items as :ReviewItem nodes so nothing uncertain is
    silently committed or lost. This does NOT fake human judgement — it queues
    for a human (esp. future certainty tags). Idempotent by item key."""
    if state.get("dry_run"):
        return {"reviews_queued": 0}
    g = _corpus_graph(state)
    now = _now()
    n = 0
    for item in state.get("review_queue", []):
        key = f"{item['kind']}:{item['chunk_id']}:{item.get('name', '')}"
        g.query(
            """
            MERGE (r:ReviewItem {key:$k})
              ON CREATE SET r.kind=$kind, r.chunk_id=$cid, r.name=$name,
                            r.created_at=$now, r.status='pending'
            """,
            {"k": key, "kind": item["kind"], "cid": item["chunk_id"],
             "name": item.get("name", ""), "now": now},
        )
        n += 1
    logger.info("[E13] queued %d review items", n)
    return {"reviews_queued": n}


# ---------------------------------------------------------------------------
# E12 — Post-Condition / Audit (FAIL CLOSED, coverage-aware)
# ---------------------------------------------------------------------------
async def audit(state: ExtractionState) -> ExtractionState:
    """Assert invariants after the run. The node whose ABSENCE let the coursework
    ingest silently ship an empty concept layer. Coverage-aware: a batch of
    legitimately concept-free front matter is fine; a DOCTRINAL chunk that yields
    nothing (E9 'possible_miss') is a real defect."""
    processed = state.get("processed", [])
    written = state.get("written", {"concepts": 0, "chunks_marked": 0})
    n_chunks = len(processed)
    n_skipped = sum(1 for p in processed if p.get("status") == "skipped_unchanged")
    n_err = sum(1 for p in processed if p.get("status") == "error")
    # skipped (unchanged) and errored (left for retry) chunks are intentionally
    # not re-marked; only the rest must carry the processed marker.
    n_expected = n_chunks - n_skipped - n_err
    marked = written.get("chunks_marked", 0)
    cov = {}
    for p in processed:
        cov[p.get("coverage", "unknown")] = cov.get(p.get("coverage", "unknown"), 0) + 1
    misses = [p["chunk_id"] for p in processed if p.get("coverage") == "possible_miss"]

    checks = {
        "chunks_processed": n_chunks,
        "chunks_skipped_unchanged": n_skipped,
        "chunks_marked": marked,
        "concepts_written": written.get("concepts", 0),
        "loci_written": written.get("loci", 0),
        "relations_written": written.get("relations", 0),
        "reviews_queued": state.get("reviews_queued", 0),
        "coverage": cov,
        "chunk_errors": n_err,
        "error_rate": round(n_err / n_chunks, 3) if n_chunks else 0.0,
    }
    violations = []
    # invariant 1: every NON-skipped processed chunk must be marked (idempotency integrity)
    if not state.get("dry_run") and n_expected and marked != n_expected:
        violations.append(f"only {marked}/{n_expected} chunks marked processed")
    # invariant 2: doctrinal chunks that yielded nothing = real extraction miss
    if not state.get("dry_run") and misses:
        violations.append(f"{len(misses)} doctrinal chunk(s) yielded 0 concepts (coverage miss): {misses[:3]}")
    # invariant 3: systemic LLM failure guard
    if checks["error_rate"] > 0.5:
        violations.append(f"error rate {checks['error_rate']} exceeds 0.5")

    audit = {"ok": len(violations) == 0, "checks": checks, "violations": violations}
    logger.info("[E12] audit ok=%s %s", audit["ok"], checks)
    return {"audit": audit}
