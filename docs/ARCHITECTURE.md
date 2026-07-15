# Dio Student Platform — Technical + Business Architecture

**Product name:** Dio (display) / `pac-student-platform` (repo)
**Owner / Data Architect:** Travis Dayton, Real-Time Data Solutions LLC
**Founder:** Gio (University of Tampa, problem-experiencer)
**Business & Strategy:** Brooke (LMS integration paths, Canvas contact)
**Repo:** `github.com/travisedwarddayton-ui/pac-student-platform`
**Beachhead institutions:** Heritage (Gio's former school), University of Tampa
**As of:** 2026-05-12 (rebased onto origin/main commit `cfdc284`)

This document is the single canonical reference for what Dio *is*, *who
it serves*, *how it's built*, and *what's live vs. what's still scoped*.
It supersedes any earlier architecture description embedded in commit
messages or in `CLAUDE.md`.

---

## 1. One-paragraph TL;DR

Dio is an **AI-powered, OECD-Learning-Compass-aligned student life
management platform** that consolidates a student's entire academic +
campus experience — LMS coursework, schedules, deadlines, study blocks,
weaknesses, learning goals — into a single agentic interface. The
product runs FastAPI + a Node.js multi-agent orchestrator on top of a
Neo4j knowledge graph anchored to the Student node. It targets
**LLM-cost sovereignty** by running its own Qwen 3.6 27B model locally
on the workbench, with an Anthropic→OpenAI shim letting the TypeScript
agents service hit the local model with zero code changes (single env
var). Every intelligent decision — priority, urgency, importance,
remediation — is made by an LLM agent reasoning over the graph, never
by hardcoded rules. Initial scope is college students 18-24 starting
at Heritage and University of Tampa; revenue comes from subscriptions
plus long-term behavioral-data monetization aligned with the OECD
Compass's "student agency" framing.

---

## 2. Business architecture

### 2.1 The problem (from APP_BRIEF.md)

College and high-school students juggle Canvas, Brightspace, Schoology,
Blackboard, Moodle, D2L, Webcourses (Canvas-under-the-hood), dining
portals, event calendars, and campus services — none of which
interoperate. There is **no single hub** where a student sees their
complete academic + campus picture. The result:

- missed deadlines
- under-preparation for exams
- disconnection from campus life
- worse academic performance + lower institutional engagement

### 2.2 The product capabilities

| Capability | Status | Where it lives |
|---|---|---|
| Unified academic dashboard | ✅ live | `app/api/dio.py` (`/dio/overview` — time-bucketed work + analytics + streaks, single round-trip) |
| **OECD Learning Compass agency** (LearningGoals + StudentValue) | ✅ live | `app/api/agency.py` — Phase 3 north-star nodes that Coach + Dio reference back to |
| **RAG-grounded Coach** (concept-level weaknesses) | ✅ live | `app/api/coach.py` — joins `LMSAssignment.submission_score → LMSConcept → Concept` and rolls up percent-correct across every assignment |
| **Remediation-aware study scheduler** | ✅ live | `app/sync/study_scheduler.py` — scores assignments 0..1 (points / proximity / concept centrality), writes `:StudyBlock` nodes proportional to importance, clusters by shared concept within 5-day windows |
| Skills / concepts tagging | ✅ live | `app/api/skills.py` + `scripts/{seed_skills,tag_assignments_skills,link_assignments_to_modules}.py` |
| Student portfolio | ✅ live | `app/api/portfolio.py` |
| Email problem-solving (in-app, not "send away") | ✅ live | `agents/src/agents/email.ts` + `app/api/emails.py` |
| Calendar coordination (additive-only) | ✅ live | `agents/src/agents/calendar.ts` + `app/api/calendar.py` |
| Syllabus extraction | ✅ live | `agents/src/agents/syllabus.ts` + `app/api/syllabus.py` + `app/syllabus/` |
| Material extractor (Qwen-driven semantic understanding) | ✅ live | `app/sync/material_extractor.py` (653 LOC) |
| Grade sync | ✅ live | `app/sync/grade_sync.py` |
| LMS integration (multi-vendor) | ✅ Canvas + Brightspace + Webcourses live; Blackboard/Moodle/D2L mapped | `app/api/lms.py` (1186 LOC), `app/lms_config.py`, `agents/src/university-portals.ts` |
| Per-institution Okta login skills | ✅ UTampa live | `agents/skills/okta/{_default_login,utampa.okta.com_login}.json` |
| OAuth2 (Google + Microsoft) | ✅ live | `app/auth/{google,microsoft,router,detect}.py` |
| Knowledge graph (Neo4j) | ✅ live | `app/neo4j_driver.py`, `app/graph/*` |
| Atrium Light theme + full-screen assignment viewport | ✅ live | `app/templates/{dashboard,base,finalizing,login}.html`, `app/templates/static/style.css` |
| Video transcription | ✅ live | (referenced in commit `84a9ae9`) |
| In-app reading (no escape hatches) | ✅ live | "consolidated learning environment — complete the work in-app" |
| Campus services (dining/events) | ⏳ Phase 2 | `agents/src/agents/campus.ts` (placeholder) |
| Behavioral data monetization | ⏳ Phase 3 | (deferred) |

### 2.3 Team + roles

| Role | Person | Responsibility |
|---|---|---|
| Founder / student perspective | Gio | Sample data, student relationships, problem definition |
| Business & strategy | Brooke | API connectivity strategy, Canvas/LMS integration paths, pitch deck |
| Data architect | Travis | Platform architecture, ML model selection, technical execution (15yr experience) |

### 2.4 Customer

**Primary:** Enrolled college students aged 18-24 juggling multiple
courses + extracurriculars + campus services through fragmented tools.

**Secondary:** Private high-school students grades 9-12 at institutions
with LMS infrastructure (parents pay for productivity tools).

**Not the customer (yet):** Public-university bureaucracy, student
senate approval cycles — explicitly deferred per the go-to-market.

### 2.5 Go-to-market: least-resistance first

1. **Heritage (Gio's former school)** — primary warm institutional lead.
2. **University of Tampa** — Gio's school + working Okta login skill shipped.
3. **Private high schools + smaller universities** — avoid procurement complexity.
4. **Canvas integration via Brooke's contact** — institutional sales motion.

### 2.6 Revenue model — dual-stream

| Stream | Mechanism | Timing |
|---|---|---|
| Subscription | Per-student fee OR institutional licensing | Day-one |
| Data monetization | Behavioral/demographic/engagement data sold to extracurricular orgs, athletic recruiters, educational marketers (aligned with OECD Compass measurable outcomes) | Phase 3+ |

### 2.7 Threat model

| Risk | Impact | Mitigation in place |
|---|---|---|
| LMS API access denied / delayed | Can't demo live integration | Browser automation via `agents/src/browser.ts` + per-institution Okta login skills (`agents/skills/okta/*.json`) |
| Heritage / UTampa partnership stalls | Loss of warm lead | UTampa login skill already working; parallel outreach |
| Schema drift across agents | Mining writes data agents can't read | **Three-layer governance** (Neo4j constraints + migrations + Pydantic) |
| Agent hallucinates priority via rules | Defeats the agentic principle | **Hard rule: never `if days_left <= 2:`** (CLAUDE.md) |
| Cross-student data leak | Privacy + regulatory blast radius | **Student-as-root schema** — every query MUST filter by `student_email` |
| Anthropic API cost explodes per student | Margin collapse at scale | **Local Qwen 3.6 27B** via `app/qwen.py` + `app/api/anthropic_shim.py` — agents service set `ANTHROPIC_BASE_URL` to the shim, zero agent-code change |
| Email opens externally → student leaves | Defeats "we are the email client" thesis | In-app `/email/{gmail_id}` modal reader only |
| Calendar mutated without consent | Trust violation | **Additive-only** — `calendar_add` + `calendar_enrich`, never delete |
| Study blocks mutated without consent | Trust violation | Scheduler is **idempotent** — preserves `:StudyBlock {source: 'manual'}`, only regenerates `source: 'auto'` |

---

## 3. Core principle — Agentic, not rules-based

From `CLAUDE.md`:

> **Every intelligent decision in this app is made by an LLM agent,
> not by hardcoded rules or date math.**

The one exception is **scoring functions for ranking** (e.g., the
study scheduler's `0.50 × points + 0.30 × proximity + 0.20 × centrality`
importance score). These are **explicit, documented heuristics for
ordering**, not priority/urgency decisions. The agent still decides
what to *do* with the ranking. This split is deliberate: deterministic
math for "which to surface first," LLM reasoning for "what does this
mean for this student right now."

---

## 4. Technical architecture

### 4.1 Stack

```
                             ┌──────────────────────────────────┐
                             │   Web UI                         │
                             │   Jinja2 templates + Atrium      │
                             │   Light theme + 4261-line        │
                             │   dashboard.html + 5418-line CSS │
                             └─────────────┬────────────────────┘
                                           │ HTTPS / OAuth2
                                           ▼
┌──────────────────────────────────────────────────────────────────────┐
│           FastAPI  (app/main.py, Python 3.12, port 8000)              │
│           Dio Platform v0.4.0                                         │
│                                                                       │
│   Routers (in include order — see app/main.py):                      │
│     /auth/*           OAuth2 (Google + Microsoft, dual-provider)     │
│     /sync/*           Token refresh + mine trigger                   │
│     /graph/*          Knowledge-graph queries                        │
│     /nudges/*         Study-recommendation orchestration             │
│     /api/chat         → routes to Node.js agent service              │
│     /api/emails       Email stats, search, triage (410 LOC)          │
│     /api/portal       University portal navigation (167 LOC)         │
│     /api/charts       Chart generation                               │
│     /api/alerts       Alerts + briefing cache                        │
│     /api/calendar     Week/month/event endpoints                     │
│     /email/{id}       In-app email reader (NEVER external Gmail)     │
│     /api/profile      Student profile CRUD                           │
│     /api/brightspace  Brightspace-specific endpoints                 │
│     /api/lms          Multi-LMS endpoints (1186 LOC)                 │
│     /api/coach        RAG-grounded Coach — concept weaknesses (545)  │
│     /api/dio          Landing-tab "what should I do" (305 LOC)       │
│     /api/agency       OECD Compass goals + value (333 LOC)           │
│     /api/syllabus     Syllabus processing (354 LOC)                  │
│     /api/skills       Skills/concepts tagging (140 LOC)              │
│     /api/portfolio    Student portfolio (122 LOC)                    │
│     /v1/messages      Anthropic→OpenAI shim → local Qwen (152 LOC)   │
│                                                                       │
│   Lifespan: runs Neo4j migrations at startup, closes driver on exit  │
│   Middleware: CORS (open) + SessionMiddleware (Starlette)            │
└────────────┬─────────────────┬──────────────┬────────────────────────┘
             │ HTTP            │              │
             ▼                 ▼              ▼
   ┌──────────────────┐  ┌──────────┐  ┌──────────────────────────────┐
   │  Agent service   │  │ Worker   │  │  Neo4j 5 community           │
   │  Node.js + TS    │  │ (sync +  │  │  (knowledge graph +          │
   │  port 3100       │  │  mining) │  │   vector indexes via         │
   │  open-multi-     │  │ 15-min   │  │   sentence-transformers      │
   │  agent library   │  │ loop     │  │   + Jina migration in flight)│
   │  ANTHROPIC_BASE_ │  │          │  │  Bolt 7687, HTTP 7474        │
   │  URL → shim      │  │          │  │                              │
   └──────┬───────────┘  └────┬─────┘  └──────────────────────────────┘
          │                   │
          ▼                   ▼
   ┌──────────────────────────────────────────────┐
   │  Redis 7  (sessions, port 6379)              │
   └──────────────────────────────────────────────┘

LLM tier (workbench at 172.17.0.1:8088):
  Qwen 3.6 27B           local, no API cost           default for material extraction
  Anthropic Claude       fallback / opt-in            via ANTHROPIC_BASE_URL toggle

External integrations:
  Google OAuth2          Gmail + Calendar scopes
  Microsoft OAuth2       Outlook + Calendar scopes
  Canvas API             utampa.instructure.com etc.   (per app/lms_config.py)
  Brightspace API        per-institution
  Webcourses (Canvas)    UCF
  Blackboard / Moodle / D2L   mapped, not yet integrated
  Okta SSO               per-institution login skills (agents/skills/okta/*.json)
```

### 4.2 Docker Compose topology

```
docker compose up:
  web      FastAPI            port 8000   build .
  agents   Node.js + TS       port 3100   build agents/
  worker   Python background  no port     build .   (cmd: python -m app.sync.worker)
  neo4j    Neo4j 5 community  7474/7687   image neo4j:5-community
  redis    Redis 7 alpine     port 6379   image redis:7-alpine

docker-compose.override.yml: dev overrides (volume mounts, hot reload)
```

### 4.3 LLM tier — sovereignty + cost control

The biggest architectural decision since the original commit `10464c8`:

| Layer | Default | Override |
|---|---|---|
| Material extraction (semantic understanding of course content) | Local Qwen 3.6 27B at `http://172.17.0.1:8088/v1` | `QWEN_URL` env |
| Agent reasoning (the 8 agents via Anthropic SDK) | Local Qwen via the shim — set `ANTHROPIC_BASE_URL=http://web:8000/v1` on the agents container | Unset the env var → falls back to real Anthropic |

**Why the shim instead of swapping SDKs:** the agents service uses
`@anthropic-ai/sdk` across 8 agent files; rewriting them all for a
direct Qwen client would be hours of risk. The shim
(`app/api/anthropic_shim.py`) translates Anthropic `/v1/messages`
requests to OpenAI-compatible `/v1/chat/completions` (and the response
back). **Zero agent-code changes; one env var flips the entire LLM
tier.**

Streaming is not handled yet (the shim returns 400 on `stream: true`) —
the current agents don't stream. SSE translation would be the future
addition.

### 4.4 Embeddings — sentence-transformers + Jina migration

- **Current default:** `sentence-transformers` (`all-MiniLM-L6-v2`), local, no API.
- **In-flight migration:** Jina embeddings — `scripts/reembed_chunks_to_jina.py` (120 LOC) reprocesses existing chunks.
- **Stored in:** Neo4j 5 vector indexes per entity type.

The Jina move is motivated by quality (Jina embeddings score higher on
academic-content retrieval benchmarks). Both embeddings can coexist
during migration; queries pick the right vector index per `Chunk` node's
`embedding_model` property.

### 4.5 Data flow — the canonical loop

```
1. Student logs in
   └─→ OAuth2 callback (Google or Microsoft per app/auth/detect.py)
   └─→ Tokens stored, Student node MERGE'd (app/store.py: SET provider, not ON CREATE SET)
   └─→ LMS detected per app/lms_config.py — sets Student.lms_type / lms_domain / lms_url
   └─→ Finalizing page (app/templates/finalizing.html) covers async onboarding

2. Worker loop (every 15 min, app/sync/worker.py)
   └─→ sync.run → refresh tokens, pull new emails + calendar
   └─→ mining.email_miner → spaCy NER + LLM enrichment → golden-record entities
   └─→ sync.grade_sync → pull LMS grades into :LMSAssignment.submission_score
   └─→ sync.material_extractor → Qwen-driven summaries + concept lists + prerequisite hints
   └─→ sync.study_scheduler → idempotent :StudyBlock generation
       (preserves source='manual', regenerates source='auto')
   └─→ mining.alert_engine → fires :StudentAlert (priority decided by agent, not rules)
   └─→ mining.briefing.cache_agent_briefing → calls email agent → caches in Neo4j

3. Dashboard load
   └─→ /api/dio/overview returns time-bucketed work + analytics + streaks in one round-trip
   └─→ Cached briefing rendered instantly; falls back to live agent call on cache miss
   └─→ Coach panel pulls from /api/coach/weaknesses (concept-level grade rollups)
   └─→ Calendar shows :StudyBlock + :CalendarEvent + :Deadline, additive 🤖 prefix
   └─→ Emails open in /email/{gmail_id} in-app modal
   └─→ Assignment click → full-screen viewport (in-app reading, no escape hatch)
```

---

## 5. The 8 agents

Defined in `agents/src/agents/`. Each is an `AgentConfig` from
`open-multi-agent`: name, model, provider (`anthropic` — routed to local Qwen via the shim by default), system prompt, `tools[]` allowlist.

**Coordination rule:** No agent-to-agent direct calls. Coordination through shared tools (e.g., email agent writes to calendar via `calendar_add`).

| # | Agent | Role | Key tools | Hard constraint |
|---|---|---|---|---|
| 1 | **assistant** | General entry-point; routes student questions | `neo4j_query`, `neo4j_semantic_search`, `fastapi_call`, `openclaw` | Read-only by default |
| 2 | **email** | Problem-solver, NOT info-presenter. Resolves issues in-app | `email_store`, `email_search`, `email_draft`, `form_autofill`, `profile_update`, `calendar_enrich` | Never send student to Gmail; always `[[open:gmail_id]]` markers |
| 3 | **brightspace** | LMS integration (Brightspace specifically) | `lms_api`, `brightspace_store`, `neo4j_query` | Single-LMS scope; the generic `lms_api` handles cross-LMS |
| 4 | **campus** | Campus services — dining, events, facilities | TBD (Phase 2) | Phase 2 — not in MVP |
| 5 | **calendar** | Add + enrich, never delete | `calendar_add`, `calendar_enrich` | **Additive only.** New items 🤖-prefixed. Enrichment writes only to `notes` / `enriched_at`. |
| 6 | **study-coach** | RAG-grounded tutor — uses concept graph | `neo4j_query`, `neo4j_semantic_search`, `chart_create`, `fastapi_call` (→ `/api/coach/*`) | Recommendations are agent reasoning over the graph, never date-math |
| 7 | **notification** | Surfaces alerts; priority comes from agent | `neo4j_query`, `fastapi_call` | Priority is agent-decided, not enum-mapped |
| 8 | **syllabus** | Extracts course structure from syllabus PDFs/docs | `neo4j_query`, `mongo_read`, `mongo_write`, `fastapi_call` (→ `/api/syllabus/*`) | Each syllabus tied to a `Course` node anchored to `Student` |

### 5.1 Tool registry (`agents/src/tools/`)

13 custom tools, registered globally and filtered per-agent:

| Tool | Purpose |
|---|---|
| `neo4j_query` / `neo4j_semantic_search` | Read knowledge graph (Cypher + vector) |
| `fastapi_call` | Call the Python web service from agents (loopback to FastAPI) |
| `mongo_read` / `mongo_write` | Document store for non-graph data + agent memory |
| `openclaw` | Multi-agent workspace coordination (416 LOC — significant recent expansion) |
| `calendar_add` / `calendar_enrich` | Additive calendar mutations |
| `email_store` / `email_search` / `email_draft` | Email index + composition |
| `email_actions` | Form-autofill, profile-update, in-app reply, attachment store |
| `brightspace_store` | Brightspace-specific data writes |
| `lms_api` | Generic multi-LMS HTTP client (Canvas, Brightspace, Webcourses, etc.) |
| `forms` | Form-field extraction + autofill |
| `session` | Session state for agent context |
| `charts` | Chart generation |
| `board` | Plan/task board state (cf. PLAN.json / WORKFLOW.json templates) |

### 5.2 Per-institution login skills (`agents/skills/okta/`)

When LMS API access isn't available, the agent service drives the
authenticated portal session through real browser automation. Login is
parameterized per institution via Okta skill files:

```
agents/skills/okta/_default_login.json         generic Okta flow (29 lines)
agents/skills/okta/utampa.okta.com_login.json  UTampa-specific (14 lines, working)
```

Adding a new university = one JSON file mapping the institution's Okta
flow specifics (button labels, MFA prompts, redirect URLs). Same pattern
as CAO platform's per-LOB Citrix navigation.

---

## 6. Schema — golden record + concept layer

### 6.1 Three-layer governance (per `docs/schema_governance.md`)

1. **Neo4j constraints** — unique IDs + required fields (community-edition; no type constraints)
2. **Migrations** — numbered files in `app/schema/migrations/`, run at FastAPI startup
3. **Pydantic models** — `app/schema/models.py`, single source of truth for shapes

### 6.2 Golden-record entities (Pydantic + Neo4j)

| Entity | Required fields | Status enum |
|---|---|---|
| `Deadline` | id, student_email, status, confidence, created_at, type, due_at | active / superseded / completed / expired / dismissed |
| `ScheduleChange` | id, student_email, status, confidence, created_at, change_type | active / superseded / completed |
| `FinancialEvent` | id, student_email, status, confidence, created_at, event_type | active / completed / dismissed |
| `GradeUpdate` | id, student_email, status, confidence, created_at, course_id, grade | active / superseded |
| `ActionItem` | id, student_email, status, confidence, created_at, action_type | active / completed / dismissed |
| `StudentAlert` | id, student_email, type, priority, status, created_at | active / dismissed |
| `TopicCluster` | id, student_email, created_at | (no status) |

### 6.3 LMS layer entities

Added in the recent commits (`feat: semantic knowledge graph` + later):

- `LMSCourse` — a course record from a specific LMS instance
- `LMSAssignment` — assignment within an LMS course, with `submission_score`, `points`, `due_at`
- `LMSConcept` — concept tagged on an assignment (extracted by Qwen material extractor)
- `Concept` — canonical concept (cross-LMS, cross-course)
- `Chunk` — embedded chunk of course material (with `embedding_model` property — sentence-transformers vs Jina)

### 6.4 Student-agency layer (OECD Compass)

- `LearningGoal` — up to 3 per student, semester intentions, ≤200 chars each
- `StudentValue` — 1 per student, the "why" — what matters to them
- Future edges: `(LearningGoal)-[:ALIGNS_WITH]->(Concept)` to measure coursework-vs-goals alignment

### 6.5 Auto-scheduled work

- `StudyBlock` — auto-generated by `study_scheduler.py`, with `source: 'auto' | 'manual'`. Manual blocks are preserved across regeneration runs.

### 6.6 Student-as-root invariant

```
(Student {email}) -[:HAS_EMAIL_THREAD]->     (EmailThread)
                  -[:HAS_DEADLINE]->         (Deadline)
                  -[:HAS_ACTION]->           (ActionItem)
                  -[:HAS_ALERT]->            (StudentAlert)
                  -[:HAS_CALENDAR_EVENT]->   (CalendarEvent)
                  -[:HAS_COURSE]->           (Course) -[:HAS_LMS_COURSE]-> (LMSCourse)
                  -[:HAS_GRADE]->            (GradeUpdate)
                  -[:HAS_SCHEDULE_CHANGE]->  (ScheduleChange)
                  -[:HAS_FINANCIAL]->        (FinancialEvent)
                  -[:HAS_TOPIC_CLUSTER]->    (TopicCluster)
                  -[:HAS_LEARNING_GOAL]->    (LearningGoal)
                  -[:HAS_VALUE]->            (StudentValue)
                  -[:HAS_STUDY_BLOCK]->      (StudyBlock)

(LMSAssignment) -[:MENTIONS]->     (LMSConcept) -[:MAPS_TO]-> (Concept)
(LMSCourse)     -[:HAS_ASSIGNMENT]-> (LMSAssignment)
(LMSCourse)     -[:HAS_CHUNK]->    (Chunk)
```

**Every query MUST filter by `student_email`.** Schema isolation is enforced at query level — no global cross-student queries permitted.

---

## 7. Mining + sync pipeline

### 7.1 Worker loop (15 min, `app/sync/worker.py`)

```
loop forever:
    for each authenticated student:
        sync.run(student_email)              # refresh tokens, pull new emails/calendar
        mining.email_miner(...)              # spaCy NER + LLM enrichment → entities
        mining.golden_record.upsert(...)     # write entities to Neo4j with required fields
        sync.grade_sync(...)                 # pull LMS grades → LMSAssignment.submission_score
        sync.material_extractor(...)         # Qwen-driven summaries + concepts + prereqs
        sync.study_scheduler(...)            # idempotent :StudyBlock regeneration
        mining.alert_engine(...)             # fires StudentAlert (priority by agent)
        mining.briefing.cache_agent_briefing(...)
            └─→ calls email agent → result cached in Neo4j
    sleep(15 * 60)
```

### 7.2 Material extractor — the Qwen layer

`app/sync/material_extractor.py` (653 LOC) is where the local Qwen model
earns its keep. For each LMS resource (PDF, HTML page, video transcript):

1. Chunk the material (semantic boundaries, not naive splits)
2. For each chunk, ask Qwen for:
   - A concise summary
   - Concept list (entities, ideas, techniques)
   - Prerequisite hints (what this depends on)
3. Persist as `:Chunk` nodes with embeddings, link to `:LMSCourse` and `:LMSAssignment`
4. Concepts get reconciled — new ones create `:LMSConcept`, then mapped to canonical `:Concept`

This is the semantic-understanding substrate the Coach + Study Coach
agents reason over. **Without this layer, the agents would be answering
questions about flat text. With it, they answer questions about a
concept-tagged graph of the student's actual coursework.**

### 7.3 Study scheduler — semantic auto-population

`app/sync/study_scheduler.py` (441 LOC) is the "remediation-aware
scheduler" from the commit messages.

Importance score (0..1):

```
score = 0.50 × (points / max_points_in_window)
      + 0.30 × proximity                       # 1 - days_until/14, clamped
      + 0.20 × concept_centrality              # own concepts ∩ all-window-concepts / 10
```

Block scheduling:
- `prep_days = round(score × 5)` (minimum 1)
- `block_date = due_date - prep_days`
- `duration_min = clamp(round(points / 25) × 30, 30, 120)`
- `start_time = {09:00, 14:00, 19:00}` round-robin per day

Cluster merging: if two assignments share ≥1 concept AND their blocks
fall within 5 days, merge into one block themed by the dominant shared
concept; duration = max of the originals.

**Idempotent.** Deletes existing `:StudyBlock {source: 'auto'}` for the
student before regenerating. `:StudyBlock {source: 'manual'}` is
preserved across runs.

### 7.4 Coach — concept-level weakness rollup

`app/api/coach.py` (545 LOC) exposes:

```
GET /api/coach/weaknesses
    Concepts where avg(submission_score) across all assignments < 75%

GET /api/coach/concept/{name}
    Full picture: every course covering it, every assignment mentioning
    it, the student's score on each

GET /api/coach/cross-course
    Concepts that appear in 2+ of the student's courses (the "this idea
    is everywhere" hooks the coach uses to draw connections)
```

The study-coach agent uses these endpoints via `fastapi_call` to ground
its reasoning. **This is what makes the coach RAG-grounded:** it's not
making up which concepts the student is weak on; it's reading them out
of the graph that the material extractor populated.

---

## 8. LMS integration

### 8.1 Multi-vendor support

`app/lms_config.py` mirrors `agents/src/university-portals.ts` (Python ↔
TypeScript parity so neither side needs to round-trip the other for a
trivial lookup).

| LMS | Status | Notes |
|---|---|---|
| **Canvas** | ✅ Integrated | API key per institution; UTampa via `utampa.instructure.com` |
| **Brightspace** | ✅ Integrated | Per-institution OAuth + API key |
| **Webcourses** | ✅ Integrated | Canvas under the hood (UCF) |
| **Blackboard** | 🟡 Mapped | Configuration in place; tests pending |
| **Moodle** | 🟡 Mapped | Configuration in place |
| **D2L** | 🟡 Mapped | Configuration in place |
| **Schoology** | ⏳ Future | (deferred per pivot) |

### 8.2 Two integration modes

1. **API-first** — via `app/api/lms.py` (1186 LOC) + `tools/lms-api.ts`. Each LMS has a config in `app/lms_config.py` mapping `lms_type → api_base`. Generic client handles auth + pagination per LMS type.
2. **Browser-automation fallback** — when API access isn't available, `agents/src/browser.ts` drives the student's authenticated portal session. Per-institution Okta skills in `agents/skills/okta/` parameterize the login flow.

### 8.3 The pivot rationale

The original plan was Canvas-first (Brooke's contact). The pivot to
Brightspace + multi-LMS support happened because:

- Brightspace API access proved more tractable for the initial schools.
- Webcourses (UCF) is Canvas-under-the-hood — supporting it broadens reach without a separate driver.
- UTampa runs Canvas via Okta SSO — the Okta skill pattern emerged to handle SSO institutions generically.

---

## 9. Authentication

### 9.1 Dual OAuth2 provider + per-institution detection

- **Google** (`app/auth/google.py`) — Gmail + Google Calendar
- **Microsoft** (`app/auth/microsoft.py`) — Outlook + Microsoft Calendar
- **Provider detection** (`app/auth/detect.py`) — auto-routes to correct OAuth flow
- **LMS detection** (`app/lms_config.py`) — stamps Student.lms_type / lms_domain / lms_url at portal capture
- **Session storage** — Starlette `SessionMiddleware` backed by Redis
- **Token storage** — refresh tokens on Student node

### 9.2 Critical bug-class avoided

`app/store.py` uses `SET provider` (not `ON CREATE SET`) — required so a
student switching OAuth providers updates the relationship correctly.
This is documented in CLAUDE.md as a known gotcha.

---

## 10. Hard constraints (anti-requirements)

Non-negotiable. Documented in CLAUDE.md, schema_governance.md, agent system prompts.

1. **No rules-based priority intelligence.** Never `if days_left <= 2:` — that's an LLM agent reasoning task.
2. **Emails never open externally.** No `gmail_url` fields anywhere. The `/email/{gmail_id}` modal reader is the only path. Global JS click handler intercepts stray Gmail links.
3. **Calendar is additive-only.** `calendar_add` + `calendar_enrich`. No removals or modifications without explicit student approval.
4. **Study blocks preserve manual edits.** Scheduler regenerates `source: 'auto'` only.
5. **Student as root.** Every Neo4j query MUST filter by `student_email`. No cross-student queries permitted.
6. **Schema isolation across agents.** New field = migration + Pydantic update + Neo4j constraint update — all three layers — before any agent can use it.
7. **No agent-to-agent direct calls.** Coordination via shared tools.
8. **`store.py` uses `SET provider`, not `ON CREATE SET`.**
9. **No mental notes.** Write decisions/lessons/context to files (per AGENTS.md).
10. **In-app reading only.** Assignments open in full-screen viewport, not the LMS site. ("Consolidated learning environment — complete the work in-app, no escape hatches.")

---

## 11. Operational runbook

### 11.1 Local development

```bash
cd ~/code/pac-student-platform
docker compose up                  # web (8000) + agents (3100) + worker + neo4j + redis
# Dio at         http://localhost:8000
# Neo4j Browser  http://localhost:7474
# Agents service http://localhost:3100
# Local Qwen     http://192.168.1.22:8088 (workbench) — set QWEN_URL accordingly
```

`docker-compose.override.yml` provides dev overrides (volume mounts, hot reload).

### 11.2 LLM tier flip

```bash
# Use real Anthropic Claude across agents:
unset ANTHROPIC_BASE_URL
docker compose up agents

# Use local Qwen via the shim (cost sovereignty):
export ANTHROPIC_BASE_URL=http://web:8000/v1
docker compose up agents
```

### 11.3 Migrations

Run automatically at FastAPI startup via the `lifespan` hook. To add schema:

1. Pydantic field in `app/schema/models.py`
2. Migration file in `app/schema/migrations/NNN_*.cypher`
3. Neo4j constraint in the same migration if required
4. Restart `web` — migration runs idempotently

### 11.4 Manual sync trigger

```bash
curl -X POST http://localhost:8000/sync/mine \
  -H "Content-Type: application/json" \
  -d '{"student_email": "test@university.edu"}'
```

### 11.5 Reprocessing scripts

```
scripts/seed_skills.py                   bootstrap canonical skill catalog
scripts/tag_assignments_skills.py        retroactively tag existing assignments
scripts/link_assignments_to_modules.py   stitch assignments → course modules
scripts/reprocess_qwen_failures.py       retry material-extraction failures
scripts/reprocess_stub_assignments.py    flesh out placeholder assignments
scripts/reembed_chunks_to_jina.py        embedding-model migration tool
scripts/dev-loop.sh                      automated rebuild + test cycle
scripts/enhance-loop.sh                  agent-driven enhancement iteration
scripts/trello-sync.sh                   sync planning state to Trello
```

### 11.6 Adding a new university

1. Add an entry to `app/lms_config.py` (university domain → LMS type + api_base + label)
2. Mirror in `agents/src/university-portals.ts`
3. If SSO via Okta: drop a JSON skill file in `agents/skills/okta/<domain>_login.json`
4. Test with a real student account from that institution
5. (No code deploy needed for additional Okta institutions if `_default_login.json` works.)

---

## 12. Roadmap

### Phase 1 — MVP (in flight, Day-60 horizon per APP_BRIEF.md)

| Deliverable | Status |
|---|---|
| Sample data (10 students × courses + schedules) | ✅ Gio |
| Tech stack selection | ✅ FastAPI + Node.js agents + Neo4j + Redis + local Qwen |
| Core backend build | ✅ live (8 agents, mining + scheduling pipeline operational) |
| OECD Compass agency layer | ✅ live |
| RAG-grounded Coach | ✅ live |
| Remediation-aware study scheduler | ✅ live |
| Material extractor (Qwen-driven) | ✅ live |
| Multi-LMS integration (Canvas + Brightspace + Webcourses) | ✅ live |
| UTampa Okta login skill | ✅ live |
| Atrium Light theme + full-screen assignment viewport | ✅ live |
| Video transcription | ✅ live |
| Student focus group | ⏳ Gio |
| Canvas API POC with Heritage | ⏳ Brooke + Gio |
| Internal alpha test | ⏳ pending |
| Student beta (10-15 testers) | ⏳ Gio's network |
| Funding outreach prep (pitch deck + 1-pager) | ⏳ Brooke |
| Day-60 GO/NO-GO | ⏳ team decision |

### Phase 2 — Full launch

- Campus services agent operational — dining, events, facilities
- Push notifications (mobile or PWA)
- Self-serve onboarding flow polished
- Additional warm leads (3-5 more schools)
- Jina embedding migration completed across all chunks
- Streaming SSE in the Anthropic→OpenAI shim

### Phase 3 — Scale + monetize

- Behavioral data capture (app usage, study habits, event attendance, dining preferences, grade trajectories)
- Data product offerings (extracurricular orgs, athletic recruiters, marketers)
- Privacy/compliance framework (FERPA, COPPA-as-applicable)
- Institutional licensing deals (per-seat or per-student)
- Native mobile (iOS/Android)
- LearningGoal-Concept alignment edges + dashboards

### Anti-roadmap (deliberately NOT building)

- Rules-based priority logic — agents only, forever
- Per-institution custom code branches — all LMS variation goes through `lms_api` + per-LMS config + agent prompts
- Calendar deletion automation — additive-only is permanent
- External email reading — in-app modal only
- Cross-student aggregation queries without student_email filter — schema isolation is permanent
- Manual schema changes against production — three-layer governance, always
- Hard-coded study-block durations — score-based heuristic is the only ranker
- Generic LMS handlers with `if lms_type == 'canvas':` switching — config-driven, always

---

## 13. Reference index

### Codebase

```
pac-student-platform/
├── app/                            FastAPI Python service
│   ├── main.py                     entry point, lifespan, routers
│   ├── api/
│   │   ├── dio.py                  /dio/overview — landing-tab one-shot
│   │   ├── agency.py               /agency/* — OECD Compass goals + value
│   │   ├── coach.py                /api/coach/* — concept weaknesses
│   │   ├── lms.py                  /api/lms/* — multi-LMS endpoints (1186 LOC)
│   │   ├── brightspace.py          /api/brightspace/* — Brightspace-specific
│   │   ├── emails.py               email triage + in-app modal
│   │   ├── gmail_actions.py        /email/{gmail_id} — in-app reader
│   │   ├── calendar.py             week/month/event endpoints
│   │   ├── alerts.py               alerts + briefing cache
│   │   ├── portal.py               university portal navigation
│   │   ├── portfolio.py            student portfolio
│   │   ├── syllabus.py             syllabus processing
│   │   ├── skills.py               concept/skills tagging
│   │   ├── charts.py               chart generation
│   │   ├── profile.py              student profile CRUD
│   │   ├── chat.py                 routes to agents service
│   │   └── anthropic_shim.py       Anthropic → local Qwen translator
│   ├── auth/                       Google + Microsoft OAuth2 + provider detection
│   ├── sync/
│   │   ├── run.py                  token refresh + sync orchestration
│   │   ├── worker.py               background 15-min loop
│   │   ├── router.py               /sync/* endpoints
│   │   ├── grade_sync.py           LMS grade pull (240 LOC)
│   │   ├── material_extractor.py   Qwen-driven semantic understanding (653 LOC)
│   │   └── study_scheduler.py      remediation-aware :StudyBlock generator (441 LOC)
│   ├── mining/                     entity extraction + briefing cache
│   ├── graph/                      Neo4j queries, embedder, extractor
│   ├── nudges/                     study-recommendation orchestration
│   ├── planner/                    planner engine
│   ├── syllabus/                   syllabus processing helpers
│   ├── schema/                     Pydantic + migrations
│   ├── store.py                    Student CRUD (SET provider, not ON CREATE SET)
│   ├── neo4j_driver.py             Neo4j connection
│   ├── mongo.py                    Mongo connection
│   ├── qwen.py                     local Qwen 3.6 27B client (283 LOC)
│   ├── lms_config.py               University → LMS mapping (Python side)
│   └── templates/
│       ├── dashboard.html          (4261 LOC — Atrium Light theme)
│       ├── finalizing.html         onboarding finalization page
│       ├── base.html               layout
│       ├── login.html              login page
│       └── static/style.css        (5418 LOC — Atrium Light)
├── agents/                         Node.js + TS multi-agent service
│   ├── skills/
│   │   └── okta/
│   │       ├── _default_login.json         generic Okta flow
│   │       └── utampa.okta.com_login.json  UTampa-specific
│   └── src/
│       ├── agents/                 8 agents
│       ├── tools/                  13 tools
│       ├── orchestrator.ts         tool registry + agent factory
│       ├── server.ts               HTTP server (port 3100) — 820 LOC
│       ├── browser.ts              Playwright browser automation
│       ├── university-portals.ts   portal catalog (mirrors lms_config.py)
│       └── memory/mongo-store.ts   per-agent memory in Mongo
├── docs/
│   ├── ARCHITECTURE.md             this file
│   ├── schema_governance.md        three-layer schema enforcement
│   └── golden_record_schema.md     entity catalog
├── tests/                          test suite (skeleton)
├── scripts/                        dev tooling + reprocessing utilities
├── docker-compose.yml              web / agents / worker / neo4j / redis
├── docker-compose.override.yml     dev overrides
├── Dockerfile                      FastAPI + worker image
├── APP_BRIEF.md                    business case, 60-day timeline, team
├── CLAUDE.md                       agentic principle + architecture summary
├── AGENTS.md                       agent-runtime workspace conventions
├── SOUL.md / IDENTITY.md           OpenClaw workspace personality
├── PLAN.json / WORKFLOW.json       template plan + workflow board state
└── company-profile.json            product brand voice + GTM summary
```

### External integrations

| System | Auth | Status |
|---|---|---|
| Gmail | Google OAuth2 | ✅ live |
| Google Calendar | Google OAuth2 | ✅ live |
| Outlook | Microsoft OAuth2 | ✅ live |
| Microsoft Calendar | Microsoft OAuth2 | ✅ live |
| Canvas | OAuth2 + API token | ✅ live (UTampa via Okta) |
| Brightspace | OAuth2 + API key | ✅ live |
| Webcourses (UCF) | Canvas-under-hood | ✅ live |
| Blackboard / Moodle / D2L | Per-LMS | 🟡 mapped, untested |
| Okta SSO | Per-institution skills | ✅ UTampa, generic default |
| Anthropic Claude | API key | ✅ live (optional, via env) |
| Local Qwen 3.6 27B | Workbench HTTP | ✅ default for material extraction |

### Related platform memories (HiveMind RAG)

Dio is one of Travis's four active platforms. Cross-references for pattern transfer:

- **CAO Agent Platform** (`reference_architecture_canonical.md`) — multi-LOB ops automation for Carlos. Same FastAPI + TS dual-service shape, similar agent orchestration. CAO uses LangGraph (commit-state-machine); Dio uses `open-multi-agent` (Travis-contributed library).
- **Pattern: 12-node LangGraph commit** (`pattern_12_node_commit_graph.md`) — applicable if Dio adds chain-of-custody for grade writes or financial-aid actions (Phase 3+).
- **Pattern: V1+V2+V3 audit** (`pattern_v1_v2_v3_audit_chain.md`) — applicable to any future Dio action that mutates institutional records.
- **Pattern: Driver port + fail-closed** (`pattern_driver_port_fail_closed.md`) — applicable to LMS drivers when sandbox / institutional access lags ahead of build.
- **HiveMind shared agent memory** (`project_hivemind.md`) — Travis's cross-machine RAG; Dio's per-tenant `agents/src/memory/mongo-store.ts` could federate via HiveMind.

### Glossary

| Term | Meaning |
|---|---|
| Dio | Product name (consumer-facing) |
| pac-student-platform | Repo name (engineering-facing) |
| Dio_Gio | Workspace name in OpenClaw agent runtime (founder + product) |
| OECD Compass | OECD Learning Compass 2030 framework — student agency, learning direction, values |
| LearningGoal | Student-set semester intention (up to 3 per student) |
| StudentValue | Student-set "why" (1 per student) |
| Golden record | Canonical schema for entities (Deadline, ActionItem, etc.) — primary, never derived |
| Briefing | Agent-generated daily summary, cached in Neo4j |
| Nudge | Workload-aware study recommendation surfaced by the study-coach agent |
| Study block | Auto-scheduled prep time, written by the study scheduler. `source: 'auto'` vs `'manual'`. |
| Coach | RAG-grounded tutor agent — reasons over concept-tagged graph |
| Concept | Canonical idea/skill in the knowledge graph (cross-LMS) |
| LMSConcept | LMS-extracted concept tagged on an assignment |
| Chunk | Embedded chunk of course material (Neo4j vector index) |
| Qwen shim | `app/api/anthropic_shim.py` — translates Anthropic API calls to local Qwen |
| LMS | Learning Management System (Canvas, Brightspace, Schoology, Blackboard, etc.) |
| SIS | Student Information System (per APP_BRIEF.md data ontology) |
| Atrium Light | Current dashboard theme (5418-LOC CSS) |
