# Engineering Design — LoginGraph (LangGraph-JS in the agents service)

**Status:** Draft 1 — pending user review.
**Scope:** Replace the linear `performMicrosoftLogin` / `performOktaLogin` /
`performShibbolethLogin` / default-branch code in `agents/src/server.ts` with a
LangGraph-JS state machine. Fixes the NYU + Microsoft Entra + Duo Push gap
observed today and lets new IdP/MFA combinations land as single nodes rather
than additions to a switch statement.

---

## 1. The bug that motivated this

NYU's flow: portal → SAML to `login.microsoftonline.com` → username step →
**Duo Push MFA** → back to portal.

Today's failure mode:
1. First `/session/login` call: agent reaches Microsoft, types username, lands
   on the Duo prompt. Returns `mfa_pending` to the UI (correct).
2. Browser session in the Chromium container still holds Microsoft's auth
   cookie from step 1.
3. A second `/session/login` POST arrives (UI retry, double-click, or polling
   path the FE took because Entra+Duo got classified as `mfa_kind: unknown`).
4. Agent navigates to the portal again. Microsoft recognises the session,
   skips the username step, goes straight to Duo MFA continuation.
5. `performMicrosoftLogin` blindly calls
   `waitForSelector('input[name="loginfmt"], #i0116', { timeout: 12000 })` and
   times out — that page never has `loginfmt`. 503 to user.

Two distinct gaps:
- **G1:** No state-detection layer ahead of the per-IdP flows — every IdP
  function assumes its own page shape rather than asking "what's currently on
  this page?"
- **G2:** `classifyOktaMfa` is Okta-only; Microsoft Entra + Duo gets
  `mfa_kind: 'unknown'`, which (per the existing UI behaviour) is what triggers
  the redundant second POST.

A LangGraph topology fixes both: G1 by making page-state classification its own
node that every per-IdP node consumes; G2 by adding a parallel
`classify_entra_mfa` node and routing on its output.

---

## 2. Topology

```
        ┌──────────────┐
START → │ navigate_to_ │
        │   portal     │
        └──────┬───────┘
               │
        ┌──────▼───────┐
        │ classify_    │  ←─ deterministic: inspect URL + DOM
        │  page_state  │     (no LLM)
        └──────┬───────┘
               │
   ┌───────────┼───────────────┬──────────────┬─────────────────┐
   ▼           ▼               ▼              ▼                 ▼
ms_username  okta_username   shib_username  generic_login    mfa_in_progress
   │           │               │              │                 │
   └─────┬─────┴───────┬───────┴───────┬──────┘                 │
         ▼             ▼               ▼                          │
     ms_password   okta_password   shib_password                  │
         │             │               │                          │
         └─────────────┴───────────────┴─────────┐                │
                                                 ▼                ▼
                                          ┌──────────────────────────┐
                                          │   classify_page_state    │   (re-enter)
                                          └──────────────┬───────────┘
                                                         │
                          ┌──────────────┬───────────────┼─────────────────┬───────────────┐
                          ▼              ▼               ▼                 ▼               ▼
                       kmsi_click    classify_mfa     login_error      portal_landed    redirect_settle
                                          │
                          ┌───────────────┼───────────────┬───────────────┐
                          ▼               ▼               ▼               ▼
                     duo_push_wait   duo_sms_capture okta_push_wait  totp_capture
                          │               │               │               │
                          └───────┬───────┴───────┬───────┴───────────────┘
                                  ▼               ▼
                          mfa_resolved      mfa_pending (return to caller, persisted)
                                  │
                                  ▼
                          classify_page_state (re-enter — should be portal_landed now)
                                  │
                                  ▼
                          ┌──────────────────┐
                          │ harvest_session  │  ← capture cookies, store in Redis
                          └────────┬─────────┘
                                   ▼
                                  END
```

Every per-IdP terminal step funnels back into `classify_page_state` rather
than assuming what comes next. This is what kills the NYU bug:
session-reused-Microsoft → `classify_page_state` returns `mfa_in_progress`
→ skip `ms_username` and `ms_password`, go straight to `classify_mfa`.

---

## 3. State schema

