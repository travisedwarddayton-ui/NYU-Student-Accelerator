# Patristic Concept-Extraction LangGraph — Node Set

Design synthesis from the 2026-07-08 deep-research pass (97 claims, 75/75 verification
votes confirmed, 0 refuted). Converges five published extraction pipelines onto one
grounded, idempotent, auditable graph for the patristic corpus (Father→Work→Chunk → +concept
/taxonomy layer). **Replaces** the ad-hoc upsert functions in `app/patristics/schema.py`.

Source frameworks (all verified): **EDC** Extract-Define-Canonicalize (arXiv 2404.03868) ·
**ODKE+** 5-stage production extractor · **iText2KG** incremental/idempotent KG · **AEVS**
anchor→ground→verify · **DERMC** 5-stage · **Patrologia Graeca Corpus** (6M lemmatized POS-tagged
Greek, Father→Work→token, doc/page/line IDs) · Ancient-Greek NER + cross-lingual projection ·
Ott's *Fundamentals* certainty tiers · Orthodox consensus patrum / Vincentian canon.

> **STATUS (2026-07-08): BUILT & TESTED.** Implemented in `app/patristics/extraction/`
> (state/nodes/graph/run/test_graph). All 14 nodes E0–E13 run end-to-end on the real
> `patristic_data` corpus; verification suite (`python -m app.patristics.extraction.test_graph`)
> is ALL PASS: full pipeline, idempotency (E0 skip + MERGE), and fail-closed audit (negative
> tests). Not yet run over the full 7,644-chunk corpus (a heavy GPU job — user's call).
> Known characteristics: E6 council-links + E8 certainty CONTENT remain gated (structure only,
> `certainty=unassessed`); the `chunk_ids` reprocess path intentionally re-extracts (LLM
> non-determinism → concept variants; future refinement: clear-then-write for idempotent
> reprocess). Deploy into container with `rm -rf` the target dir then `docker cp` into the
> PARENT (plain `docker cp` onto an existing dir nests it).
>
> **Honesty gate.** This graph builds the **structure**. The **normative content** it links to
> — the Councils' definitions and the dogma/theologoumenon/heresy markers (E6/E8) — is the
> gating precondition from the earlier Orthodox-lens research and must be curated from
> canonical authorities, not LLM-invented. And LLM-as-evaluator *overestimates* quality, so
> E12/E13 (audit + human sample) are load-bearing, not optional.

---

## Cross-cutting (not nodes — graph-level guarantees)
- **Durability:** LangGraph checkpointer on a **persistent** backend (SqliteSaver/PostgresSaver —
  in-memory loses all state on restart). Resume mid-corpus after any failure.
- **Idempotency:** per-chunk **content hash + tombstone** (the mechanism already in
  `resource_concept_extraction.py`); re-runs skip unchanged chunks, never duplicate or clobber.
  Entity resolution against a *growing global* concept set (iText2KG) keeps this true across runs.
- **Cost tiering:** cheap candidate generation (local Qwen / SpaCy dep-parser ≈94% of GPT-4o at
  a fraction of cost) vs a stronger verifier for grounding/merge. Batch + parallelize — serial
  GPT-4o over a large corpus is ~65 days.

---

## Node set (pipeline order)

**E0 · Corpus Selector / Batcher** — select unprocessed chunks by hash/tombstone; batch for
throughput. *Guarantee: idempotency gate — already-extracted chunks are skipped.*
*(DERMC preprocessing; tombstones)*

**E1 · Preprocess / Normalize** — language-detect (Greek/Latin/Syriac/English); diacritic-free
normalization of Greek surface forms; normalize the citation locus (Father→Work→ref, doc/page/
line). *Guarantee: every downstream concept is anchorable to a canonical locus.*
*(Patrologia Graeca line-IDs; diacritic-free query form)*

**E2 · Candidate Concept Generation (open)** — cheap model / dep-parser emits candidate concepts,
terms, and open triples per chunk. Sequential: detect entities → then relations (reduces error
propagation). *Guarantee: recall-oriented; nothing constrained yet.* *(EDC Extract; iText2KG;
SpaCy tier)*

**E3 · Evidence Grounding / Attestation** — attach a supporting quote + **character-level span**
to each candidate; drop any candidate with no attested span. *Guarantee: no concept without a
citable source span.* *(AEVS char-level provenance; source_file per triple)*

**E4 · Grounder Verification (2nd-LLM)** — reformulate each candidate as an NL assertion; a
*separate* LLM makes a binary Yes/No "supported by this source?" judgment; drop the No's.
*Guarantee: hallucinated concepts removed (~-35% in ODKE+).* Use local-matched-entities-as-context
mode (precision 90-94% vs 81-83%). *(ODKE+ Grounder; iText2KG context mode)*

**E5 · Canonicalization / Entity Resolution** — merge surface variants (theosis / deification /
divinization) into one canonical `:Concept`. Technique: embed each concept's *generated
definition* (not label alone) + **LLM verifies each proposed merge** (prevents over-
generalization); resolve against the growing global concept set by cosine ≥ ~0.7. *Guarantee:
idempotent, no duplicate nodes across runs (FDR target ≤0.01 vs 0.11-0.31 baseline).*
*(EDC Canonicalize + merge-verify; iText2KG 0.7 / 0.01 FDR; Entity Consistency Prompting)*

**E6 · Taxonomy / Ontology Linking** — link the canonical concept to the controlled vocabulary:
theological **locus** (Triadology, Christology, pneumatology, theosis, essence-energies, …),
period/genre metadata, and **Councils / dogmatic definitions** where applicable. Schema-guided:
retrieve top-k relevant ontology predicates per concept (RAG schema retriever) instead of
whole-schema-in-prompt. *Guarantee: concepts sit in the Orthodox taxonomy, not free-floating.*
*(EDC Target Alignment; DERMC RAG-MCP retriever; ODKE+ ontology snippets)* — **content gated (§honesty)**

**E7 · Relationship Extraction** — typed edges: `PREREQUISITE`, `PART_OF`, `OPPOSES/CONDEMNS`,
`DEFINED_BY_COUNCIL`, plus grounding edges `MENTIONS` (concept↔chunk) and `COVERS` (work↔concept).
*Guarantee: every edge is itself attested (E3/E4 applied to relations).* *(typed relations;
entity-to-chunk edges)*

**E8 · Certainty Tagging (dogma / theologoumenon / heresy)** — assign each concept/proposition a
tier **by authority mechanism, not guesswork**: *dogma* = defined by Ecumenical Council/Creed;
*theologoumenon* = patristic opinion not contradicting dogma; *heresy* = contradicts binding
doctrine. Ground the tag in consensus patrum via the Vincentian canon (universality · antiquity ·
agreement); weight Fathers by antiquity/holiness/learning/orthodoxy (earlier weighted more).
Seed the tier vocabulary from a canonical enumerable scheme (Ott-style, adapted to Orthodox).
**Must be tradition-relative** (reads the lens's `TraditionProfile`; miaphysite ≠ auto-heresy).
*Guarantee: defensible, authority-cited certainty tags.* *(certainty scale; Vincentian canon;
Filioque adjudication)* — **content gated (§honesty)**

**E9 · Coverage / Completeness Check** — re-scan each chunk for anchors/concepts not yet
extracted; supplement the misses. *Guarantee: addresses the LLM comprehensiveness weakness — no
silently-dropped concepts.* *(AEVS coverage-aware supplement)*

**E10 · Ambiguity / Confidence Gate** — when merge (E5), linking (E6), or certainty (E8)
confidence is close/low, attach an **ambiguity flag** and route to E13 rather than committing
silently. *Guarantee: uncertain extractions are visible, not buried.* *(EDC ambiguity flag)*

**E11 · Graph Write-Back (idempotent)** — MERGE canonical `:Concept` + course-scoped
`:LMSConcept` + locus/council links + typed edges + provenance; update tombstone/hash.
*Guarantee: re-runnable; keys prevent dupes.* *(iText2KG Graph Integrator; existing
`_write_concepts`)*

**E12 · Post-Condition / Audit Verification** — assert invariants after the run: every processed
chunk yields ≥1 grounded concept **or** is explicitly marked concept-free; concept count > 0 per
Work; no orphan concepts; FDR below threshold. **FAIL CLOSED + log on violation.** *Guarantee:
this is the node whose absence let the coursework ingest silently ship an empty concept layer —
it makes "0 concepts after a 'successful' run" impossible.* *(FDR metric; the 2026-07-08 diagnosis)*

**E13 · Human-in-the-Loop Review (sampled)** — surface flagged/low-confidence concepts (esp.
E8 heresy/dogma tags) for human confirmation; LLM-as-evaluator overestimates, so gold requires a
human sample. *Guarantee: doctrinal tags aren't trusted on model say-so.* *(HITL; evaluator
overestimation)*

---

## How this connects
- **Upstream:** runs over the existing `patristic_data` graph (Father→Work→PatristicChunk, 7,644
  chunks) — and, with the same nodes, over coursework chunks, so the two concept graphs share
  canonical `:Concept` identity (cross-corpus join).
- **Downstream:** E6/E8 produce exactly the taxonomy the **runtime grounding lens** (16-node
  `patristic_lens_graph_nodes.md`) reads — consensus-patrum authority (N7), heresy check (N10),
  certainty labeler (N11). This extraction graph *creates* the ontology; the lens *consumes* it.
- **Dependency:** concept generation/verification need the LLM (Qwen/vLLM) — confirm vLLM is up
  before a run (it can be STOPPED); tier cheap-local candidate gen vs stronger verify.
