# Patristic-Insight LangGraph — Comprehensive Node Set

Design synthesis from the 2026-07-08 deep-research pass (13 verified high-confidence
findings, 28 sources; refs [F1]–[F13] below). Anchor: **Eastern Orthodox first,
Oriental Orthodox parameterized-in-later.** Extends corpus-ontology, patristic_data,
patristic_overlay.

> **Honesty gate.** The research strongly grounds the **node architecture** and the
> **Eastern/Oriental parameterization**. It did **not** independently verify the granular
> ontology *content* some nodes reference (the Seven Councils' exact definitions/dates,
> the dogma/theologoumenon/heresy markers, the Pedalion/Nomocanon tiering, the specific
> loci — essence–energies, Filioque, theosis, hesychasm — and the corpus periodization/genre
> taxonomy). Those are **coverage gaps** (see §5) that must be sourced from primary/canonical
> authorities before the nodes that read them (N9–N11) are fully populated.

---

## 0. The tradition parameter (keys the whole graph)  [F6][F7][F8]

A single config object, set once per session/query, that every authority node reads:

```
TraditionProfile {
  council_set:        [Nicaea I, Constantinople I, Ephesus]           # shared by ALL
                      (+ Chalcedon … Nicaea II) if family == Eastern   # EO-only councils 4–7
  christological_norm: "chalcedonian_two_natures" | "miaphysite_one_incarnate_nature"
  canonical_corpus:   Pedalion | (Oriental canonical collections, later)
}
```

Doctrinal warrant: both families share the first three councils [F6]; the two-natures and
miaphysite formulas are officially affirmed compatible ("distinguished in thought alone")
and past anathemas recommended lifted [F7][F8]. **Consequence:** the heresy check (N10) must
be *tradition-relative*, never absolute — miaphysite language must not auto-flag as
Eutychian [F7], and councils 4–7 must be marked EO-only, not applied as heresy-tests against
Oriental sources.

*Caveat:* the compatibility rests on the single 1990 Joint Commission statement, whose
ecclesial reception was contested and never universally ratified — sound for *non-flagging*,
not a universally-implemented canonical act. Treat as configurable, not hardcoded truth.

---

## 1. The backing "lens" — authority tiers the nodes read

Not nodes themselves; the ontology the nodes are grounded against. Ordered by authority:

1. **Scripture-within-Tradition** — one source, not two; reject both sola-scriptura
   separability and papal-magisterium models [F5].
2. **Ecumenical Councils** (tradition-scoped by N2) — dogmatic definitions + the heresy each
   condemned. *[content needs sourcing — §5]*
3. **Consensus patrum** — the unified voice of the Fathers = the general conscience of the
   Church; the criterion of catholicity, in some matters above individual synods [F1].
4. **Canons / discipline** (Pedalion, Nomocanon, canons of Apostles/councils/Fathers) — a
   *separate, lower* authority tier than dogma. *[tiering needs sourcing — §5]*
5. **Individual Fathers / theologoumena** — fallible; weighed collectively, never dispositive
   alone [F3].

Two cross-cutting registers every answer is classified against:
- **Scope register** [F2]: consensus binds only on *dogmatic/moral* matters; on
  natural-philosophy/history/medicine/geography individual Fathers may err without loss of
  authority.
- **Certainty register**: dogma (settled/conciliar) · theologoumenon (permissible opinion) ·
  condemned heresy. *[markers need sourcing — §5]*

---

## 2. Runtime LangGraph node set

Pipeline order; each node lists **responsibility · Orthodox structure respected · engineering
pattern · provenance**.

### Intake & routing
- **N1 · Query Normalize/Intake** — clean, language-detect, extract entities (Father, work,
  locus, council, term). *Plain.*
- **N2 · Tradition-Parameterization** — resolve `TraditionProfile` (§0); inject council_set +
  christological_norm into state so all downstream authority is tradition-relative.
  *Respects EO/OO split.* *[F6][F7][F8]*
- **N3 · Question Classifier / Router** — assign genre → route: `dogmatic` ·
  `theological-opinion` · `exegetical` · `ascetical/spiritual` · `canonical-disciplinary` ·
  `historical-factual` · `out-of-scope`. *Respects the scope register* [F2] and the
  dogma/canon distinction. *Classification+routing node* [F10].
- **N4 · Scope Gate** — is this a faith/dogma-moral question (consensus binds) or a
  natural/historical one (Fathers may err, answer with lower authority + caveat)? *Prevents
  treating a Father's cosmology as dogma.* *[F2][F3]*

### Retrieval & grounding
- **N5 · Ontology-Guided Retrieval (GraphRAG)** — retrieve the *minimal grounded set*:
  father-text chunks + relevant council definitions + canons, filtered by `TraditionProfile`.
  Multi-strategy (vector + ontology/graph traversal + council/canon lookup). *Grounds in
  domain fact-clusters, not free-floating embeddings.* *[F9]*
