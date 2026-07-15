/**
 * LoginGraph nodes — design §4.
 *
 * Each node:
 *   - Reads relevant LoginState fields and looks up the Page from the registry.
 *   - Returns a partial-state update (Annotation reducers apply it).
 *   - Appends to the `trace` for observability.
 *   - On unrecoverable failure, sets `outcome.kind = 'error'` and the graph
 *     short-circuits at the next router decision.
 *
 * Page handles never appear in state — registry-keyed only.
 */
import type { Page } from 'puppeteer-core'
import type { LoginState, LoginStateUpdate, TraceEntry } from './state.js'
import { BUDGETS } from './state.js'
import { getPage } from './registry.js'
import { classifyPageState, classifyMfa } from './classifiers.js'

/**
 * Wait until the page state changes from `currentState`, OR `timeoutMs`
 * elapses. Needed because Microsoft / Okta post-submit transitions are
 * not navigation events (they're XHR-driven state machines), so neither
 * `page.waitForNavigation()` nor a fixed sleep is reliable.
 */
async function waitForStateChange(
  page: Page,
  currentState: string,
  timeoutMs = 8_000,
): Promise<void> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    await new Promise(r => setTimeout(r, 500))
    try {
      const probe = await classifyPageState(page)
      if (probe.pageState !== currentState && probe.pageState !== 'redirect_settle') {
        return
      }
    } catch {
      // Page reload or transient error — keep polling.
    }
  }
}

function appendTrace(state: LoginState, entry: Omit<TraceEntry, 'at'>): TraceEntry[] {
  return [{ ...entry, at: Date.now() }]
}

function logTrace(state: LoginState, node: string, note?: string): TraceEntry[] {
  return appendTrace(state, {
    node,
    url: state.currentUrl ?? '',
    pageState: state.currentPageState,
    mfaKind: state.detectedMfaKind,
    note,
  })
}

// ─── 4.1 navigate_to_portal ─────────────────────────────────────────────
export async function navigateToPortal(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) {
    return {
      outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'No browser page registered for session' },
      trace: logTrace(state, 'navigate_to_portal', 'no page in registry'),
    }
  }
  try {
    await page.goto(state.portalUrl, { waitUntil: 'domcontentloaded', timeout: 30_000 })
    await new Promise(r => setTimeout(r, 2000))
    const url = page.url()
    const title = await page.title().catch(() => '')
    console.log(`[login-graph] navigate_to_portal → ${url}`)
    return {
      currentUrl: url,
      currentTitle: title,
      trace: logTrace({ ...state, currentUrl: url }, 'navigate_to_portal'),
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: {
        kind: 'error', code: 'PORTAL_UNREACHABLE',
        message: msg,
        recoverableHint: `We couldn't reach ${state.portalUrl}. Check the URL is correct, or try again in a minute.`,
      },
      trace: logTrace(state, 'navigate_to_portal', `failed: ${msg}`),
    }
  }
}

