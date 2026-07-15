# ADR: Confessional Isolation — canon per *confession*, coursework per *institution*

**Status:** ACCEPTED (2026-07-09, product owner Travis). Supersedes the "isolate all
data per institution" reading of `institution_level_data_model.md`.

**Do not "simplify" this away in a future session.** It looks like it could be
collapsed into "one database per institution." It cannot — see *Rejected*.

## Problem

A student must be grounded **only** in material that matches their **confession**
(Reformed, Roman Catholic, Eastern Orthodox, Lutheran, …), and the confession is
determined by their **university**, *not* chosen by the student. Getting an Orthodox
student a Reformed-flavored answer (or a mash of all confessions) is a product-credibility
failure, not just a data-hygiene one.

## Decision

Isolate on **two different axes**, because there are two kinds of data with opposite
needs. In FalkorDB a *graph* is a separate keyspace — the "separate database/schema"
primitive — so isolation = putting data in a separate graph and never naming the ones a
student isn't entitled to.

| Data | Isolation axis | Graph | Why |
|------|----------------|-------|-----|
| **Shared confessional canon** (Philokalia, Chrysostom, Summa, Calvin…) | **per CONFESSION** | `patristic_data`, `western_data`, future `reformed_data`, `lutheran_data`, … | Same texts for every college of that confession → store + embed **once** per confession. |
| **Private coursework** (a college's assigned readings) | **per INSTITUTION** | per-institution coursework graph | Dedups a college's shared textbook across its students; isolated between colleges. |
| **Student personal graph** (calendar, email, tasks) | **per STUDENT** | `student_<email>` | Genuinely private; unchanged. |

**An institution is a POINTER, not a database:** its config doc is
`{ confession → entitled canon graph(s), coursework_graph }`. Configuring a college =
setting its confession (one field), which resolves to the shared canon graph(s) it may read.

### Enforcement is physical, not a WHERE-filter

The **fail-closed resolver** hands the Coach retrieval node *only the graph names* the
student's confession/institution entitles. A canon graph the student is not entitled to is
**never referenced in any Cypher query**, so cross-confession leakage is impossible by
construction — not dependent on a filter that a bug could bypass. Prove it by logging the
exact graph names each query touched.

### Default fails CLOSED

Unknown / unconfigured institution → **coursework + Scripture only, NO confessional canon**
until a confession is declared. D2C (email = institution): signup must capture the confession
once, else the account stays coursework-only.

### Student control is *narrowing only*

The source checkboxes let a student turn OFF sources within their institution's confession
ceiling. They can **never** turn ON a source outside it. `active = institution_available ∩
student_enabled`; the institution ceiling is the hard cap.

## Rejected: "one database per institution for everything"

Tempting (strong isolation, simple mental model) but wrong for the **canon**:

1. It **copies the canon into every college's DB** — the Philokalia duplicated across every
   Orthodox college, the Summa across every Catholic one — re-embedded and re-concept-extracted
   on the GPU N times. That is the *exact* storage + GPU duplication the institution model was
   created to eliminate.
2. It does **not** remove the confession-selection decision — you still choose which canon to
   load per college; you've just moved it to ingestion and paid for it N times.

Per-confession graphs give the same physical-isolation guarantee **between confessions** with
**zero duplication**, and the institution becomes a cheap pointer.

## Current state (2026-07-09) — gaps to close

- ✅ Retrieval already grounds ONLY in `active_sources_for(email)` (institution ∩ student) —
  `coach_graph.py:132` `retrieve`. Rails are correct.
- ✅ Confession canon already lives in separate graphs (`patristic_data`, `western_data`).
- ❌ **Default is fail-OPEN:** `sources.available_keys(None)` → *all* sources.
- ❌ **`institutions` collection is EMPTY** (0 docs); no student has `institution_id`. So today
  every student resolves to the fail-open default = **all confessions at once**.
- ❌ Coursework is still per-student, not per-institution (dedup unrealized).

## Implementation order (each step verified before the next)

1. Add a `confession → canon source keys` mapping; institution doc carries `confession`.
2. Flip the resolver default to **fail-closed** — but gate it (readiness flag / seeded
   institutions) so the live demo doesn't instantly lose all canon.
3. Seed the `institutions` collection from the CRM's 55 Populi colleges with their confession.
4. Resolve students → institution (email domain → institution doc).
5. Lock the confession's canon on; checkboxes narrow only.
6. (Later) migrate coursework to per-institution graphs for dedup.

**Acceptance test:** an Orthodox student and a Reformed student issue the same question and get
**disjoint canon graphs**, demonstrated by logging which graph names each query touched.

See also: `institution_level_data_model.md` (the dedup/entitlement scaffolding this refines).
