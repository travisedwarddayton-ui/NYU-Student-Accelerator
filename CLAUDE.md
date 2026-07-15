# NYU Student Accelerator — AI Student Platform for NYU Students

Independent fork of the Apostles codebase (repo history: pac-student-platform → Apostles),
rebranded for NYU students. The user-facing brand is **NYU Student Accelerator** ("Accelerator"
in chrome and assistant persona); NYU-violet palette per NYU's official brand guidelines.
This repo must NEVER be deployed over, or share state with, the Apostles installation.
Redesign spec: `docs/APOSTLES_REDESIGN.md` (historical). Deep architecture: `docs/ARCHITECTURE.md`
(note: ARCHITECTURE.md predates the FalkorDB/Voyage migration — where it disagrees with
code, code wins).

Faith/formation features from the parent codebase remain in the code but are OFF-BRAND here;
the persona sections below are inherited documentation of that machinery.

## Core Principle: Agentic, Not Rules-Based

**Every intelligent decision in this app is made by an LLM agent, not by hardcoded rules or date math.**

If you find yourself writing `if days_left <= 2: priority = CRITICAL` — stop. That decision
belongs to the agent, reasoning over the full student graph. The one exception: explicit,
documented scoring heuristics for *ordering* (e.g. the study scheduler's importance score).

## Persona Principles (Apostles-specific)

- **Barnabas is an encourager, not an authority.** No spiritual counsel, no pastoral role —
  refer to campus ministry. Broadly orthodox (Nicene), denominationally neutral; per-institution
  emphasis comes from config, never code branches.
- **Scripture is quoted verbatim from a licensed Bible API, always cited — never from model weights.**
- **Faith framing depth is student-controlled** (ambient / on-request / off). Respect it in every prompt.
- **Study is framed as stewardship** — of time, ability, opportunity. Nudges invite, never shame.
- **Formation data is sacred**: excluded from analytics, invisible to the institution, deletable
  by the student in one action.

## Actual Stack (post-migration reality)

- **Backend:** FastAPI (Python 3.12), `app/main.py` — routers + lifespan daemons
- **Agents:** Node.js/TypeScript service (`agents/`), `open-multi-agent` library, port 3100
- **Graph DB:** **FalkorDB** — one physically isolated graph per student (`student_<sanitized_email>`),
  accessed via `app/neo4j_driver.py` (misnomer kept for compat). NOT Neo4j.
- **Registry:** **MongoDB** (db `dio`) — student identity, OAuth tokens, LangGraph checkpoints,
  idempotency tombstones
- **Sessions:** Redis
- **Embeddings:** **Voyage AI** `voyage-3-large` (2048d) + `rerank-2.5` (`app/graph/embedder.py`,
  `app/graph/reranker.py`) — requires `VOYAGE_API_KEY`
- **LLM:** local Qwen via OpenAI-compatible server (`app/qwen.py`, `QWEN_URL`/`QWEN_MODEL`);
  the TS agents reach it through the Anthropic→OpenAI shim (`app/api/anthropic_shim.py`) via
  `ANTHROPIC_BASE_URL` — one env var flips the whole LLM tier to hosted Claude
- **Pipelines:** ~24 LangGraph graphs. WRITE pipelines use the Mongo checkpointer; READ-ONLY view
  composers deliberately drop it and cache Qwen synthesis by content hash in Mongo.

## Data Flow

1. Student logs in — OAuth (Google/Microsoft) or portal credentials (OpenClaw headless browser +
   per-institution SSO skills)
2. `post_auth_graph` fans out: profile / calendar / email / course sync → syllabus detection →
   per-course enrichment (`course_sync_graph`: fetch → chunk → Voyage embed → Qwen concepts) →
   syllabus calendar+resource pipelines → study coach
3. Worker loop (15 min, `app/sync/worker.py`): email/calendar sync → mining (entity extraction →
   golden record) → agent briefing cached on the Student node
4. Dashboard reads composed views (today/week/reports/course graphs) — all prose Qwen-synthesized

## Hard Constraints

- **Emails never open externally.** In-app `/email/{gmail_id}` modal only; `[[open:GMAIL_ID]]` markers.
- **Calendar is additive-only.** `calendar_add` + `calendar_enrich`; removals are suggestions.
- **Study blocks preserve manual edits.** Scheduler regenerates `source:'auto'` only. Formation
  blocks (`kind:'formation'`) and the student's Sabbath day are constraints, not gaps to fill.
- **Student as root.** Every query filters by `student_email` (belt) inside a per-student graph
  (suspenders). No cross-student queries.
- **Schema changes are three-layer:** Pydantic model + migration + enforcer registration
  (`app/schema/`), before any agent uses the field.
- **No agent-to-agent direct calls.** Coordination through shared tools.
- **`store.py` uses `SET provider`, not `ON CREATE SET`.**
- **Confessional isolation (ARCHITECTURAL DECISION — do not "simplify" away).** A student is
  grounded ONLY in material matching their confession, and the confession is set by their
  **university**, never the student. Isolate on the right axis (a FalkorDB graph = the
  separate-DB/schema unit):
  - **Shared confessional canon → one shared graph *per confession*** (`patristic_data`,
    `western_data`, future `reformed_data`, `lutheran_data`…). Canon (Philokalia, Summa,
    Calvin…) is stored + embedded ONCE per confession. **NEVER copy the canon per-institution**
    — that reintroduces the exact GPU/storage duplication the institution model exists to kill.
  - **Private coursework → one graph *per institution*** (dedups a college's shared textbook
    across its students; isolated between colleges).
  - **An institution is a POINTER, not a database:** `{confession → entitled canon graph(s),
    coursework_graph}`. Configuring a college = setting its confession.
  - **Enforcement is physical, not a filter:** the fail-CLOSED resolver hands the Coach ONLY the
    graph names the student's confession/institution entitles — an unentitled canon graph is
    never *named* in any Cypher, so cross-confession leakage is impossible by construction.
  - **Default fails CLOSED:** unknown/unconfigured institution → coursework + Scripture only, NO
    confessional canon. (⚠️ current `sources.available_keys(None)` is fail-OPEN — a bug to fix,
    paired with seeding institutions so the live demo doesn't lose all canon.)
  - Student source checkboxes only NARROW within the institution's confession ceiling — never
    cross confessions. See `docs/engineering/confessional_isolation_architecture.md`.

## Key Files

```
app/
├── main.py                 # routers, lifespan daemons (grade/agency/scheduler loops)
├── qwen.py                 # local LLM client (chat_json tolerates think-blocks)
├── api/                    # ~25 routers; homework.py is the writing coach surface
├── auth/                   # OAuth (Google+MS chained) ; api/portal.py = credential login
├── sync/                   # post_auth_graph, course_sync_graph, content_extractor,
│                           #   syllabus_* pipelines, study_scheduler, worker
├── mining/                 # email miner → golden record → alerts → briefing
├── graph/                  # embedder (Voyage), agent_projection (universal LMSChunk
│                           #   projection contract), semantic_search, enforcer-adjacent queries
├── schema/                 # models.py + enforcer.py + migrations/ (three-layer governance)
├── homework/ today/ courses/ learning/ concepts/  # LangGraph view/coach composers
└── templates/dashboard.html  # 8.5k-line monolith UI (retheme pending, Phase C)

agents/src/
├── agents/                 # 8 agents (assistant, email, lms, calendar, study-coach, ...)
├── tools/                  # neo4j_query, lms_api, openclaw browser, calendar_add/enrich, ...
├── login-graph/            # deterministic SSO LangGraph (Entra/Okta/Duo)
├── course-graph/           # deterministic LMS crawler (D2L/Canvas fan-out)
└── server.ts               # /invoke, /session/* routes
```

## Known Debt (see spec §8)

X-Student-Email auth bypass (fixing in Phase A) · 384/2048 vector-dim mismatch ·
Neo4j/FalkorDB split-brain in agents tools · mining counters bug · `/_legacy` duplication.