```ts
// agents/src/login-graph/state.ts

export type IdpKind =
  | 'microsoft_entra' | 'okta' | 'shibboleth' | 'generic' | 'unknown'

export type PageStateKind =
  | 'ms_username_form'   | 'ms_password_form'  | 'ms_kmsi'
  | 'okta_username_form' | 'okta_password_form' | 'okta_widget'
  | 'shib_login_form'
  | 'generic_login_form'
  | 'mfa_in_progress'
  | 'login_error'
  | 'redirect_settle'   // intermediate, retry classify after a tick
  | 'portal_landed'
  | 'unknown'

export type MfaKind =
  | 'duo_push' | 'duo_sms' | 'duo_totp'
  | 'okta_push' | 'okta_sms' | 'okta_totp' | 'okta_email'
  | 'authenticator_app'
  | 'unknown'

export interface LoginState {
  // ─── input (set once at START) ────────────────────────────────────────
  studentEmail: string
  password: string                    // never persisted; redacted from checkpoints
  portalUrl: string
  universityDomain: string            // e.g. "nyu.edu"
  sessionId: string                   // short id used for log/screenshot grouping
  resumeFromCheckpoint?: string       // when called for MFA continuation

  // ─── browser handle (held externally in a per-session registry) ───────
  // Not in the LangGraph state itself — keyed by sessionId in a Map<sessionId, Page>.
  // State carries only the sessionId; nodes look up the Page when they need it.

  // ─── classification outputs ───────────────────────────────────────────
  detectedIdp?: IdpKind
  currentPageState?: PageStateKind
  currentUrl?: string
  currentTitle?: string
  classifyAttempts: number             // bounded retry on redirect_settle (max 5)

  // ─── progress tracking ────────────────────────────────────────────────
  usernameTyped: boolean
  passwordTyped: boolean
  kmsiClicked: boolean
  detectedMfaKind?: MfaKind
  mfaStartedAt?: number                // ms epoch; for push-wait timeout
  mfaPollCount: number                 // bounded — see §4 budgets

  // ─── outcomes ─────────────────────────────────────────────────────────
  // exactly one of these will be set when the graph ends
  outcome?:
    | { kind: 'authenticated', cookies: SerializedCookie[] }
    | { kind: 'mfa_pending', mfaKind: MfaKind, pollKey: string, message: string }
    | { kind: 'error', code: ErrorCode, message: string, recoverableHint?: string }

  // ─── observability ────────────────────────────────────────────────────
  trace: TraceEntry[]                  // { node, at, url, pageState, mfaKind, note }
}

export interface SerializedCookie {
  name: string; value: string; domain: string; path: string
  expires?: number; httpOnly?: boolean; secure?: boolean; sameSite?: string
}

export type ErrorCode =
  | 'PORTAL_UNREACHABLE'   // navigate_to_portal failed
  | 'INVALID_CREDENTIALS'  // explicit IdP "wrong password" message
  | 'NO_LOGIN_FORM'        // classify_page_state stuck on 'unknown' after retries
  | 'MFA_TIMED_OUT'        // push not approved within budget
  | 'MFA_DENIED'           // user tapped "Deny"
  | 'REDIRECT_LOOP'        // classify_page_state oscillated
  | 'BROWSER_CRASH'        // CDP error
  | 'UNEXPECTED'           // catch-all with stack

export interface TraceEntry {
  node: string
  at: number
  url: string
  pageState: PageStateKind | undefined
  mfaKind?: MfaKind
  note?: string
}
```

**Persistence rules:**
- `password` is redacted from any persisted checkpoint (replaced with
  `"[REDACTED]"`) — checkpoints exist for resumability across MFA waits but
  must never store credentials.
- `cookies` only leave the graph via the `outcome` path; never logged.
- `trace` is the durable observability — written to the agents log, optionally
  to Mongo for retro-analysis.

---

## 4. Node specifications

Format per [[feedback-engineering-plan-depth]]: Reads / Writes / Algorithm /
Output rules / Failure modes.

### 4.1 `navigate_to_portal`
- **Reads:** `portalUrl`, `sessionId`.
- **Writes:** `currentUrl`, `currentTitle`, appends to `trace`.
- **Algorithm:**
  1. Look up `Page` in the session registry.
  2. `page.goto(portalUrl, { waitUntil: 'domcontentloaded', timeout: 30_000 })`.
  3. Sleep 2s for client-side redirects to settle.
  4. Read URL + title.
- **Failure modes:** any goto error → outcome=`{ kind:'error', code:'PORTAL_UNREACHABLE', message: err.message }`. Goes to `END`.
- **Test:** mock Page; assert state populated.

