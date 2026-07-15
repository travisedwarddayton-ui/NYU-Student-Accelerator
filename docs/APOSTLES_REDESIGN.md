# Apostles — Product Redesign Spec (v1.0, 2026-07-06)

**Formerly:** Dio / pac-student-platform · **Author:** Travis Dayton · **Audience:** Gio, Brooke, Praxis application
**Shareable artifact version:** https://claude.ai/code/artifact/01d618b6-8afe-4ed4-ba6c-ee4e9ffeb357

> Whatever you do, work heartily, as for the Lord and not for men. — Colossians 3:23

## 1. Thesis

Dio proved the hard part: per-student knowledge graph, real LMS ingestion, email/calendar
intelligence, a scholarly writing coach, sovereign local inference. What it lacked was a market
with a reason to choose *us*. **Apostles is that reason.** Christian colleges exist to integrate
faith and learning and to form whole persons — no LMS add-on serves that mission. Apostles is the
first student platform whose AI is built for it.

## 2. Market & positioning

Primary segment: Christian colleges and universities — ~180 CCCU members plus several hundred
faith-based institutions (Liberty, Cedarville, Biola, Wheaton, GCU, Dordt, Union, Belmont...).

Why it beats the generic college market:
- **Mission fit is a moat** — incumbents can't credibly bolt on faith integration.
- **Friendlier procurement** — small privates, short decision chains.
- **Formation is already institutional** — chapel requirements, formation credits, service hours.
  We digitize an existing obligation, not a new behavior.