// ─── 4.2 classify_page_state ─────────────────────────────────────────────
export async function classify(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) {
    return {
      outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'Session page is gone' },
      trace: logTrace(state, 'classify_page_state', 'no page'),
    }
  }

  const attempts = (state.classifyAttempts ?? 0) + 1
  let result
  try {
    result = await classifyPageState(page)
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: { kind: 'error', code: 'BROWSER_CRASH', message: msg },
      trace: logTrace(state, 'classify_page_state', `crash: ${msg}`),
    }
  }

  // Retry budget exceeded on 'unknown' or 'redirect_settle'
  if ((result.pageState === 'unknown' || result.pageState === 'redirect_settle') &&
      attempts >= BUDGETS.CLASSIFY_RETRY_CAP) {
    return {
      classifyAttempts: attempts,
      currentPageState: result.pageState,
      currentUrl: result.url,
      currentTitle: result.title,
      detectedIdp: result.idp,
      outcome: {
        kind: 'error',
        code: 'NO_LOGIN_FORM',
        message: `Could not classify the page after ${attempts} attempts (last state: ${result.pageState}, url: ${result.url})`,
        recoverableHint: "We couldn't find a login form on this page. Send the URL to support so we can add it.",
      },
      trace: logTrace(
        { ...state, currentUrl: result.url, currentPageState: result.pageState },
        'classify_page_state',
        `gave up after ${attempts}`,
      ),
    }
  }

  // 'redirect_settle' — sleep then loop back to classify
  if (result.pageState === 'redirect_settle') {
    await new Promise(r => setTimeout(r, 1500))
  }

  // 'login_error' — extract message and terminate
  if (result.pageState === 'login_error') {
    return {
      classifyAttempts: attempts,
      currentPageState: result.pageState,
      currentUrl: result.url,
      currentTitle: result.title,
      detectedIdp: result.idp,
      outcome: {
        kind: 'error',
        code: 'INVALID_CREDENTIALS',
        message: 'Invalid credentials. Please check your username and password.',
      },
      trace: logTrace({ ...state, currentUrl: result.url }, 'classify_page_state', 'login_error'),
    }
  }

  console.log(`[login-graph] classify → ${result.pageState} @ ${result.url}`)

  // Per-transition snapshot — only on the FIRST time we see this state to
  // avoid filling disk with retries of the same state. Filename carries the
  // sessionId and the pageState so it's trivial to correlate with logs.
  if (state.currentPageState !== result.pageState) {
    try {
      const safeSession = state.sessionId.replace(/[^a-z0-9_-]/gi, '_')
      const shotPath = `/tmp/login-graph-${safeSession}-${attempts}-${result.pageState}.png` as `${string}.png`
      await page.screenshot({ path: shotPath, fullPage: true })
      console.log(`[login-graph] snapshot ${shotPath}`)
    } catch (e) {
      console.warn(`[login-graph] snapshot failed: ${e instanceof Error ? e.message : e}`)
    }
  }

  return {
    classifyAttempts: attempts,
    currentPageState: result.pageState,
    currentUrl: result.url,
    currentTitle: result.title,
    detectedIdp: result.idp,
    trace: logTrace(
      { ...state, currentUrl: result.url, currentPageState: result.pageState, detectedIdp: result.idp },
      'classify_page_state',
    ),
  }
}

// ─── 4.3 ms_username / ms_password / ms_kmsi ────────────────────────────
export async function msUsername(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) return { outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'no page' } }
  try {
    await page.evaluate(() => {
      const el = document.querySelector<HTMLInputElement>('input[name="loginfmt"], #i0116')
      if (el) el.value = ''
    })
    await page.focus('input[name="loginfmt"], #i0116')
    await page.type('input[name="loginfmt"], #i0116', state.studentEmail, { delay: 40 })
    await page.click('#idSIButton9')
    // Microsoft's post-submit transition is XHR-driven (not a navigation),
    // so a fixed sleep can miss it. Poll classify until the page advances.
    await waitForStateChange(page, 'ms_username_form', 10_000)
    return {
      usernameTyped: true,
      classifyAttempts: 0,                                 // reset retry budget for next classify
      trace: logTrace(state, 'ms_username'),
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: { kind: 'error', code: 'UNEXPECTED', message: `ms_username: ${msg}` },
      trace: logTrace(state, 'ms_username', `failed: ${msg}`),
    }
  }
}

export async function msPassword(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) return { outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'no page' } }
  try {
    await page.evaluate(() => {
      const el = document.querySelector<HTMLInputElement>('input[name="passwd"], #i0118')
      if (el) el.value = ''
    })
    await page.focus('input[name="passwd"], #i0118')
    await page.type('input[name="passwd"], #i0118', state.password, { delay: 40 })
    await page.click('#idSIButton9')
    // Wait for actual transition (KMSI / MFA / portal), not a fixed sleep.
    await waitForStateChange(page, 'ms_password_form', 10_000)
    return {
      passwordTyped: true,
      classifyAttempts: 0,
      trace: logTrace(state, 'ms_password'),
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: { kind: 'error', code: 'UNEXPECTED', message: `ms_password: ${msg}` },
      trace: logTrace(state, 'ms_password', `failed: ${msg}`),
    }
  }
}