### 4.2 `classify_page_state` — the keystone node
- **Reads:** `currentUrl`, `currentTitle`, plus reads the page DOM directly.
- **Writes:** `currentPageState`, possibly `detectedIdp`, increments `classifyAttempts`.
- **Algorithm:** PURELY DETERMINISTIC. No LLM. Inspect URL + DOM:
  1. Identify host (`login.microsoftonline.com` → microsoft_entra; `*.okta.com` → okta; `*/idp/*` or `*shibboleth*` → shibboleth).
  2. Probe DOM selectors in priority order. First match wins:
     - `input[name="loginfmt"], #i0116` AND visible → `ms_username_form`
     - `input[name="passwd"], #i0118` AND visible → `ms_password_form`
     - `#KmsiCheckboxField, #idSIButton9[value*="Yes" i]` → `ms_kmsi`
     - Body text contains "Approve with MFA (Duo)" / "Sent a push to your" / "Open the Okta Verify app" / "Enter the code we sent" / "Approve sign-in request" → `mfa_in_progress`
     - `input[name="identifier"], input[name="username"][placeholder*="Okta" i]` → `okta_username_form`
     - `input[name="credentials.passcode"], input[name="password"]` on `*.okta.com` → `okta_password_form`
     - Body matches `invalid credentials|incorrect username or password|account doesn't exist|access denied` → `login_error`
     - URL host matches the portal's expected post-auth host AND no login form present → `portal_landed`
     - Any meta-refresh / 30x in flight OR URL changed in last 1s → `redirect_settle`
     - Else → `unknown`
- **Output rules:** `classifyAttempts` capped at 5. If exceeded with `unknown` → outcome=`{ kind:'error', code:'NO_LOGIN_FORM' }`. If `redirect_settle` returned: sleep 1.5s and re-enter THIS node (loop edge with cap).
- **Failure modes:** DOM read fails → page crashed → outcome=`{ code:'BROWSER_CRASH' }`.
- **Tests:** golden HTML fixtures for each known page kind, assert classification.

### 4.3 `ms_username` / `ms_password` / `ms_kmsi`
- **`ms_username`** (server.ts:271-285 today):
  - Type `studentEmail` into `input[name="loginfmt"]`.
  - Click `#idSIButton9`.
  - **Crucially:** does NOT wait for the password form. Just submits; the next node is `classify_page_state` which will figure out what came back.
- **`ms_password`** (was inline in performMicrosoftLogin):
  - Type `password` into `input[name="passwd"]`.
  - Click `#idSIButton9`.
  - Same idempotency: just submit, classify next.
- **`ms_kmsi`** (new — was never explicit):
  - Click "No" on "Stay signed in?" (`#idBtn_Back` or `input[id="idBtn_Back"]`).
  - Some tenants force-redirect on KMSI submit; just click and re-classify.

### 4.4 `okta_username` / `okta_password` / `okta_widget`
Mirror the MS nodes, with Okta selectors (`input[name="identifier"]`,
`input[name="credentials.passcode"]`, `input[type="submit"]`). Existing
`performOktaLogin` body becomes two nodes.

### 4.5 `shib_login` / `generic_login`
Same shape. Generic handles "any form with a username + password field" —
existing default-branch behaviour from server.ts:999-1015.

### 4.6 `classify_mfa` — **new, replaces single-IdP classifyOktaMfa**
- **Reads:** page DOM.
- **Writes:** `detectedMfaKind`.
- **Algorithm:** DETERMINISTIC. Probe in priority order:
  - URL on `*.duosecurity.com` OR body contains "Duo Push" → `duo_push`
  - Duo iframe AND "phone call" / "passcode" UI elements → `duo_sms` or `duo_totp` per text
  - Body contains "Open the Okta Verify app" → `okta_push`
  - Body contains "Enter the code we sent to" + phone-formatted string → `okta_sms`
  - Body contains "Enter a code from the authenticator app" → `okta_totp` / `authenticator_app`
  - Body contains "Sent a code to your email" → `okta_email`
  - Else → `unknown`
- **Tests:** HTML fixtures for each MFA kind, including the NYU "Approve with MFA (Duo)" page that today gets `unknown`.

### 4.7 `duo_push_wait` / `okta_push_wait`
- **Reads:** sessionId.
- **Writes:** outcome (when resolved) OR `mfaPollCount`.
- **Algorithm:**
  1. Up to `MFA_PUSH_WAIT_BUDGET_MS = 90_000` total.
  2. Poll loop: every 2s, re-classify page state.
     - If `portal_landed` or off MFA host → outcome=`{ kind:'authenticated' }` after running `harvest_session`.
     - If body shows "Request denied" / "We didn't recognise the device" → outcome=`{ code:'MFA_DENIED' }`.
     - If still `mfa_in_progress` → continue.
  3. Budget exhausted → **DO NOT** mark as error. Instead set
     `outcome={ kind:'mfa_pending', mfaKind, pollKey: sessionId, message }`
     and END. Caller (FastAPI) holds the sessionId, can re-enter the graph
     later with `resumeFromCheckpoint=sessionId` to continue polling.