- **LMS landscape favorable** — Canvas dominant, Brightspace/Moodle present; all integrated or mapped.
- **The values-aligned-AI conversation is live** (cf. Gloo's traction).

**Positioning:** *Apostles is the AI student companion for Christ-centered higher education — one
place for every class, every deadline, and the habits of faith, with an assistant that treats study
as stewardship and students as whole persons.*

## 3. Product pillars

1. **Unified academic life** (carried from Dio) — LMS ingestion, briefings, concept graph,
   weakness-aware scheduling, writing coach.
2. **Faith-shaped AI coach** (new) — same agents, re-personed around stewardship, calling, character.
3. **Spiritual formation layer** (new) — prayer, Bible reading, Scripture memory, service, chapel as
   first-class graph citizens.

## 4. The faith-shaped coach ("Barnabas")

- **Study as stewardship** — same scheduler and weakness detection; the *why* of every nudge changes.
- **Vocation-aware** — deepen `StudentValue` into calling; connect coursework to it.
- **Character in the writing coach** — forms writers, never ghost-writes; honor-code mode.
- **Faith-learning integration** — surfaced as invitation, never sermon.

**Guardrails (non-negotiable):**
- Not a pastor. No spiritual authority, no counseling; refers to campus ministry.
- Broadly orthodox (Nicene), denominationally neutral; per-institution doctrinal profile as config.
- Scripture verbatim from a licensed Bible API (ESV API / API.Bible), always cited — never from weights.
- Opt-in depth: ambient / on-request / off, student-controlled.

## 5. Spiritual formation layer

New per-student nodes (student-as-root, golden-record conventions, three-layer governance):

```
(Student)-[:HAS_FORMATION_GOAL]->  (FormationGoal)
(Student)-[:HAS_PRACTICE]->        (SpiritualPractice)   // prayer, reading plan, fasting, Sabbath
(Student)-[:HAS_SCRIPTURE_MEMORY]->(ScriptureMemory)     // spaced repetition
(Student)-[:HAS_SERVICE]->         (ServiceCommitment)
(Student)-[:HAS_REFLECTION]->      (Reflection)          // weekly examen
(SpiritualPractice)-[:SCHEDULED_AS]->(StudyBlock {kind:'formation'})
(FormationGoal)-[:ALIGNS_WITH]->   (StudentValue)
```

Product surfaces: Rule-of-Life planner (scheduler protects Sabbath as a constraint), chapel in the
unified calendar (+ chapel-credit progress), formation in the Today brief, Scripture memory via
spaced repetition, weekly examen reflection persisted as graph context.

**Design rule:** formation data is excluded from all analytics, invisible to the institution by
default, exportable/deletable by the student in one action.

## 6. Name, brand, voice

- **Apostles** — "sent ones." Display name everywhere; repo may stay as-is.
- Assistant renamed **Barnabas** — "son of encouragement": encourager, not authority.
- Visual identity: warm paper ground, deep ink navy, liturgical gold; retire NYU purple.
- Voice: encouraging, plain-spoken, unhurried; invitations, never guilt.

## 7. Architecture deltas (stack survives intact)

| Area | Change | Effort |
|---|---|---|
| Agent prompts | Rewrite with Barnabas persona + guardrails; faith-profile config beside lms_config.py | Days |
| Schema | 5 formation node types: Pydantic + migration 004 + enforcer + projection builders | Days |
| Bible API | New thin client (ESV / API.Bible) with Mongo verse cache | Days |
| Study scheduler | Formation blocks + Sabbath constraint; keep manual-block preservation | Days |
| Today/week graphs | Load formation context; weekly reflection graph | ~1 week |
| Dashboard | Retheme + formation panel + reflection surface (8.5k-line monolith = biggest item) | 1–2 weeks |
| LMS | Keep; add pilot school to lms_config.py + portals map | Hours/school |
| Pipelines | Keep; re-voice synthesis prompts | Days |

## 8. Debt retired in the pivot

1. **`X-Student-Email` auth bypass** (app/auth_utils.py) + CORS `*` — gate to service identity. *Do first.*
2. **Vector-dim mismatch** — 384-d indexes vs 2048-d Voyage embeddings; EmailThread search path broken.
3. **Neo4j/FalkorDB split-brain** in the TS agents service — finish migration, delete dead path.
4. **Mining counters bug** — `total_entities`/`total_processed` referenced before assignment.
5. **Naming/doc drift** — `mongo_read`/`mongo_write` hit the graph DB; CLAUDE.md/ARCHITECTURE.md stale.
6. **Legacy endpoint duplication** and dead code — sweep during retheme.

## 9. Business model revision

**Drop behavioral-data monetization.** A platform holding students' prayer lives cannot be a data
broker; "we sell nothing, ever" is a differentiator no ad-funded incumbent can copy, and the only
posture consistent with the mission (and fundable by Praxis).

Revised: (1) **institutional licensing** (per-student seat; aggregate consented academic analytics
only — never formation data); (2) **direct subscription** at non-partner schools; free formation
tier to seed bottom-up demand.

## 10. Go-to-market

1. Praxis application (in motion) — cleaner redemptive-venture story than Dio.
2. One pilot CCCU school on Canvas/Brightspace; land via spiritual-life + student-success jointly.
3. Channel: CCCU conferences, Faith Driven Entrepreneur network, Gloo ecosystem.
4. Proof: semester-one case study — retention, on-time submission, chapel engagement, testimony.

## 11. Implementation plan

| Phase | Scope | Duration |
|---|---|---|
| A — Rebrand + persona | Name/theme/copy, Barnabas prompts, faith-profile config, auth fix | ~1 week |
| B — Formation layer | Schema, Bible API, scheduler extension, Today integration, Scripture memory | 2–3 weeks |
| C — Reflection + dashboard | Examen graph, formation panel, retheme, chapel ingestion | 2–3 weeks |
| D — Pilot hardening | Remaining debt, privacy controls, pilot LMS config, case-study instrumentation | 2 weeks |

## 12. Risks & guardrails

| Risk | Guardrail |
|---|---|
| AI + faith backlash | No spiritual authority; verbatim Scripture; assists practice, never replaces community |
| Doctrinal misstep | Creedal baseline + per-institution profile; theological advisor review before pilot |
| Academic integrity | Coach forms, never ghost-writes; process-visible drafts; honor-code mode |
| Formation data breach | Physical per-student isolation; excluded from analytics; student-controlled deletion; fix §8.1 first |
| Segment too small | ~1M+ students across CCCU+; expansion: Christian high schools, homeschool networks |
| Local-LLM ceiling | LLM tier is one env var (Anthropic shim); pilot on hosted Claude, local Qwen for cost tiers |