export async function msKmsi(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) return { outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'no page' } }
  try {
    // Click "No" — don't keep ourselves signed in on a headless instance.
    // If #idBtn_Back isn't present, just click idSIButton9 ("Yes") to advance.
    const noBtn = await page.$('#idBtn_Back')
    if (noBtn) await noBtn.click()
    else await page.click('#idSIButton9').catch(() => {})
    await new Promise(r => setTimeout(r, 2000))
    return {
      kmsiClicked: true,
      classifyAttempts: 0,
      trace: logTrace(state, 'ms_kmsi'),
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: { kind: 'error', code: 'UNEXPECTED', message: `ms_kmsi: ${msg}` },
      trace: logTrace(state, 'ms_kmsi', `failed: ${msg}`),
    }
  }
}

// ─── 4.4 okta_username / okta_password ─────────────────────────────────
export async function oktaUsername(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) return { outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'no page' } }
  try {
    await page.focus('input[name="identifier"]')
    await page.type('input[name="identifier"]', state.studentEmail, { delay: 40 })
    await page.click('input[type="submit"], button[type="submit"]').catch(() => {})
    await page.keyboard.press('Enter').catch(() => {})
    await waitForStateChange(page, 'okta_username_form', 10_000)
    return {
      usernameTyped: true,
      classifyAttempts: 0,
      trace: logTrace(state, 'okta_username'),
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: { kind: 'error', code: 'UNEXPECTED', message: `okta_username: ${msg}` },
      trace: logTrace(state, 'okta_username', `failed: ${msg}`),
    }
  }
}

export async function oktaPassword(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) return { outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'no page' } }
  try {
    const sel = 'input[name="credentials.passcode"], input[name="password"][type="password"]'
    await page.focus(sel)
    await page.type(sel, state.password, { delay: 40 })
    await page.click('input[type="submit"], button[type="submit"]').catch(() => {})
    await page.keyboard.press('Enter').catch(() => {})
    await waitForStateChange(page, 'okta_password_form', 10_000)
    return {
      passwordTyped: true,
      classifyAttempts: 0,
      trace: logTrace(state, 'okta_password'),
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: { kind: 'error', code: 'UNEXPECTED', message: `okta_password: ${msg}` },
      trace: logTrace(state, 'okta_password', `failed: ${msg}`),
    }
  }
}

// ─── 4.5 generic / shibboleth fallback ─────────────────────────────────
export async function genericLogin(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) return { outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'no page' } }
  try {
    const userField = await page.$('input[type="email"], input[type="text"], input[name="username"], input[name="user"]')
    const pwField   = await page.$('input[type="password"]')
    if (!userField || !pwField) {
      return {
        outcome: { kind: 'error', code: 'NO_LOGIN_FORM', message: 'No user/password form found on portal page.' },
        trace: logTrace(state, 'generic_login', 'no form'),
      }
    }
    await userField.type(state.studentEmail, { delay: 40 })
    await pwField.type(state.password, { delay: 40 })
    await page.keyboard.press('Enter')
    await Promise.race([
      page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 15_000 }).catch(() => {}),
      new Promise(r => setTimeout(r, 5_000)),
    ])
    return {
      usernameTyped: true, passwordTyped: true,
      classifyAttempts: 0,
      trace: logTrace(state, 'generic_login'),
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: { kind: 'error', code: 'UNEXPECTED', message: `generic_login: ${msg}` },
      trace: logTrace(state, 'generic_login', `failed: ${msg}`),
    }
  }
}

