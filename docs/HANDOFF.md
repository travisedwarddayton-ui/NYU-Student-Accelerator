# Apostles — Work Handoff / Context Save

_Last updated: 2026-07-07. This file is the resume-point when continuing work,
especially when moving development onto **deathstar**._

## What this is

Apostles is a rebrand + refocus of the former **Dio** student platform
(`pac-student-platform`) for **Christian higher education**. Mission: help bring
the major Christian traditions together (Protestant, Catholic, Orthodox) —
modeled on the founder's journey from Baptist to Eastern Orthodoxy; patron
St. Tarasios. See `docs/APOSTLES_REDESIGN.md` for the full product spec.

Pilot institution: **GM Euphemia Orthodox Theological Academy** — `gme.populiweb.com`.

## Where it runs

- **Primary runtime: deathstar** (Tailscale `100.96.65.107`, 16c / 60GB / RTX 4090).
  - vllm serving `qwen3-30b` on host `:8000` — the app's LLM tier points here via
    `host.docker.internal` (see `docker-compose.override.yml`).
  - App URL (tailnet): **http://100.96.65.107:8080** (web UI stack).
  - Agents service republished on **3110** (host 3100 taken by another app).
  - Docker needs **sudo** on deathstar (user not in docker group; passwordless sudo OK).
  - Compose build needs `COMPOSE_BAKE=false DOCKER_BUILDKIT=0` (buildx not installed).
- The laptop (mars) was used only for editing; all builds/runs happen on deathstar.
- **No GitHub remote exists yet** — `origin` is set to
  `git@github.com:travisedwarddayton-ui/Apostles.git` but the repo hasn't been
  created (needs `gh auth login` or manual creation, then `git push -u origin main`).
  Until then, history moves between machines by mirroring the repo (incl. `.git`).

## Done so far (all committed)

1. **Rebrand** Dio → Apostles: product name across templates, titles, health endpoint
   (`apostles-platform`), favicon/theme-color; `company-profile.json` rewritten for the
   Christian-HE segment (data-monetization stream removed); `CLAUDE.md` rewritten to
   match the real stack.
2. **Retheme**: warm-paper/ink-navy/liturgical-gold palette in `dashboard.html` +
   `static/style.css`, both light and dark. No NYU purple / Udacity blue remain.
3. **Populi-first login** (`app/templates/login.html`): university picker removed; step 1
   is the school's Populi subdomain (`<school>.populiweb.com`).
4. **Faith config** (`app/faith_config.py`): per-institution doctrinal profile mirroring
   `lms_config.py`; `store.py` seeds `Student.faith_framing` on create.
5. **deathstar deploy**: web stack (web + FalkorDB + Mongo + Redis) running & verified.
6. **Populi platform wiring**: `'populi'` added to `LmsPlatform` in
   `agents/src/course-graph/{state,graph}.ts`.

## In flight — Populi ingestion (task #7)

**Approach (confirmed against the existing code):** log in AS the student via headless
browser (OpenClaw) → capture session cookies into a `:PortalSession` → crawl Populi with
those cookies. NOT the admin `api2` bearer-key path. The existing NYU/Brightspace path in
`agents/src/course-graph/api.ts` does exactly this (`Cookie: buildCookieHeader(...)`).

**Still to build:**
- `agents/src/login-graph/` — a `populi` login path (Populi = username/password form +
  optional "login approval" verification code; far simpler than the Okta/Duo SSO schools).
- `agents/src/course-graph/nodes.ts` — `populi` branches in `listCourses`, `fetchModules`
  (Populi "lessons"), `fetchAssignments`, `fetchSyllabus`, resources/grades.
- `app/sync/material_extractor.py` — a `populi` case in `_fetch` (download course files
  with the same `:PortalSession` cookies).

**BLOCKER:** Populi's login is a JavaScript SPA — its authenticated course/lesson/assignment
endpoints and DOM cannot be reverse-engineered from outside. Need one live session capture of
`gme.populiweb.com`: either **a HAR export** (DevTools → Network → click through My Courses →
course → Lessons → Files → Assignment → Save all as HAR) or **test credentials** so the
headless browser on deathstar can log in and capture the endpoints. Everything downstream
(chunk → Voyage embed → Qwen concepts) is unchanged once the fetchers are written.

## Agent stack on deathstar

Images built (`openclaw:local`, `apostles-agents`). Bringing them up hit a stale
`pac-openclaw` container name conflict — remove the old container then
`sudo docker compose up -d agents` (brings up chromium + openclaw + agents + deps).
NOTE: agent behavior/persona work is **deferred by the user** — do not edit agent system
prompts or add the "Barnabas" persona until explicitly asked. UI/branding only.

## Known debt (from the full-codebase audit; see redesign spec §8)

1. `X-Student-Email` header bypasses session auth (`app/auth_utils.py`) + CORS `*` — fix first.
2. Vector-dim mismatch: 384-d indexes vs 2048-d Voyage embeddings.
3. Neo4j/FalkorDB split-brain in the agents tool layer.
4. Mining counters referenced before assignment (`email_miner`).
5. `/_legacy` endpoint duplication + dead code.

## Dev workflow

Edit → build/run on deathstar. Docker on deathstar requires
`sudo COMPOSE_BAKE=false DOCKER_BUILDKIT=0 docker compose ...`. Repo lives at
`~/code/Apostles` on both machines with full git history.