- **Failure modes:** Page crash → `BROWSER_CRASH`.
- **Tests:** sim page that flips from MFA-page to portal-page after N polls; assert outcome=authenticated.

### 4.8 `duo_sms_capture` / `okta_sms_capture` / `totp_capture`
- These CANNOT complete headless — they need the student to type a code.
- **Algorithm:** snapshot the page state into the session registry, set
  outcome=`{ kind:'mfa_pending', mfaKind, pollKey: sessionId, message:'Enter the SMS code below.' }`, END.
- A separate graph entry point (`continue_with_code` — see §5) consumes the
  code and continues.

### 4.9 `harvest_session`
- **Reads:** sessionId.
- **Writes:** `outcome.cookies`.
- **Algorithm:**
  1. `page.cookies()` → serialise to `SerializedCookie[]`.
  2. Optionally re-navigate to the portal home to capture any cookies set by
     the post-MFA redirect.
  3. Persist to Redis under key `dio:session:{sessionId}` with TTL = cookie max-age.

### 4.10 `error_handler` (terminal)
- Any node that sets `outcome.kind === 'error'` short-circuits to END. The
  graph-level error handler logs `state.trace` + screenshot path.

---

## 5. Edges (conditional routing)

```ts
const router = (state: LoginState): string => {
  if (state.outcome) return END  // already terminal

  switch (state.currentPageState) {
    case 'ms_username_form':    return 'ms_username'
    case 'ms_password_form':    return 'ms_password'
    case 'ms_kmsi':             return 'ms_kmsi'
    case 'okta_username_form':  return state.usernameTyped ? 'classify_page_state' : 'okta_username'
    case 'okta_password_form':  return 'okta_password'
    case 'shib_login_form':     return 'shib_login'
    case 'generic_login_form':  return 'generic_login'
    case 'mfa_in_progress':     return 'classify_mfa'
    case 'redirect_settle':     return 'classify_page_state'  // loops, capped via classifyAttempts
    case 'login_error':         return END  // outcome set inside classify_page_state
    case 'portal_landed':       return 'harvest_session'
    case 'unknown':
    default:                    return state.classifyAttempts >= 5 ? END : 'classify_page_state'
  }
}

const mfaRouter = (state: LoginState): string => {
  switch (state.detectedMfaKind) {
    case 'duo_push':    return 'duo_push_wait'
    case 'okta_push':   return 'okta_push_wait'
    case 'duo_sms':
    case 'okta_sms':    return 'sms_capture'
    case 'duo_totp':
    case 'okta_totp':
    case 'authenticator_app':
                         return 'totp_capture'
    case 'okta_email':   return 'email_code_capture'
    case 'unknown':
    default:             return 'classify_page_state'  // re-classify; sometimes the MFA page rerenders
  }
}
```

`usernameTyped` / `passwordTyped` guards prevent infinite re-typing if a step
fails to navigate.

---

## 6. Externals & wiring

### 6.1 Session registry (TypeScript, not in LangGraph state)
```ts
// agents/src/login-graph/registry.ts
const sessions = new Map<string, { page: Page, browser: Browser, createdAt: number }>()
export function getPage(sessionId: string): Page | undefined { ... }
export function adoptPage(sessionId: string, page: Page, browser: Browser): void { ... }
export function closeSession(sessionId: string): Promise<void> { ... }
// GC: sweep entries older than 10 min every minute.
```

Page handles aren't checkpoint-serialisable — they live here, keyed by sessionId.

### 6.2 LangGraph checkpointer
- `MemorySaver` for now (sessions are short-lived).
- Future: `RedisSaver` for cross-restart MFA resume (the agents container can
  restart and a pending MFA can still continue). Out of scope for the bug fix.

### 6.3 Express endpoints (in `server.ts`)
- `POST /session/login`:
  - Create sessionId, browser, page; register them.
  - Compile + invoke the LoginGraph with initial state.
  - Return outcome to FastAPI. If `mfa_pending`, the sessionId stays alive in
    the registry; FastAPI returns it to the UI for polling.
- `POST /session/confirm` (existing, repurposed):
  - Looks up sessionId, re-enters the graph at `duo_push_wait` /
    `okta_push_wait` (or the appropriate capture node if user supplied a
    code). Returns updated outcome.
- `POST /session/sms-code` (existing):
  - As above; supplies the code as additional state to the resume.