// ─── 4.6 classify_mfa ──────────────────────────────────────────────────
export async function mfaClassify(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) return { outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'no page' } }
  try {
    const kind = await classifyMfa(page)
    console.log(`[login-graph] classify_mfa → ${kind}`)
    return {
      detectedMfaKind: kind,
      mfaStartedAt: state.mfaStartedAt ?? Date.now(),
      trace: logTrace({ ...state, detectedMfaKind: kind }, 'classify_mfa'),
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: { kind: 'error', code: 'BROWSER_CRASH', message: msg },
      trace: logTrace(state, 'classify_mfa', `crash: ${msg}`),
    }
  }
}

// ─── 4.7 push wait (duo_push, okta_push, authenticator_app) ────────────
export async function pushWait(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) return { outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'no page' } }

  const started = state.mfaStartedAt ?? Date.now()
  const elapsed = Date.now() - started
  const remainingBudget = BUDGETS.MFA_PUSH_WAIT_MS - elapsed
  if (remainingBudget <= 0) {
    // Out of in-graph budget — return mfa_pending so the caller can poll later.
    return {
      outcome: {
        kind: 'mfa_pending',
        mfaKind: state.detectedMfaKind ?? 'unknown',
        pollKey: state.sessionId,
        message: 'Approve the MFA push notification on your phone.',
      },
      trace: logTrace(state, 'push_wait', 'returned mfa_pending — budget exhausted'),
    }
  }

  const deadline = Date.now() + remainingBudget
  let pollCount = state.mfaPollCount ?? 0
  while (Date.now() < deadline) {
    await new Promise(r => setTimeout(r, BUDGETS.MFA_PUSH_POLL_INTERVAL_MS))
    pollCount++
    let cur
    try { cur = await classifyPageState(page) } catch { break }

    if (cur.pageState === 'portal_landed' ||
        (cur.pageState !== 'mfa_in_progress' && cur.pageState !== 'redirect_settle' && cur.pageState !== 'ms_kmsi' && cur.pageState !== 'unknown')) {
      // Advanced past MFA → snapshot the new state so we can correlate
      // what page caused the transition, then re-route via classify.
      try {
        const safeSession = state.sessionId.replace(/[^a-z0-9_-]/gi, '_')
        const shotPath = `/tmp/login-graph-${safeSession}-push-${pollCount}-${cur.pageState}.png` as `${string}.png`
        await page.screenshot({ path: shotPath, fullPage: true })
        console.log(`[login-graph] push_wait snapshot ${shotPath} (state=${cur.pageState})`)
      } catch (e) {
        console.warn(`[login-graph] push_wait snapshot failed: ${e instanceof Error ? e.message : e}`)
      }
      return {
        mfaPollCount: pollCount,
        currentPageState: cur.pageState,
        currentUrl: cur.url,
        classifyAttempts: 0,
        trace: logTrace({ ...state, currentPageState: cur.pageState, currentUrl: cur.url }, 'push_wait', `advanced to ${cur.pageState} after ${pollCount} polls`),
      }
    }
    if (cur.pageState === 'ms_kmsi') {
      // KMSI prompt = auth succeeded, MS just wants a click.
      return {
        mfaPollCount: pollCount,
        currentPageState: 'ms_kmsi',
        currentUrl: cur.url,
        classifyAttempts: 0,
        trace: logTrace({ ...state, currentPageState: 'ms_kmsi' }, 'push_wait', `kmsi after ${pollCount} polls`),
      }
    }
    // Note: login_error is handled centrally by classify(); MFA_DENIED-specific
    // body-text detection ("request denied", "we didn't recognise the device")
    // is a follow-up task — the centralized classifier currently routes denied
    // MFA back through classify_page_state, which surfaces as a generic error.
  }

  // Budget exhausted → return mfa_pending so caller can resume later
  return {
    mfaPollCount: pollCount,
    outcome: {
      kind: 'mfa_pending',
      mfaKind: state.detectedMfaKind ?? 'unknown',
      pollKey: state.sessionId,
      message: 'Approve the MFA push notification on your phone. We are still waiting.',
    },
    trace: logTrace(state, 'push_wait', `returned mfa_pending after ${pollCount} polls`),
  }
}


