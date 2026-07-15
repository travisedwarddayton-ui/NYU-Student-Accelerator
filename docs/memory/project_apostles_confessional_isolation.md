---
name: project-apostles-confessional-isolation
description: "Apostles grounding isolation — canon per-CONFESSION (shared graph each), coursework per-INSTITUTION, fail-CLOSED; institution = pointer not a per-institution DB."
metadata: 
  node_type: memory
  type: project
  originSessionId: 60a494ad-48dc-4d0d-a871-103055fc3598
---

ARCHITECTURAL DECISION (2026-07-09, Travis-approved). A student is grounded ONLY in material matching their confession, and the confession is set by their **university**, not the student. Recorded in-repo at `docs/engineering/confessional_isolation_architecture.md` + a CLAUDE.md Hard Constraint so other sessions don't undo it.

**Isolate on the right axis** (a FalkorDB graph = the separate-DB/schema unit):
- **Shared confessional canon → one shared graph PER CONFESSION** (`patristic_data`, `western_data`, future `reformed_data`, `lutheran_data`…). Canon (Philokalia, Summa, Calvin…) stored + embedded ONCE per confession. **NEVER copy the canon per-institution** — that reintroduces the exact GPU/storage duplication the institution model exists to kill, and doesn't remove the confession-selection decision. (Rejected "one DB per institution for everything".)
- **Private coursework → one graph PER INSTITUTION** (dedups a college's shared textbook across its students; isolated between colleges). Today coursework is still per-student — migration pending.
- **Institution = a POINTER, not a database:** doc = {confession → entitled canon graph(s), coursework_graph}. Configuring a college = setting its confession.

**Enforcement is PHYSICAL, not a filter:** fail-CLOSED resolver hands the Coach ONLY the graph names the student's confession/institution entitles; an unentitled canon graph is never *named* in any Cypher → cross-confession leakage impossible by construction. `retrieve` already grounds only in `active_sources_for` (institution ∩ student) — rails correct.

**Default MUST fail CLOSED:** unknown/unconfigured institution → coursework + Scripture only, NO canon. ⚠️ Current code is fail-OPEN (`sources.available_keys(None)` → ALL sources) and `institutions` collection is EMPTY → today every student sees all confessions at once (a BUG). Flip must be paired with seeding institutions (or a readiness flag) so the live demo doesn't lose all canon. Student checkboxes NARROW within the confession ceiling only, never cross it. D2C: email=institution, capture confession at signup.

**Tenant provisioning (2026-07-09, DONE).** Confession data IS in the CRM — at `apostles_crm.prospects.academic.tradition` (researched, with `tradition_confidence`/`tradition_source`), NOT top-level `tradition` (my earlier "CRM has no confession field" was wrong — I checked the wrong path). Login/tenant key = `populi.subdomain` (portal `<sub>.populiweb.com`; 503/513 have one). Reproducible scripts in repo: `scripts/seed_institutions_from_crm.py` (free-text tradition → confession id via TRAD_MAP; Orthodox→eastern_orthodox, Catholic→roman_catholic light up existing corpora, rest stored for future corpora, secular/non-Christian→fail-closed) and `scripts/preseed_institution_graphs.py`. Seeded **dio.institutions = 559 tenant keys** (513 prospects, keyed `domain:<sub>.populiweb.com` + college-domain alias; 353 with a confession, 160 fail-closed). Pre-provisioned **503 isolated FalkorDB graphs** `corpus_<sanitised institution_id>` (get_corpus_graph), each with a self-describing `:Institution` node — so a signup (e.g. CrossTalk `crosstalk.populiweb.com`) already has a physically separate tenant graph on first login. ⚠️ TODO: college-domain alias docs should point to one canonical tenant (currently 2 institution_ids → 2 corpus graphs for schools with both a portal host and college domain); and coursework still ingests per-student, not yet into these per-institution graphs (migration pending).

Refines [[project-apostles-institution-model]]. Confession taxonomy [[project-apostles-patristic-taxonomy]]; corpus [[project-apostles-patristic-data]]; app [[project-apostles]]; CRM [[project-apostles-crm]].