### 6.4 FastAPI side (`app/api/portal.py`)
- Unchanged URL / response contract. The handler still calls
  `agent_service_url/session/login` and returns the same shapes
  (`{success, mfa_pending, redirect_to_oauth, ...}`).
- The 503-when-double-clicked behaviour goes away because the second POST now
  routes into `mfa_in_progress` correctly instead of timing out.

---

## 7. Budgets

| Knob | Value | Purpose |
|---|---|---|
| `classify_page_state` retry cap | 5 | prevent oscillation loops |
| Push MFA poll budget | 90s | how long to hold the request open before returning `mfa_pending` |
| Push MFA poll interval | 2s | balance latency vs DOM-thrash |
| SMS / TOTP poll budget | 5s | just snapshot and return — user must enter code |
| Total LoginGraph wall-clock cap | 180s | hard ceiling; outcome={code:'UNEXPECTED'} on hit |
| Page handle GC interval | 60s | sweep stale sessions |
| Session handle TTL | 600s | cap on how long a page handle stays in registry |

---

## 8. Failure mode → recoverable hint table

When `outcome.kind === 'error'` the UI shows `message`; `recoverableHint` is
optional UX guidance.

| ErrorCode | Hint |
|---|---|
| `PORTAL_UNREACHABLE` | "We couldn't reach `<portal>`. Check the URL is correct, or try again in a minute." |
| `INVALID_CREDENTIALS` | (from IdP message — no hint) |
| `NO_LOGIN_FORM` | "We couldn't find a login form on this page. Send the URL to support so we can add it." |
| `MFA_TIMED_OUT` | "MFA approval timed out. Tap Sign In again and approve faster on your phone." |
| `MFA_DENIED` | "MFA was denied on your device. Sign in again only if that was a mistake." |
| `REDIRECT_LOOP` | "The portal is redirecting in a loop. Try again, or contact support." |
| `BROWSER_CRASH` | "Something went wrong with the headless browser. Try again." |
| `UNEXPECTED` | (stack-shaped; show generic msg, full detail in logs) |

---

## 9. Migration plan

Two-phase, low-risk:

**Phase A — Surgical bug fix without LangGraph** (~30 min):
Land a minimal patch *inside the existing procedural code* so NYU works *today*:
- Add Microsoft+Duo branch to `classifyOktaMfa` → rename it `classifyMfa` and
  return `'duo_push' | 'duo_sms' | 'duo_totp' | 'okta_*' | 'unknown'`.
- Make `performMicrosoftLogin` tolerant of missing `loginfmt`: if the page
  has the Duo prompt instead, return early so the caller's `getPageState`
  picks it up.
- Have `/api/portal/login` (web) and `/session/login` (agents) treat
  `duo_push` the same way they treat `okta_push` for polling.

**Phase B — LangGraph cutover** (~3-5h depending on test coverage):
- Add `@langchain/langgraph` to `agents/package.json`.
- Create `agents/src/login-graph/` with `state.ts`, `nodes.ts`, `graph.ts`,
  `registry.ts`.
- Move the per-IdP code from `server.ts` into nodes; `server.ts`'s
  `/session/login` becomes a thin wrapper that builds initial state, invokes
  the compiled graph, and returns the outcome.
- Add HTML fixture tests (one per page state in §4.2 and per MFA kind in §4.6).
- Run NYU + UTampa flows end-to-end; compare cookies harvested vs pre-LangGraph.

If Phase A alone fixes the NYU case acceptably, Phase B becomes a planned
refactor with no schedule pressure. If Phase A reveals other state-machine
gaps (likely), Phase B becomes the right home for them.

---

## 10. Open questions for user

1. **Phase A first, then Phase B**, or **straight to Phase B**? (Phase A unblocks NYU faster but adds throwaway code.)
2. Should the LoginGraph live as `agents/src/login-graph/` alongside the existing tools, or as a sibling package (`@dio/login-graph`) for reuse outside agents? (I'd default to in-tree.)
3. Push MFA budget (currently 90s) — keep, lower (40s, "tap faster"), or higher (180s)?
4. Do you want SMS / TOTP capture in scope for this pass, or stub them to return `mfa_pending` and revisit? (UTampa is the SMS case; ARCHITECTURE.md lists it as live, so probably keep.)
5. `RedisSaver` cross-restart checkpointing: in scope here, or follow-up?
6. Per [[project-architect-developer-pattern]] — once this spec is approved, hand the node-body implementations to Qwen-Coder against the typed contracts? (My preference: yes for nodes 4.3-4.6 which are mechanical Puppeteer; Claude codes the routing + state machine wiring; Claude verifies each Qwen-produced node against the fixture tests.)