// ─── 4.8 duo_choose_factor — click the "Approve with MFA (Duo)" tile on
//         NYU's MS Entra MFA selector page. Without this the push never
//         fires and push_wait would poll until budget exhausted.
export async function duoChooseFactor(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) return { outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'no page' } }
  try {
    const clicked = await page.evaluate(() => {
      const candidates = Array.from(document.querySelectorAll<HTMLElement>(
        'a, button, [role="button"], div[tabindex]'
      ))
      for (const el of candidates) {
        const txt = (el.innerText || '').trim().toLowerCase()
        if (txt.includes('approve with mfa (duo)') ||
            (txt.includes('duo') && txt.includes('approve'))) {
          el.click()
          return true
        }
      }
      return false
    })
    if (!clicked) {
      return {
        outcome: {
          kind: 'error',
          code: 'UNEXPECTED',
          message: 'duo_selection_required detected but no "Approve with MFA (Duo)" element was clickable',
        },
        trace: logTrace(state, 'duo_choose_factor', 'no tile to click'),
      }
    }
    await waitForStateChange(page, 'duo_selection_required', 8_000)
    return {
      classifyAttempts: 0,
      mfaStartedAt: Date.now(),
      trace: logTrace(state, 'duo_choose_factor', 'clicked Duo tile'),
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: { kind: 'error', code: 'UNEXPECTED', message: `duo_choose_factor: ${msg}` },
      trace: logTrace(state, 'duo_choose_factor', `failed: ${msg}`),
    }
  }
}


// ─── 4.8b duo_send_passcode — click the "Send a passcode" button on Duo's
//          universal prompt page so the SMS is actually dispatched.
export async function duoSendPasscode(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) return { outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'no page' } }
  try {
    const clicked = await page.evaluate(() => {
      const candidates = Array.from(document.querySelectorAll<HTMLElement>(
        'button, a, [role="button"], input[type="submit"], input[type="button"]'
      ))
      for (const el of candidates) {
        const txt = ((el as HTMLInputElement).value || el.innerText || '').trim().toLowerCase()
        if (txt === 'send a passcode' ||
            txt === 'send a text passcode' ||
            txt === 'send me a passcode' ||
            txt.startsWith('send a passcode')) {
          el.click()
          return true
        }
      }
      return false
    })
    if (!clicked) {
      return {
        outcome: {
          kind: 'error',
          code: 'UNEXPECTED',
          message: 'duo_send_passcode_required detected but no "Send a passcode" button was clickable',
        },
        trace: logTrace(state, 'duo_send_passcode', 'no button to click'),
      }
    }
    await waitForStateChange(page, 'duo_send_passcode_required', 8_000)
    return {
      classifyAttempts: 0,
      mfaStartedAt: Date.now(),
      trace: logTrace(state, 'duo_send_passcode', 'clicked Send a passcode'),
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: { kind: 'error', code: 'UNEXPECTED', message: `duo_send_passcode: ${msg}` },
      trace: logTrace(state, 'duo_send_passcode', `failed: ${msg}`),
    }
  }
}

