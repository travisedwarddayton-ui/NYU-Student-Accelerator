---
name: project-apostles-institution-model
description: "Apostles pivot to institution-level data model — dedup shared reading material per college, isolation via entitlement gate, institution = product's theological-lens dial."
metadata: 
  node_type: memory
  type: project
  originSessionId: 60a494ad-48dc-4d0d-a871-103055fc3598
---

Apostles is moving from **per-student duplication** of reading material to an
**institution-level shared-corpus** model. Approved 2026-07-09. Design doc (the
ledger, code-level): `docs/engineering/institution_level_data_model.md`. Part of
[[project-apostles]]; ties into [[project-apostles-patristic-taxonomy]].

**Why:** every material was ingested/embedded/concept-extracted once *per student*
(tombstone keyed `{student_email}:{resource_id}`) → 50× GPU + storage for identical
bytes in one section. On a single saturated 4090 the GPU dup is the real pain.

**Three tiers:** (1) Institution = Mongo doc holding identity + **theological-lens
config** (traditions/councils/`grounding_corpora`); (2) Shared corpus graph
`corpus_<institution_id>` (Material{content_hash}→Chunk→Concept, ingested ONCE per
(institution, content_hash), no student identity on it); (3) per-student graph
`student_<email>` unchanged, holds `ENTITLED_TO` overlay edges (the ACL) + all
sacred/private data.

**Isolation = entitlement gate, not physical separation.** Single choke-point
`retrieve_for_student(email,…)`: step 1 reads the student's OWN graph for their
entitled `content_hash` allow-list; step 2 queries the shared corpus **always**
gated `WHERE m.content_hash IN $entitled`; empty allow-list ⇒ `[]` (fail-closed).
Ship a **CI red-team test** proving student A can't surface B's hashes. Dedup key =
sha256 of normalised text (NOT brittle resource-id).

**Product lever:** institution config picks which corpus/tradition grounds
generation → **Reformed seminary + Orthodox seminary run the same engine
simultaneously, zero code branches**. `patristic_overlay`/Coach read the config.

**Institution resolver (fail-closed):** B2B2C → Populi tenant. **D2C → the signup
EMAIL is the institution** (each consumer = own single-tenant). Unknown → degenerate
to `student_email` (private, no dedup) — NEVER guess a tenant ([[feedback_never_assume]]).

**Rollout:** P0 bleed-stop = re-key tombstone to `{institution_id}:{content_hash}`
(no migration, stops dup GPU now). P1 identity. P2 corpus + choke-point + red-team
test (migration `004_institution_level.cypher`). P3 idempotent backfill then retire
per-student copies. P4 lens config. Graph naming mirrors `_sanitise_id` in
`app/neo4j_driver.py` AND `agents/src/tools/neo4j.ts`.