- **N6 · Evidence Assembly** — dedupe, attach provenance (Father · work · locus · period ·
  genre; council; canon), build the evidence set that generation is *strictly* bound to.
  *[F9]*

### Authority & verification (the core "lens")
- **N7 · Consensus-Patrum Authority** — weigh *collective* testimony; a lone patristic
  citation is never dispositive; catholicity is *existential* (truth can reside in the
  minority), **not** majority-vote. *The heart of the Orthodox lens.* *[F1][F3][F4]*
- **N8 · Draft / Generation** — compose the answer using **only** N6 evidence, in the Orthodox
  register (apophatic caution where warranted). *[F10]*
- **N9 · Faithfulness / Groundedness Verify** — NLI entailment (evidence = premise, each
  answer-claim = hypothesis); finalize only above threshold, else route to N13. **Use NLI or a
  calibrated LLM-judge — NOT embedding/graph-consistency, which reverses across model
  families; calibrate per backbone.** *[F10][F13]*
- **N10 · Heresy / Guardrail Check (tradition-relative)** — does the draft drift into a
  position the *active* `TraditionProfile` marks condemned? Miaphysite ≠ auto-heresy; councils
  4–7 not applied to OO. *[F7][F8]*
- **N11 · Certainty Labeler** — tag each asserted proposition dogma / theologoumenon /
  contested, so the answer distinguishes settled teaching from permissible opinion.
  *[F2; markers §5]*

### Output & safety
- **N12 · Coverage / Knowledge-Boundary / Abstention** — split in-boundary (context
  sufficient) vs out-of-boundary (insufficient or *conflicting* sources); 4-cell decision
  (trust-parametric / trust-context / trust-either / **abstain**). Abstain or flag rather than
  hallucinate on thin or contradictory coverage. *Distinguishes settled dogma from
  thinly-sourced opinion.* *[F11][F12]*
- **N13 · Refine / Re-query loop** — on N9 fail or N12 insufficient, refine the query/retrieval
  and loop (bounded). *Closes the generate→verify→refine cycle.* *[F10]*
- **N14 · Citation Enforcement** — every claim → concrete source (Father+work+locus / council /
  canon); no uncited assertion leaves the graph. *Citation-faithfulness rule.* *[F9]*
- **N15 · Response Composer** — assemble final answer + certainty labels + citations +
  appropriate epistemic humility.
- **N16 · Escalation Flag** — contested, cross-tradition-sensitive, or thin cases → flag for
  human/teacher review instead of asserting. *[F11][F12]*

---

## 3. Offline ontology-build graph (feeds the lens; runs via corpus-ontology machine)

- Corpus ingest → **periodization + genre tagging** (Apostolic / Ante-Nicene / Nicene /
  Post-Nicene / Byzantine; dogmatic/ascetical/exegetical/homiletic/canonical/liturgical/
  hagiographic) *[taxonomy §5]* → concept/loci extraction → link chunks to councils & canons →
  build the certainty register (dogma/theologoumenon/heresy) *[markers §5]*. Idempotent,
  resumable, grounded-or-cited.

---

## 4. Design guardrails (from the research caveats)

- **Per-model calibration.** No single structural/embedding consistency signal transfers
  across LLM backbones (correct for Llama-2, *reverses* for GPT-4/3.5/Mistral) — N9 must be
  calibrated against a held-out set of known-heretical vs known-Orthodox propositions. *[F13]*
- **Tradition-relative heresy only** (N10). *[F8]*
- **Refuted mechanism — do not use:** ontology-guided *related-question generation* as a
  topic-bounding device (OntoLLM digression-prevention was refuted 0–3). Bound scope via N3/N4
  classification + N5 ontology-filtered retrieval instead.
- **Engineering evidence is recent (2024–26 arXiv), some single-author** — the robust,
  multiply-corroborated patterns are NLI verification, the abstention decision-space, and
  ontology-grounded retrieval; treat headline benchmark gains (e.g. OG-RAG 55/40/27%) as
  dataset-dependent.

## 5. Gating precondition — must source before N9–N11 fully specify

Primary/canonical sourcing needed (not covered by surviving verified claims): the Seven
Councils' exact definitions/dates + condemned heresy each; operational markers separating
dogma / theologoumenon / heresy; the Pedalion/Nomocanon authority tiering; the loci content
(essence–energies/Palamism, Filioque, theosis, hesychasm); patristic-corpus periodization &
genre taxonomy. Source from canonical authorities (councils' acts, the Pedalion, Florovsky,
Lossky, Kallistos Ware) — never LLM-generated.