// ─── Terminal nodes: credential rejected ────────────────────────────────
// Reached when classify() detected that the page is still asking for a
// credential AFTER we already typed one — meaning the IdP rejected it.
export async function usernameRejected(state: LoginState): Promise<LoginStateUpdate> {
  return {
    outcome: {
      kind: 'error',
      code: 'INVALID_CREDENTIALS',
      message: "That account doesn't exist or the username is incorrect.",
    },
    trace: logTrace(state, 'username_rejected'),
  }
}
export async function passwordRejected(state: LoginState): Promise<LoginStateUpdate> {
  // Diagnostic dump — capture what Microsoft actually showed before the page
  // closes, so we can tell "wrong password" from "SPA-render didn't advance"
  // from "Microsoft showed an MFA factor selector we don't classify yet".
  const page = getPage(state.sessionId)
  let bodySnippet = ''
  let screenshotPath = ''
  if (page) {
    try {
      bodySnippet = (await page.evaluate(() =>
        (document.body?.innerText ?? '').replace(/\s+/g, ' ').slice(0, 800)
      )) || ''
    } catch { /* page may be in transition */ }
    try {
      screenshotPath = `/tmp/login-graph-${state.sessionId.replace(/[^a-z0-9]/gi, '_')}.png`
      await page.screenshot({ path: screenshotPath as `${string}.png`, fullPage: true })
    } catch { /* swallow */ }
  }
  console.warn(`[login-graph] password_rejected — body snippet: "${bodySnippet}"`)
  if (screenshotPath) console.warn(`[login-graph] password_rejected — screenshot: ${screenshotPath}`)

  return {
    outcome: {
      kind: 'error',
      code: 'INVALID_CREDENTIALS',
      message: 'The password is incorrect.',
    },
    trace: logTrace(state, 'password_rejected', bodySnippet.slice(0, 200)),
  }
}

// ─── 4.8 sms / totp / email capture — all return mfa_pending ───────────
export async function mfaCapturePending(state: LoginState): Promise<LoginStateUpdate> {
  // SMS / TOTP / email — these CANNOT auto-complete. Snapshot and return.
  // Infer kind from pageState if mfa_classify was skipped (direct route from
  // classify for duo_sms_code_entry, where the page is already on the SMS form).
  let kind = state.detectedMfaKind
  if (!kind && state.currentPageState === 'duo_sms_code_entry') {
    kind = 'duo_sms'
  }
  kind = kind ?? 'unknown'
  let message: string
  switch (kind) {
    case 'duo_sms':
    case 'okta_sms':  message = 'A code has been sent via SMS. Enter it to complete sign-in.'; break
    case 'duo_totp':
    case 'okta_totp': message = 'Enter the 6-digit code from your authenticator app.'; break
    case 'okta_email': message = 'A code has been sent to your email. Enter it to complete sign-in.'; break
    default: message = 'Enter the verification code to complete sign-in.'
  }
  return {
    outcome: { kind: 'mfa_pending', mfaKind: kind, pollKey: state.sessionId, message },
    trace: logTrace(state, 'mfa_capture_pending'),
  }
}

// ─── 4.9 harvest_session ──────────────────────────────────────────────
export async function harvestSession(state: LoginState): Promise<LoginStateUpdate> {
  const page = getPage(state.sessionId)
  if (!page) return { outcome: { kind: 'error', code: 'BROWSER_CRASH', message: 'no page' } }
  try {
    type PptrCookie = {
      name: string; value: string; domain: string; path: string
      expires?: number; httpOnly?: boolean; secure?: boolean; sameSite?: string
    }
    const cookies = (await page.cookies()) as unknown as PptrCookie[]
    const serialised = cookies.map((c: PptrCookie) => ({
      name: c.name, value: c.value, domain: c.domain, path: c.path,
      expires: c.expires, httpOnly: c.httpOnly, secure: c.secure, sameSite: c.sameSite,
    }))
    console.log(`[login-graph] harvest_session: ${serialised.length} cookies`)
    return {
      outcome: { kind: 'authenticated', cookies: serialised },
      trace: logTrace(state, 'harvest_session', `${serialised.length} cookies`),
    }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      outcome: { kind: 'error', code: 'BROWSER_CRASH', message: msg },
      trace: logTrace(state, 'harvest_session', `failed: ${msg}`),
    }
  }
}
