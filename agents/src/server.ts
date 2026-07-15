/**
 * Express routes for the agent service.
 * POST /invoke              — run agent with message
 * POST /session/login       — browser-based SSO login (Microsoft Entra ID, Shibboleth, generic)
 * POST /session/confirm     — post-MFA portal cookie capture
 * POST /session             — direct cookie capture (used by session_capture tool)
 * GET  /session             — check session status
 * GET  /history             — conversation history
 * GET  /health              — liveness check
 */

import { Router, type Request, type Response } from 'express'
import { type Page } from 'puppeteer-core'
import * as fs from 'node:fs/promises'
import * as path from 'node:path'
import { invoke } from './orchestrator.js'
import { getLoginBrowser } from './browser.js'
import { runCourseGraph } from './course-graph/graph.js'
import { getUniversityPortals, getStudentEmailDomain, type PortalDef } from './university-portals.js'
import { runLoginGraph } from './login-graph/graph.js'
import { adoptPage, getPage as getLoginGraphPage, closeSession as closeLoginGraphSession } from './login-graph/registry.js'
import {
  upsertStudentIdentity,
  upsertPortalSession,
  findPortalSession,
  markPortalSessionsExpired,
  appendUserMessage,
  appendAssistantMessage,
  listConversationHistory,
} from './student-persistence.js'

// Feature flag: route /session/login through the LoginGraph (Phase B).
// Default ON. Set USE_LOGIN_GRAPH=0 to fall back to the procedural code (Phase A).
const USE_LOGIN_GRAPH = process.env.USE_LOGIN_GRAPH !== '0'

const SKILLS_DIR = path.resolve(import.meta.dirname, '../skills')

/**
 * Pages waiting for the student to approve MFA.
 * Keyed by student_email — held open in the headless browser until /session/confirm is called.
 */
const mfaPendingPages = new Map<string, Page>()

export const router = Router()

// runNeo4j removed 2026-05-20: all callers migrated to student-persistence
// (Mongo for identity, per-student FalkorDB graph for PortalSession +
// ConversationMessage). See docs/engineering/login_graph_design.md and
// commit 674bc19 for the migration shape.

// ---------------------------------------------------------------------------
// Login helper types + functions
// ---------------------------------------------------------------------------

type LoginProvider = 'microsoft_entra' | 'shibboleth' | 'okta' | 'generic'

interface OktaSkill {
  domain: string
  skill_name: string
  version: string
  description?: string
  extends?: string
  selectors: Partial<{
    username_field: string
    username_submit: string
    password_field: string
    password_submit: string
    mfa_select_first: string
    remember_device_checkbox: string
    error_box: string
  }>
  timing: Partial<{
    username_field_timeout_ms: number
    after_username_wait_ms: number
    password_field_timeout_ms: number
    after_password_wait_ms: number
  }>
  mfa_signals: Partial<{
    url_contains: string[]
    body_contains: string[]
  }>
  success_count: number
  fail_count: number
  consecutive_failures: number
  last_success_at?: string
  last_failure_at?: string
  created_at: string
}

async function loadOktaSkill(host: string): Promise<OktaSkill> {
  const dir = path.join(SKILLS_DIR, 'okta')
  const defaultPath = path.join(dir, '_default_login.json')
  const fallback = JSON.parse(await fs.readFile(defaultPath, 'utf-8')) as OktaSkill

  const filename = `${host.replace(/[^a-zA-Z0-9.-]/g, '_')}_login.json`
  const overridePath = path.join(dir, filename)
  try {
    const override = JSON.parse(await fs.readFile(overridePath, 'utf-8')) as OktaSkill
    return {
      ...fallback,
      ...override,
      selectors: { ...fallback.selectors, ...(override.selectors ?? {}) },
      timing: { ...fallback.timing, ...(override.timing ?? {}) },
      mfa_signals: { ...fallback.mfa_signals, ...(override.mfa_signals ?? {}) },
    }
  } catch {
    return fallback
  }
}

async function recordOktaSkillOutcome(host: string, outcome: 'success' | 'failure'): Promise<void> {
  const dir = path.join(SKILLS_DIR, 'okta')
  const filename = `${host.replace(/[^a-zA-Z0-9.-]/g, '_')}_login.json`
  const filepath = path.join(dir, filename)
  try {
    const skill = JSON.parse(await fs.readFile(filepath, 'utf-8')) as OktaSkill
    if (outcome === 'success') {
      skill.success_count = (skill.success_count ?? 0) + 1
      skill.consecutive_failures = 0
      skill.last_success_at = new Date().toISOString()
    } else {
      skill.fail_count = (skill.fail_count ?? 0) + 1
      skill.consecutive_failures = (skill.consecutive_failures ?? 0) + 1
      skill.last_failure_at = new Date().toISOString()
    }
    await fs.writeFile(filepath, JSON.stringify(skill, null, 2))
  } catch (err) {
    console.warn(`[okta-skill] Could not record outcome for ${host}:`, err instanceof Error ? err.message : err)
  }
}

type PageState =
  | { type: 'mfa_duo';          url: string; message: string }
  | { type: 'mfa_authenticator'; url: string; message: string }
  | { type: 'kmsi';             url: string }
  | { type: 'login_error';      url: string; message: string }
  | { type: 'login_form';       url: string }
  | { type: 'authenticated';    url: string }

interface CookieData {
  name: string
  value: string
  domain: string
  path: string
  expires: string
  httpOnly: boolean
  secure: boolean
  sameSite?: string
}

function detectLoginProvider(url: string, title: string): LoginProvider {
  if (url.includes('login.microsoftonline.com') || url.includes('login.windows.net')) {
    return 'microsoft_entra'
  }
  // Okta: hostname ends with .okta.com (most common) or page is the Okta widget.
  // Also covers school-branded subdomains served from Okta (e.g. utampa.okta.com).
  if (
    /https?:\/\/[^/]+\.okta\.com(?::\d+)?\//.test(url) ||
    title.toLowerCase().includes('okta') ||
    url.includes('/oauth2/v1/authorize') && url.includes('.okta.com')
  ) {
    return 'okta'
  }
  if (url.includes('/idp/') || url.includes('shibboleth') || title.toLowerCase().includes('shibboleth')) {
    return 'shibboleth'
  }
  return 'generic'
}

async function getPageState(page: Page): Promise<PageState> {
  const url = page.url()
  const title = (await page.title()).toLowerCase()
  const bodyText = await page.evaluate(() =>
    (document.body?.textContent ?? '').toLowerCase().slice(0, 3000),
  )

  // Duo Security — old-style redirect or embedded frame detection
  if (url.includes('duosecurity.com') || url.includes('duofed') || title.includes('duo security')) {
    return { type: 'mfa_duo', url, message: 'Duo Security MFA required — approve the push notification in your Duo app.' }
  }

  // Still on Microsoft Entra ID
  if (url.includes('login.microsoftonline.com') || url.includes('login.windows.net')) {
    if (
      bodyText.includes('approve sign-in request') ||
      bodyText.includes('check your phone') ||
      bodyText.includes('approve a request') ||
      bodyText.includes('verify your identity') ||
      bodyText.includes('number matching') ||
      (title.includes('sign in') && bodyText.includes('authenticator'))
    ) {
      return { type: 'mfa_authenticator', url, message: 'Microsoft Authenticator MFA required — approve the sign-in request in your authenticator app.' }
    }
    if (bodyText.includes('stay signed in') || bodyText.includes("don't show this again")) {
      return { type: 'kmsi', url }
    }
    if (
      bodyText.includes('incorrect username or password') ||
      bodyText.includes("that microsoft account doesn't exist") ||
      bodyText.includes('your account or password is incorrect') ||
      bodyText.includes("we couldn't find an account")
    ) {
      return { type: 'login_error', url, message: 'Invalid credentials. Please check your username and password.' }
    }
    // We're still on a login form page
    return { type: 'login_form', url }
  }

  // Okta — still on the SSO widget (auth not yet complete).
  // Order matters: check explicit ERROR strings FIRST, since "verify with"
  // (greedy MFA matcher) would otherwise eat "Verify with your password"
  // which is just the password-step heading + an error.
  if (/https?:\/\/[^/]+\.okta\.com/.test(url)) {
    // Authenticated landing pages on Okta itself: the End-user Dashboard
    // (`/app/UserHome`, `/enduser/...`) and any URL carrying
    // `session_hint=AUTHENTICATED`.  These are *post-auth* targets and must
    // be classified as authenticated so captureAndPersistPortals doesn't
    // throw away a perfectly good Okta session.
    if (
      url.includes('/app/UserHome') ||
      url.includes('/enduser/') ||
      url.includes('session_hint=AUTHENTICATED') ||
      url.includes('/app/')
    ) {
      return { type: 'authenticated', url }
    }
    if (
      bodyText.includes('unable to sign in') ||
      bodyText.includes("we couldn't verify") ||
      bodyText.includes("we can't find") ||
      bodyText.includes('your account is locked') ||
      bodyText.includes('password is incorrect') ||
      bodyText.includes('username or password is incorrect') ||
      bodyText.includes('account does not exist') ||
      bodyText.includes('user does not exist')
    ) {
      return { type: 'login_error', url, message: 'Okta: unable to sign in — check the username/password (UT students use the spartans.ut.edu address).' }
    }
    // Real MFA signals — narrowed to factor-specific phrasing so we don't
    // false-positive on the password-step heading "Verify with your password".
    // SMS / phone factors are detected too, but flagged with a different message
    // because SMS cannot be completed headless without the student's input.
    if (
      bodyText.includes('verify with your phone') ||
      bodyText.includes('send a code via sms') ||
      bodyText.includes('receive a voice call')
    ) {
      return {
        type: 'mfa_authenticator',
        url,
        message: 'Okta SMS MFA required — Joel needs to enroll Okta Verify (push) for headless capture, or use the in-UI SMS-code flow.',
      }
    }
    if (
      bodyText.includes('open the okta verify app') ||
      bodyText.includes('push notification') ||
      bodyText.includes('approve sign-in') ||
      bodyText.includes('we sent a code') ||
      bodyText.includes('enter your code') ||
      bodyText.includes('get a push notification') ||
      bodyText.includes('verify with okta verify') ||
      bodyText.includes('verify with push') ||
      bodyText.includes('verify with security key') ||
      bodyText.includes('verify with email')
    ) {
      return { type: 'mfa_authenticator', url, message: 'Okta MFA required — approve the push notification or enter the verification code.' }
    }
    return { type: 'login_form', url }
  }

  // Shibboleth or other IdP error messages
  if (bodyText.includes('invalid credentials') || bodyText.includes('incorrect username or password') || bodyText.includes('login failed')) {
    return { type: 'login_error', url, message: 'Invalid credentials. Please check your username and password.' }
  }

  return { type: 'authenticated', url }
}

/**
 * Microsoft Entra ID (Azure AD) login flow.
 * Fills the email field, clicks Next, fills the password, clicks Sign In.
 * Leaves the page in whatever state results (MFA, KMSI, or authenticated).
 */
async function performMicrosoftLogin(page: Page, username: string, password: string): Promise<void> {
  // Entry-tolerance: if Microsoft remembered our session from a prior login
  // attempt (cookie still alive in this Chromium container), the page we land
  // on may NOT be the loginfmt username form — it could already be the MFA
  // prompt, the KMSI screen, or the password step. Inspect first and skip
  // the username step if the page isn't asking for a username. This is the
  // NYU + Duo Push fix: post-MFA pages don't have #i0116 and the old code
  // blindly waited for it and timed out.
  const earlyState = await getPageState(page)
  if (
    earlyState.type === 'mfa_authenticator' ||
    earlyState.type === 'mfa_duo' ||
    earlyState.type === 'kmsi' ||
    earlyState.type === 'authenticated'
  ) {
    console.log(`[ms-login] entered at ${earlyState.type} (${page.url()}) — skipping username step`)
    return
  }

  // If we're on the password step (mid-flow re-entry), skip straight to typing password.
  const passwordFieldEarly = await page.$('input[name="passwd"], #i0118').catch(() => null)
  if (passwordFieldEarly) {
    console.log(`[ms-login] entered at password step (${page.url()}) — skipping username step`)
    await page.evaluate(() => {
      const el = document.querySelector<HTMLInputElement>('input[name="passwd"], #i0118')
      if (el) el.value = ''
    })
    await page.focus('input[name="passwd"], #i0118')
    await page.type('input[name="passwd"], #i0118', password, { delay: 40 })
    await page.click('#idSIButton9').catch(() => {})
    await new Promise(r => setTimeout(r, 2000))
    return
  }

  // Wait for the email/username field
  await page.waitForSelector('input[name="loginfmt"], #i0116', { timeout: 12000 })

  // Clear any pre-filled value and type the username
  await page.evaluate(() => {
    const el = document.querySelector<HTMLInputElement>('input[name="loginfmt"], #i0116')
    if (el) el.value = ''
  })
  await page.focus('input[name="loginfmt"], #i0116')
  await page.type('input[name="loginfmt"], #i0116', username, { delay: 40 })

  // Click Next
  await page.click('#idSIButton9')
  await new Promise(r => setTimeout(r, 2000))

  // Wait for either a password field or a username error
  await Promise.race([
    page.waitForSelector('input[name="passwd"], #i0118', { timeout: 8000 }).catch(() => null),
    page.waitForSelector('#usernameError, .alert-error', { timeout: 8000 }).catch(() => null),
    new Promise(r => setTimeout(r, 5000)),
  ])

  // Surface username errors immediately
  const usernameError = await page.$('#usernameError, .alert-error')
  if (usernameError) {
    const msg = await page.evaluate(el => (el as HTMLElement)?.innerText?.trim() ?? '', usernameError)
    throw new Error(msg || "That account doesn't exist or the username is incorrect.")
  }

  const passwordField = await page.$('input[name="passwd"], #i0118')
  if (!passwordField) {
    throw new Error('Password field did not appear after username entry — the login page may have changed.')
  }

  await passwordField.type(password, { delay: 40 })

  // Click Sign In
  await page.click('#idSIButton9')

  // Wait for navigation away from the password page
  await Promise.race([
    page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 15000 }).catch(() => {}),
    new Promise(r => setTimeout(r, 5000)),
  ])
  // Extra settle time — Duo or MS Authenticator prompts render after a short delay
  await new Promise(r => setTimeout(r, 3000))
}

/**
 * Shibboleth IdP login flow.
 */
async function performShibbolethLogin(page: Page, username: string, password: string): Promise<void> {
  await page.waitForSelector('input[name="j_username"], #username, input[type="text"]', { timeout: 10000 })

  const usernameField = await page.$('input[name="j_username"], #username')
  const passwordField = await page.$('input[name="j_password"], #password, input[type="password"]')
  if (!usernameField || !passwordField) {
    throw new Error('Shibboleth login fields not found on the page.')
  }

  await usernameField.type(username, { delay: 40 })
  await passwordField.type(password, { delay: 40 })
  await page.keyboard.press('Enter')

  await Promise.race([
    page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 15000 }).catch(() => {}),
    new Promise(r => setTimeout(r, 5000)),
  ])
  await new Promise(r => setTimeout(r, 2000))
}

/**
 * Okta Identity Engine SSO login flow.
 * Selectors and timings come from a per-domain skill JSON (agents/skills/okta/<host>_login.json),
 * with fallback to _default_login.json. Records success/failure outcomes back to the skill file
 * so future runs can self-tune (skill_save semantics, but for login flows).
 *
 * Two-page flow: username → Next → password → Verify. Then either lands on the next portal,
 * or shows an MFA prompt (Okta Verify push, code input). MFA detection is delegated to
 * getPageState() afterwards.
 */
async function performOktaLogin(page: Page, username: string, password: string): Promise<void> {
  const host = new URL(page.url()).host
  const skill = await loadOktaSkill(host)
  const sel = skill.selectors
  const timing = skill.timing

  if (!sel.username_field || !sel.password_field) {
    await recordOktaSkillOutcome(host, 'failure')
    throw new Error('Okta skill is missing required selectors (username_field / password_field).')
  }

  // Step 1 — username
  try {
    await page.waitForSelector(sel.username_field, { timeout: timing.username_field_timeout_ms ?? 12000 })
  } catch {
    await recordOktaSkillOutcome(host, 'failure')
    throw new Error(`Okta username field not visible (selector: ${sel.username_field}).`)
  }

  // Clear any prefill, then type. evaluate() lets us bypass any persisted browser autofill.
  await page.evaluate((s: string) => {
    const el = document.querySelector<HTMLInputElement>(s)
    if (el) el.value = ''
  }, sel.username_field)
  await page.focus(sel.username_field)
  await page.type(sel.username_field, username, { delay: 40 })

  if (sel.username_submit) {
    const submitted = await page.$(sel.username_submit)
    if (submitted) {
      await submitted.click()
    } else {
      await page.keyboard.press('Enter')
    }
  } else {
    await page.keyboard.press('Enter')
  }
  await new Promise(r => setTimeout(r, timing.after_username_wait_ms ?? 1500))

  // Surface immediate username errors (Okta renders them inline without navigating).
  if (sel.error_box) {
    const errorEl = await page.$(sel.error_box)
    if (errorEl) {
      const text = (await page.evaluate(el => (el as HTMLElement).innerText.trim(), errorEl)) || ''
      if (text) {
        await recordOktaSkillOutcome(host, 'failure')
        throw new Error(`Okta: ${text}`)
      }
    }
  }

  // Step 2 — password
  try {
    await page.waitForSelector(sel.password_field, { timeout: timing.password_field_timeout_ms ?? 8000 })
  } catch {
    await recordOktaSkillOutcome(host, 'failure')
    throw new Error(`Okta password field did not appear after username submit (selector: ${sel.password_field}).`)
  }

  await page.focus(sel.password_field)
  await page.type(sel.password_field, password, { delay: 40 })

  if (sel.password_submit) {
    const submitted = await page.$(sel.password_submit)
    if (submitted) {
      await submitted.click()
    } else {
      await page.keyboard.press('Enter')
    }
  } else {
    await page.keyboard.press('Enter')
  }

  await Promise.race([
    page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 15000 }).catch(() => {}),
    new Promise(r => setTimeout(r, timing.after_password_wait_ms ?? 3000)),
  ])
  await new Promise(r => setTimeout(r, 1500))

  // Final post-submit error check (e.g. wrong password). MFA detection happens in getPageState.
  if (sel.error_box) {
    const errorEl = await page.$(sel.error_box)
    if (errorEl) {
      const text = (await page.evaluate(el => (el as HTMLElement).innerText.trim(), errorEl)) || ''
      if (text && /password|incorrect|invalid|locked|denied|unable|locked|reset/i.test(text)) {
        await recordOktaSkillOutcome(host, 'failure')
        throw new Error(`Okta: ${text}`)
      }
    }
  }

  // Diagnostic dump: after the password step, if we're STILL on the Okta widget and
  // not at a recognised post-auth state, capture the page so we can see why.
  // ("0 portals captured" with no MFA/no error means we missed something on the page.)
  const finalUrl = page.url()
  if (/https?:\/\/[^/]+\.okta\.com/.test(finalUrl)) {
    try {
      const dumpPath = `/tmp/okta-poststep-${host.replace(/[^a-z0-9]/gi, '_')}-${Date.now()}.png`
      await page.screenshot({ path: dumpPath as `${string}.png`, fullPage: true })
      const bodySnippet = await page.evaluate(() =>
        (document.body?.innerText ?? '').replace(/\s+/g, ' ').slice(0, 600)
      )
      const titleNow = await page.title()
      console.log(`[okta] post-submit still on Okta — url=${finalUrl}`)
      console.log(`[okta] post-submit title="${titleNow}"`)
      console.log(`[okta] post-submit body="${bodySnippet}"`)
      console.log(`[okta] post-submit screenshot saved to ${dumpPath}`)
    } catch (e) {
      console.warn('[okta] post-submit dump failed:', e instanceof Error ? e.message : e)
    }
  }

  // Don't record success here — caller should record after the FULL flow (incl. MFA + portals captured).
}

/**
 * Detect the kind of Okta MFA we're sitting on.
 *  - 'sms_factor_select' : Okta is showing the SMS-factor screen with a "Send a code via SMS"
 *                          button.  We need to click it before a code input appears.
 *  - 'sms_code_entry'    : SMS already sent; Okta is waiting for the 6-digit code.
 *  - 'push'              : Okta Verify push (or other auto-completing factor) — keep polling.
 *  - 'unknown'           : Some MFA-ish state we can't categorise.
 */
// Renamed from OktaMfaKind / classifyOktaMfa — now covers Microsoft Entra +
// Duo Push as well (NYU). The Okta-only legacy names are kept as aliases so
// downstream call sites don't break during Phase A; Phase B (LangGraph) will
// migrate them to LoginGraph state.
type MfaKind = 'sms_factor_select' | 'sms_code_entry' | 'push' | 'unknown'
type OktaMfaKind = MfaKind  // legacy alias

async function classifyMfa(page: Page): Promise<MfaKind> {
  const url = page.url().toLowerCase()
  const body = (await page.evaluate(() =>
    (document.body?.innerText ?? '').toLowerCase()
  )).slice(0, 3000)

  // ── Microsoft Entra + Duo Push ─────────────────────────────────────────
  // NYU (and many universities federating to Microsoft) chain Entra → Duo.
  // The page stays on login.microsoftonline.com but the body talks about
  // Duo. There is no SMS variant in this UI — Duo Push only.
  if (
    url.includes('login.microsoftonline.com') ||
    url.includes('login.windows.net') ||
    url.includes('duosecurity.com') ||
    url.includes('duofed')
  ) {
    if (
      body.includes('approve with mfa (duo)') ||
      body.includes('duo push') ||
      body.includes('approve sign-in request') ||
      body.includes('check your phone') ||
      body.includes('verify your identity') ||
      body.includes('approve a request') ||
      body.includes('number matching')
    ) {
      return 'push'
    }
  }

  // ── Okta MFA detection (legacy, unchanged behaviour) ───────────────────

  // Has a numeric/text code input AND a verify button → already at the code-entry step.
  const hasCodeInput = await page.evaluate(() => {
    const inputs = Array.from(document.querySelectorAll<HTMLInputElement>('input'))
    return inputs.some(i =>
      (i.name?.includes('passCode') || i.name?.includes('code') || i.autocomplete === 'one-time-code') &&
      i.type !== 'hidden'
    )
  })
  if (hasCodeInput && (body.includes('enter the code') || body.includes('enter your code') || body.includes('we sent a code') || body.includes('check your text messages'))) {
    return 'sms_code_entry'
  }

  if (body.includes('send a code via sms') || body.includes('verify with your phone') || body.includes('receive a voice call')) {
    return 'sms_factor_select'
  }

  if (
    body.includes('open the okta verify app') ||
    body.includes('push notification') ||
    body.includes('approve sign-in') ||
    body.includes('get a push notification')
  ) {
    return 'push'
  }

  return 'unknown'
}

// Legacy alias — kept so existing call sites compile during Phase A. Phase B
// removes these along with the procedural code.
const classifyOktaMfa = classifyMfa

/**
 * If Okta is showing the SMS factor screen, click the "Send a code via SMS" button
 * so the SMS is dispatched and Okta advances to the code-entry input.
 * Returns true if we successfully advanced to the code-entry step.
 *
 * Okta's widget renders the SMS action variously across versions:
 *   - <a class="button button-primary">Send a code via SMS</a>
 *   - <input type="submit" value="Send code via SMS">
 *   - <div data-se="sms_send_code" role="button">Send a code via SMS</div>
 *   - <a data-se="phone_number_send_code">Receive a code via SMS</a>
 *   - On some tenants the factor must first be picked: <div class="authenticator-button" data-se="phone_number">…
 * So we walk every plausible clickable, match on visible text, and dump what we
 * saw if nothing matched — that telemetry feeds future selector tweaks.
 */
async function armOktaSmsFactor(page: Page): Promise<boolean> {
  const clickResult = await page.evaluate(() => {
    const seen: { tag: string; text: string; dataSe?: string; cls?: string }[] = []

    const isVisible = (el: HTMLElement): boolean => {
      const r = el.getBoundingClientRect()
      if (r.width < 4 || r.height < 4) return false
      const cs = window.getComputedStyle(el)
      return cs.display !== 'none' && cs.visibility !== 'hidden' && cs.pointerEvents !== 'none'
    }

    const candidates = Array.from(document.querySelectorAll<HTMLElement>(
      'button, input[type="submit"], input[type="button"], a, [role="button"], .authenticator-button, [data-se]'
    ))

    let matched: HTMLElement | null = null
    for (const el of candidates) {
      if (!isVisible(el)) continue
      const valAttr = (el as HTMLInputElement).value || ''
      const txt = (valAttr || el.innerText || el.getAttribute('aria-label') || '').trim()
      const txtLow = txt.toLowerCase()
      if (!txtLow) continue
      seen.push({
        tag: el.tagName.toLowerCase() + (el.getAttribute('type') ? `[${el.getAttribute('type')}]` : ''),
        text: txt.slice(0, 80),
        dataSe: el.getAttribute('data-se') || undefined,
        cls: (el.className || '').slice(0, 60) || undefined,
      })

      // Prefer "send/receive a code via SMS" — that's the action button.
      if (
        (txtLow.includes('send') || txtLow.includes('receive')) &&
        txtLow.includes('code') &&
        (txtLow.includes('sms') || txtLow.includes('text'))
      ) {
        matched = el
        break
      }
      // Plain "Send code" / "Send SMS"
      if (txtLow === 'send sms' || txtLow === 'send code' || txtLow === 'send a code') {
        matched = el
        break
      }
      // Authenticator-list: pick the SMS / Phone authenticator card before action button.
      const dataSe = (el.getAttribute('data-se') || '').toLowerCase()
      if (dataSe.includes('phone') || dataSe.includes('sms')) {
        // Don't break — keep scanning in case there's an actual action button.
        if (!matched) matched = el
      }
    }

    if (!matched) return { clicked: false, seen }
    matched.click()
    return {
      clicked: true,
      seen,
      pickedText: (matched.innerText || (matched as HTMLInputElement).value || '').trim().slice(0, 80),
      pickedTag: matched.tagName.toLowerCase(),
    }
  })

  if (!clickResult.clicked) {
    console.warn('[okta-sms] no matching factor/action element found. Visible candidates:')
    for (const s of clickResult.seen.slice(0, 30)) {
      console.warn(`  - <${s.tag}${s.dataSe ? ` data-se="${s.dataSe}"` : ''}${s.cls ? ` class="${s.cls}"` : ''}> "${s.text}"`)
    }
    return false
  }

  console.log(`[okta-sms] clicked <${clickResult.pickedTag}> "${clickResult.pickedText}"`)

  // After clicking, Okta may need a moment to either navigate or re-render.
  // Wait up to ~12s for either the code-entry input OR a different SMS button.
  const deadline = Date.now() + 12_000
  while (Date.now() < deadline) {
    await new Promise(r => setTimeout(r, 700))
    const kind = await classifyOktaMfa(page)
    if (kind === 'sms_code_entry') return true
    // If we're still on factor-select, one click may have only picked the factor
    // and we now need to click "Send code" — recurse once.
    if (kind === 'sms_factor_select') {
      const second = await page.evaluate(() => {
        const buttons = Array.from(document.querySelectorAll<HTMLElement>('button, input[type="submit"], a, [role="button"]'))
        for (const el of buttons) {
          const txt = ((el as HTMLInputElement).value || el.innerText || '').trim().toLowerCase()
          if (
            (txt.includes('send') || txt.includes('receive')) &&
            txt.includes('code') &&
            (txt.includes('sms') || txt.includes('text'))
          ) {
            el.click()
            return true
          }
        }
        return false
      })
      if (second) console.log('[okta-sms] secondary "Send code" click fired')
    }
  }
  console.warn('[okta-sms] clicked but code-entry input never appeared within 12s')
  return false
}

/**
 * Fill the SMS code into the Okta widget and click Verify.
 * Used by POST /session/sms-code once the student types the code from their phone.
 * Throws on selector or submission failure; the caller turns those into a 4xx.
 */
async function submitOktaSmsCode(page: Page, code: string): Promise<void> {
  const cleanCode = code.replace(/\s+/g, '')
  if (!/^\d{4,10}$/.test(cleanCode)) {
    throw new Error('SMS code must be 4–10 digits.')
  }

  // Find the code input (one-time-code autocomplete is the modern signal)
  const inputSelector = await page.evaluate(() => {
    const inputs = Array.from(document.querySelectorAll<HTMLInputElement>('input'))
    for (const i of inputs) {
      if (i.type === 'hidden' || i.disabled) continue
      if (i.autocomplete === 'one-time-code') return i.name ? `input[name="${i.name}"]` : null
      if (i.name?.includes('passCode') || i.name?.includes('code')) return `input[name="${i.name}"]`
    }
    return null
  })
  if (!inputSelector) throw new Error('SMS code input not found on the page.')

  await page.focus(inputSelector)
  await page.evaluate((s: string) => {
    const el = document.querySelector<HTMLInputElement>(s)
    if (el) el.value = ''
  }, inputSelector)
  await page.type(inputSelector, cleanCode, { delay: 60 })

  // Click Verify (or submit). Match by visible label rather than a brittle id.
  const submitted = await page.evaluate(() => {
    const buttons = Array.from(document.querySelectorAll<HTMLElement>('button, input[type="submit"]'))
    for (const b of buttons) {
      const txt = ((b as HTMLInputElement).value || b.innerText || '').trim().toLowerCase()
      if (txt === 'verify' || txt === 'sign in' || txt === 'continue' || txt === 'next') {
        b.click()
        return true
      }
    }
    return false
  })
  if (!submitted) await page.keyboard.press('Enter')

  await Promise.race([
    page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 15000 }).catch(() => {}),
    new Promise(r => setTimeout(r, 4000)),
  ])
  await new Promise(r => setTimeout(r, 1500))
}

function formatCookies(cookies: Array<{
  name: string; value: string; domain: string; path: string
  expires: number; httpOnly: boolean; secure: boolean; sameSite?: string
}>): CookieData[] {
  return cookies.map(c => ({
    name: c.name,
    value: c.value,
    domain: c.domain,
    path: c.path,
    expires: c.expires !== -1 ? new Date(c.expires * 1000).toISOString() : 'session',
    httpOnly: c.httpOnly,
    secure: c.secure,
    sameSite: c.sameSite,
  }))
}

/**
 * When a portal redirects to Microsoft and we land on the email-entry form
 * (login.microsoftonline.com asking "Sign in" with no account picker),
 * fill in the student's email and click Next so Microsoft can detect the
 * federated tenant and bounce the browser to UT's Okta IdP.  Because the
 * Okta session cookie is already alive in this browser, that handshake
 * completes silently and Microsoft drops the portal cookies we want.
 *
 * Returns true if the page navigated AWAY from login.microsoftonline.com
 * (which means the federated handshake at least started).  Caller should
 * still call getPageState afterwards to confirm we're authenticated.
 */
async function tryMicrosoftFederatedHandshake(page: Page, studentEmail: string): Promise<boolean> {
  const startUrl = page.url()
  if (!startUrl.includes('login.microsoftonline.com') && !startUrl.includes('login.windows.net')) {
    return false
  }

  // If we're at the "Pick an account" page, click "Use another account" first.
  await page.evaluate(() => {
    const tiles = Array.from(document.querySelectorAll<HTMLElement>('div[role="button"], a, button'))
    for (const t of tiles) {
      const txt = (t.innerText || '').trim().toLowerCase()
      if (txt.includes('use another account') || txt.includes('sign in with a different account')) {
        t.click()
        return
      }
    }
  })
  await new Promise(r => setTimeout(r, 1000))

  // The email-entry form: input[name="loginfmt"] is Microsoft's stable selector
  // across both modern (azureactivedirectory) and classic Live ID flows.
  const emailField = await page.$('input[name="loginfmt"], #i0116').catch(() => null)
  if (!emailField) {
    console.warn(`[ms-fed] no email field on ${page.url()} — cannot drive federated handshake`)
    return false
  }

  await page.evaluate(() => {
    const el = document.querySelector<HTMLInputElement>('input[name="loginfmt"], #i0116')
    if (el) el.value = ''
  })
  await page.focus('input[name="loginfmt"], #i0116')
  await page.type('input[name="loginfmt"], #i0116', studentEmail, { delay: 35 })

  // Click Next.  Microsoft uses #idSIButton9 across the email + password steps;
  // if it's not there, fall back to Enter.
  const nextBtn = await page.$('#idSIButton9, input[type="submit"][value="Next" i]')
  if (nextBtn) await nextBtn.click()
  else await page.keyboard.press('Enter')

  // Microsoft will now either:
  //  (a) Detect the federated tenant and 302 to utampa.okta.com → silent SSO → back to MS → land on Outlook
  //  (b) Show the KMSI ("Stay signed in?") prompt at login.microsoftonline.com/login.srf
  //      — handshake actually succeeded; MS just wants a click before redirecting to the portal
  //  (c) Show a password field (if we somehow have a non-federated account)
  // Wait up to 20s for a navigation off MS, OR for the KMSI prompt to appear so we can click through it.
  const deadline = Date.now() + 20_000
  while (Date.now() < deadline) {
    await new Promise(r => setTimeout(r, 700))
    const url = page.url()
    if (!url.includes('login.microsoftonline.com') && !url.includes('login.windows.net')) {
      console.log(`[ms-fed] handshake advanced from MS to ${url}`)
      // Settle: Okta SAML round-trip + redirect to portal
      await new Promise(r => setTimeout(r, 2500))
      return true
    }
    // Detect KMSI body — MS auth ALREADY completed, just need to click through.
    const isKmsi = await page.evaluate(() => {
      const t = (document.body?.innerText ?? '').toLowerCase()
      return t.includes('stay signed in') || t.includes("don't show this again")
    }).catch(() => false)
    if (isKmsi) {
      console.log('[ms-fed] KMSI prompt detected — clicking through')
      // Prefer "Yes" so cookies are persistent. Microsoft labels it as #idSIButton9
      // ("Yes" / "Sign in" submit) on the KMSI page; fall back to any submit-like element.
      const clicked = await page.evaluate(() => {
        const yesBtn = document.querySelector<HTMLElement>('#idSIButton9')
        if (yesBtn) { yesBtn.click(); return true }
        const submits = Array.from(document.querySelectorAll<HTMLElement>('input[type="submit"], button'))
        for (const b of submits) {
          const txt = ((b as HTMLInputElement).value || b.innerText || '').trim().toLowerCase()
          if (txt === 'yes' || txt === 'sign in' || txt === 'continue' || txt === 'ok') {
            b.click()
            return true
          }
        }
        return false
      }).catch(() => false)
      if (!clicked) await page.keyboard.press('Enter').catch(() => {})
      // Wait for the post-KMSI redirect to actually leave login.microsoftonline.com
      const kmsiDeadline = Date.now() + 10_000
      while (Date.now() < kmsiDeadline) {
        await new Promise(r => setTimeout(r, 500))
        if (!page.url().includes('login.microsoftonline.com') && !page.url().includes('login.windows.net')) {
          console.log(`[ms-fed] KMSI accepted, advanced to ${page.url()}`)
          await new Promise(r => setTimeout(r, 2000))
          return true
        }
      }
      console.warn('[ms-fed] KMSI clicked but redirect off MS did not happen within 10s')
      // Even if URL didn't change, MS dropped cookies — let caller decide. Return true so
      // captureAndPersistPortals at least re-checks state instead of skipping.
      return true
    }
  }
  console.warn(`[ms-fed] still on Microsoft after 15s — federated bounce did not occur (${page.url()})`)
  // Dump what MS is actually showing so we can adjust selectors / strategy.
  try {
    const dumpPath = `/tmp/ms-fed-stuck-${studentEmail.replace(/[^a-z0-9]/gi, '_')}-${Date.now()}.png`
    await page.screenshot({ path: dumpPath as `${string}.png`, fullPage: true })
    const bodySnippet = await page.evaluate(() =>
      (document.body?.innerText ?? '').replace(/\s+/g, ' ').slice(0, 600)
    )
    const titleNow = await page.title()
    console.warn(`[ms-fed] stuck title="${titleNow}"`)
    console.warn(`[ms-fed] stuck body="${bodySnippet}"`)
    console.warn(`[ms-fed] stuck screenshot saved to ${dumpPath}`)
  } catch (e) {
    console.warn('[ms-fed] stuck dump failed:', e instanceof Error ? e.message : e)
  }
  return false
}

/**
 * Navigate to each portal on the given page and persist cookies to Neo4j.
 * Relies on an established SSO session (Microsoft Entra ID or Shibboleth) in the browser.
 * Returns the number of portals successfully captured.
 */
async function captureAndPersistPortals(
  page: Page,
  portals: PortalDef[],
  studentEmail: string,
): Promise<number> {
  const now = new Date()
  const defaultExpiry = new Date(now.getTime() + 8 * 60 * 60 * 1000)
  let captured = 0

  for (const portal of portals) {
    try {
      await page.goto(portal.url, { waitUntil: 'domcontentloaded', timeout: 30000 })
      await new Promise(r => setTimeout(r, 3000))

      // Handle KMSI (Stay signed in?) if it appears after SSO
      const state = await getPageState(page)
      if (state.type === 'kmsi') {
        await page.click('#idSIButton9').catch(() => {})
        await Promise.race([
          page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 10000 }).catch(() => {}),
          new Promise(r => setTimeout(r, 3000)),
        ])
      }

      let finalState = await getPageState(page)

      // If we're stuck on a Microsoft email/password form, the redirect from
      // the portal (e.g. Outlook) hit MS without a tenant cookie.  Drive the
      // federated handshake — fill the email, let MS bounce to UT's Okta IdP,
      // ride the existing Okta session cookie, and come back authenticated.
      if (
        finalState.type === 'login_form' &&
        (page.url().includes('login.microsoftonline.com') || page.url().includes('login.windows.net'))
      ) {
        const advanced = await tryMicrosoftFederatedHandshake(page, studentEmail)
        if (advanced) {
          finalState = await getPageState(page)
        }
      }

      // If we're still on an auth/login page, SSO didn't take — skip this portal
      if (
        finalState.type === 'login_form' ||
        finalState.type === 'mfa_duo' ||
        finalState.type === 'mfa_authenticator'
      ) {
        console.warn(`[session] SSO not yet established for ${portal.name} (${page.url()}) — skipping`)
        continue
      }

      const rawCookies = await page.cookies() as Array<{
        name: string; value: string; domain: string; path: string
        expires: number; httpOnly: boolean; secure: boolean; sameSite?: string
      }>
      if (!rawCookies.length) continue

      const cookies = formatCookies(rawCookies)

      // Determine earliest real expiry
      let earliest = defaultExpiry
      for (const c of cookies) {
        if (c.expires && c.expires !== 'session') {
          const exp = new Date(c.expires)
          if (exp > now && exp < earliest) earliest = exp
        }
      }

      await upsertPortalSession({
        student_email: studentEmail,
        university_domain: portal.domain,
        portal_url: page.url(),
        portal_name: portal.name,
        cookies_json: JSON.stringify(cookies),
        captured_at: now.toISOString(),
        expires_at: earliest.toISOString(),
      })

      captured++
      console.log(`[session] captured ${portal.name} for ${studentEmail} (${cookies.length} cookies, expires ${earliest.toISOString()})`)
    } catch (err) {
      console.warn(`[session] failed to capture ${portal.name}:`, err instanceof Error ? err.message : err)
    }
  }

  return captured
}

// ---------------------------------------------------------------------------
// Routes
// ---------------------------------------------------------------------------

router.get('/health', (_req: Request, res: Response) => {
  res.json({ status: 'ok', service: 'dio-agents', phase: 1 })
})

/**
 * GET /session/debug?student_email=...
 *
 * Introspects the page currently parked in mfaPendingPages for this student.
 * Returns its URL, title, a body-text snippet, and saves a fullPage PNG so
 * we can see exactly what NYU's portal (or any other IdP) is presenting at
 * the point the LoginGraph paused. The screenshot path is returned in the
 * response and also logged to stdout.
 *
 * Not part of the LangGraph — this is a read-side window into graph state.
 * The behavioural fix (handling whatever page we discover) lands as a real
 * node in the LangGraph, not here.
 */
router.get('/session/debug', async (req: Request, res: Response) => {
  const studentEmail = String(req.query.student_email ?? '')
  if (!studentEmail) {
    res.status(400).json({ error: 'student_email query param is required' })
    return
  }
  const page = mfaPendingPages.get(studentEmail)
  if (!page) {
    res.status(404).json({ error: `no parked page for ${studentEmail}`, known_emails: Array.from(mfaPendingPages.keys()) })
    return
  }
  if (page.isClosed()) {
    res.status(410).json({ error: `parked page for ${studentEmail} is closed` })
    return
  }
  try {
    const url = page.url()
    const title = await page.title().catch(() => '')
    const bodyText = await page.evaluate(() =>
      (document.body?.innerText ?? '').replace(/\s+/g, ' ').slice(0, 4000)
    ).catch(() => '')
    const sanitized = studentEmail.replace(/[^a-z0-9]/gi, '_')
    const shotPath = `/tmp/debug-${sanitized}-${Date.now()}.png` as `${string}.png`
    try {
      await page.screenshot({ path: shotPath, fullPage: true })
    } catch (e) {
      console.warn('[session/debug] screenshot failed:', e instanceof Error ? e.message : e)
    }
    console.log(`[session/debug] ${studentEmail} url=${url} screenshot=${shotPath}`)
    res.json({
      student_email: studentEmail,
      url,
      title,
      body_snippet: bodyText,
      screenshot_path: shotPath,
    })
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    res.status(500).json({ error: msg })
  }
})

/**
 * POST /session/login
 *
 * Drives a headless Chromium browser through the university portal's SSO login.
 * Supports: Microsoft Entra ID (NYU Brightspace + Albert), Shibboleth, and generic forms.
 *
 * Body fields:
 *   university_domain, portal_url, username, password  — required
 *   wait_for_mfa: true  — optional; if set, blocks (up to 3 min) waiting for MFA approval
 *                         instead of returning mfa_pending immediately.  Use this for
 *                         background login flows where no interactive UI is available.
 *
 * Possible responses:
 *   { success: true, portals_captured: N }              — logged in, cookies stored
 *   { success: false, mfa_pending: true, status: 'mfa_pending' } — awaiting MFA (interactive)
 *   { success: false, mfa_timeout: true }               — MFA not approved within timeout
 *   { success: false, error: '...' }                    — bad credentials or form not found
 */
router.post('/session/login', async (req: Request, res: Response) => {
  const { university_domain, portal_url, username, password, wait_for_mfa } = req.body
  if (!university_domain || !portal_url || !username || !password) {
    res.status(400).json({ error: 'university_domain, portal_url, username, and password are required' })
    return
  }

  // Build the full SSO username. Some schools have a student-email subdomain
  // distinct from the OAuth/marketing domain — UT students MUST sign in as
  // `<user>@spartans.ut.edu`, never `<user>@ut.edu` (that's faculty/staff).
  // We strip whatever domain the user typed and re-append the canonical one,
  // because typing `joel.bertram@ut.edu` is a common mistake that Okta rejects.
  const localPart = username.split('@')[0]
  const fullUsername = `${localPart}@${getStudentEmailDomain(university_domain)}`
  const studentEmail = fullUsername

  // Dedup: if we already have a live MFA-pending page for this user, return
  // its mfa_pending state instead of starting a new login. The bug this kills
  // is: UI returns mfa_pending → user (or polling JS) re-POSTs /session/login
  // → second attempt navigates to the portal again with Microsoft's session
  // cookie alive → Microsoft skips the loginfmt step → performMicrosoftLogin
  // times out waiting for loginfmt. Returning the cached pending state is
  // both correct AND avoids the duplicate browser session.
  const existingPending = mfaPendingPages.get(studentEmail)
  if (existingPending && !existingPending.isClosed()) {
    console.log(`[session/login] dedup: ${studentEmail} already has an mfa_pending page at ${existingPending.url()}`)
    try {
      const cachedKind = await classifyMfa(existingPending)
      const isSms = cachedKind === 'sms_factor_select' || cachedKind === 'sms_code_entry'
      res.json({
        success: false,
        mfa_pending: true,
        status: 'mfa_pending',
        mfa_type: isSms ? 'sms_code' : 'push',
        university_domain,
        student_email: studentEmail,
        message: isSms
          ? 'A code has already been sent via SMS. Enter it to complete sign-in.'
          : 'Approve the MFA push notification on your phone — we are still waiting for confirmation.',
        deduped: true,
      })
      return
    } catch (e) {
      // The cached page died between checks — fall through to a fresh login.
      console.warn(`[session/login] dedup probe failed, starting fresh: ${e instanceof Error ? e.message : e}`)
      mfaPendingPages.delete(studentEmail)
    }
  }

  // ─── Phase B: route through the LoginGraph ─────────────────────────────
  // When USE_LOGIN_GRAPH is on (default), the entire login state machine
  // runs as a LangGraph-JS graph (agents/src/login-graph/). Page handles
  // live in the graph's registry, keyed by sessionId.
  if (USE_LOGIN_GRAPH) {
    let browser
    let graphPage: Page
    try {
      browser = await getLoginBrowser()
      graphPage = await browser.newPage()
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      console.error('[session/login] browser launch failed:', msg)
      res.status(503).json({ success: false, error: 'Headless browser unavailable — check container setup.' })
      return
    }
    const sessionId = `${studentEmail}::${Date.now()}`
    adoptPage(sessionId, graphPage, browser)

    try {
      const finalState = await runLoginGraph({
        studentEmail: fullUsername,
        password,
        portalUrl: portal_url,
        universityDomain: university_domain,
        sessionId,
      })

      const outcome = finalState.outcome
      if (!outcome) {
        await closeLoginGraphSession(sessionId)
        res.json({ success: false, error: 'LoginGraph ended with no outcome (unexpected).' })
        return
      }

      if (outcome.kind === 'authenticated') {
        // Keep the page alive briefly for portal cookie capture, then drop.
        try {
          const portals = getUniversityPortals(university_domain)
          const portalsCaptured = await captureAndPersistPortals(graphPage, portals, studentEmail)
          res.json({ success: true, portals_captured: portalsCaptured })
        } catch (e) {
          console.warn('[session/login] post-auth capture failed:', e instanceof Error ? e.message : e)
          res.json({ success: true, portals_captured: 0 })
        } finally {
          await closeLoginGraphSession(sessionId)
        }
        return
      }

      if (outcome.kind === 'mfa_pending') {
        // Hold the page for /session/confirm or /session/sms-code. We adopt
        // the SAME page into the legacy mfaPendingPages map so existing
        // confirm/sms-code routes continue to work without modification.
        const prev = mfaPendingPages.get(studentEmail)
        if (prev && !prev.isClosed() && prev !== graphPage) await prev.close().catch(() => {})
        mfaPendingPages.set(studentEmail, graphPage)
        // Default to sms_code (an input the student types) unless mfaKind is one
        // of the explicit push factors. authenticator_app is ambiguous — many
        // tenants now use code-matching instead of pure push — so we treat it
        // as code-input by default. Push is the exception, not the rule.
        const isPush = outcome.mfaKind === 'duo_push' || outcome.mfaKind === 'okta_push'
        const isSms = !isPush
        res.json({
          success: false,
          mfa_pending: true,
          status: 'mfa_pending',
          mfa_type: isSms ? 'sms_code' : 'push',
          mfa_kind: outcome.mfaKind,
          university_domain,
          student_email: studentEmail,
          message: outcome.message,
          session_id: sessionId,
        })
        return
      }

      // outcome.kind === 'error'
      await closeLoginGraphSession(sessionId)
      res.json({
        success: false,
        error: outcome.message,
        error_code: outcome.code,
        recoverable_hint: outcome.recoverableHint,
      })
      return
    } catch (err) {
      console.error('[session/login] LoginGraph crashed:', err instanceof Error ? err.stack : err)
      await closeLoginGraphSession(sessionId)
      res.status(500).json({ success: false, error: err instanceof Error ? err.message : String(err) })
      return
    }
  }
  // ─── End LoginGraph dispatch — legacy procedural path below ────────────

  let page: Page | null = null
  try {
    const browser = await getLoginBrowser()
    page = await browser.newPage()
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session/login] browser launch failed:', msg)
    res.status(503).json({ success: false, error: 'Headless browser unavailable — check container setup.' })
    return
  }

  try {
    // Navigate to portal — will redirect to SSO provider
    await page.goto(portal_url, { waitUntil: 'domcontentloaded', timeout: 30000 })
    await new Promise(r => setTimeout(r, 2000))

    const currentUrl = page.url()
    const title = await page.title()
    const loginProvider = detectLoginProvider(currentUrl, title)
    // Capture host BEFORE auth — needed later to record Okta skill outcomes against
    // the correct domain (the page navigates away from *.okta.com after success).
    const initialHost = (() => {
      try { return new URL(currentUrl).host } catch { return '' }
    })()
    console.log(`[session/login] ${studentEmail} → ${loginProvider} (${currentUrl})`)

    switch (loginProvider) {
      case 'microsoft_entra':
        await performMicrosoftLogin(page, fullUsername, password)
        break

      case 'okta':
        await performOktaLogin(page, fullUsername, password)
        break

      case 'shibboleth':
        await performShibbolethLogin(page, fullUsername, password)
        break

      default: {
        const usernameField = await page.$('input[type="email"], input[type="text"], input[name="username"]')
        const passwordField = await page.$('input[type="password"]')
        if (!usernameField || !passwordField) {
          await page.close().catch(() => {})
          res.status(422).json({ success: false, error: 'Could not find a login form on the portal page.' })
          return
        }
        await usernameField.type(fullUsername, { delay: 40 })
        await passwordField.type(password, { delay: 40 })
        await page.keyboard.press('Enter')
        await Promise.race([
          page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 15000 }).catch(() => {}),
          new Promise(r => setTimeout(r, 5000)),
        ])
        await new Promise(r => setTimeout(r, 2000))
      }
    }

    // Evaluate post-submit state
    let state = await getPageState(page)

    if (state.type === 'login_error') {
      await page.close().catch(() => {})
      res.json({ success: false, error: state.message })
      return
    }

    if (state.type === 'mfa_duo' || state.type === 'mfa_authenticator') {
      // Snapshot the page so we can verify this is a real MFA prompt
      // (vs. a misdetected error like "incorrect username") without sshing in.
      try {
        const shotPath = `/tmp/mfa-${studentEmail.replace(/[^a-z0-9]/gi, '_')}-${Date.now()}.png`
        await page.screenshot({ path: shotPath as `${string}.png`, fullPage: true })
        const bodySnippet = await page.evaluate(() =>
          (document.body?.innerText ?? '').replace(/\s+/g, ' ').slice(0, 400)
        )
        console.log(`[session/login] MFA detected at ${page.url()}`)
        console.log(`[session/login] body snippet: "${bodySnippet}"`)
        console.log(`[session/login] screenshot saved to ${shotPath}`)
      } catch (e) {
        console.warn('[session/login] screenshot failed:', e instanceof Error ? e.message : e)
      }

      // Classify the MFA kind. Now covers Microsoft Entra + Duo Push (NYU)
      // in addition to Okta. SMS cannot complete headless without the
      // student typing the code, so it ALWAYS persists the page for
      // /session/sms-code. Push factors auto-complete from the phone tap;
      // for those we keep the polling path.
      const mfaKind: MfaKind = await classifyMfa(page)
      console.log(`[session/login] MFA kind: ${mfaKind} (provider=${loginProvider})`)

      if (mfaKind === 'sms_factor_select') {
        // Auto-click "Send a code via SMS" so a code is on its way to the student's phone
        // and Okta advances to the code-entry input.
        const armed = await armOktaSmsFactor(page)
        if (!armed) {
          await page.close().catch(() => {})
          res.json({
            success: false,
            error: 'Could not arm Okta SMS factor — "Send a code via SMS" button not found or did not advance.',
          })
          return
        }
      }

      // SMS-code MFA: ALWAYS persist + return mfa_pending; ignore wait_for_mfa
      // because we can't auto-complete an SMS code without the student.
      if (mfaKind === 'sms_factor_select' || mfaKind === 'sms_code_entry') {
        const prev = mfaPendingPages.get(studentEmail)
        if (prev && !prev.isClosed() && prev !== page) await prev.close().catch(() => {})
        mfaPendingPages.set(studentEmail, page)

        res.json({
          success: false,
          mfa_pending: true,
          status: 'mfa_pending',
          mfa_type: 'sms_code',
          university_domain,
          student_email: studentEmail,
          message: 'A code has been sent via SMS. Enter it to complete sign-in.',
        })
        return
      }

      if (wait_for_mfa) {
        // Background login + push MFA: poll for up to 3 minutes while student approves on phone.
        // SMS code MFA is excluded from this branch above.
        console.log(`[session/login] MFA pending for ${studentEmail}, waiting up to 3 min...`)
        const deadline = Date.now() + 180_000
        let resolved = false

        while (Date.now() < deadline) {
          await new Promise(r => setTimeout(r, 6000))
          state = await getPageState(page)
          if (state.type === 'kmsi' || state.type === 'authenticated') { resolved = true; break }
          if (state.type === 'login_error') {
            await page.close().catch(() => {})
            res.json({ success: false, error: (state as { message: string }).message })
            return
          }
        }

        if (!resolved) {
          await page.close().catch(() => {})
          res.json({ success: false, mfa_timeout: true, error: 'MFA was not approved within 3 minutes.' })
          return
        }
      } else {
        // Interactive push MFA: store page so /session/confirm can pick it up after student approves.
        const prev = mfaPendingPages.get(studentEmail)
        if (prev && !prev.isClosed() && prev !== page) await prev.close().catch(() => {})
        mfaPendingPages.set(studentEmail, page)

        res.json({
          success: false,
          mfa_pending: true,
          status: 'mfa_pending',
          mfa_type: 'push',
          university_domain,
          student_email: studentEmail,
          message: (state as { message: string }).message,
        })
        return
      }
    }

    // KMSI ("Stay signed in?") — click Yes
    if (state.type === 'kmsi') {
      await page.click('#idSIButton9').catch(() => {})
      await Promise.race([
        page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 10000 }).catch(() => {}),
        new Promise(r => setTimeout(r, 3000)),
      ])
    }

    // Capture cookies for all university portals via SSO chain
    const portals = getUniversityPortals(university_domain)
    const captured = await captureAndPersistPortals(page, portals, studentEmail)

    await upsertStudentIdentity({
      email: studentEmail,
      university_domain,
      portal_url,
    })

    // Record Okta skill outcome — success only if we actually captured portal cookies.
    // Zero captures means SSO didn't take, even if the form submission "succeeded".
    if (loginProvider === 'okta' && initialHost) {
      await recordOktaSkillOutcome(initialHost, captured > 0 ? 'success' : 'failure')
    }

    await page.close().catch(() => {})
    console.log(`[session/login] success — ${studentEmail}, ${captured} portals captured`)
    res.json({ success: true, student_email: studentEmail, portals_captured: captured, ttl_minutes: 480 })

  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session/login] error:', msg)
    await page?.close().catch(() => {})
    res.status(500).json({ success: false, error: msg })
  }
})


/**
 * POST /session/sync-courses
 *
 * Runs the CourseAgent LangGraph for this student — fetches 100% of their
 * courses, modules, assignments, and resources via the LMS REST API using
 * the cookie session captured by login-graph. No vision, no scraping, no
 * LLM in the loop. Persists incrementally to Falkor via lms_graph_write.
 */
router.post('/session/sync-courses', async (req: Request, res: Response) => {
  const { student_email, university_domain, portal_base_url, platform, course_lms_id } = req.body ?? {}
  if (!student_email || !university_domain || !portal_base_url) {
    res.status(400).json({ error: 'student_email, university_domain, and portal_base_url are required' })
    return
  }
  try {
    const result = await runCourseGraph({
      studentEmail:     student_email,
      universityDomain: university_domain,
      portalBaseUrl:    portal_base_url,
      platform:         platform ?? 'd2l',
      courseIdFilter:   typeof course_lms_id === 'string' && course_lms_id.length > 0
        ? course_lms_id
        : undefined,
    })
    res.json({
      success: true,
      outcome: result.outcome,
      courses_count: (result.courses ?? []).length,
      modules_count: (result.modules ?? []).length,
      assignments_count: (result.assignments ?? []).length,
      resources_count: (result.resources ?? []).length,
      announcements_count: (result.announcements ?? []).length,
      discussions_count: (result.discussions ?? []).length,
      grades_count: (result.grades ?? []).length,
      syllabi_count: (result.syllabi ?? []).length,
      quizzes_count: (result.quizzes ?? []).length,
      calendar_events_count: (result.calendarEvents ?? []).length,
      errors: result.errors ?? [],
    })
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session/sync-courses] crashed:', msg)
    res.status(500).json({ success: false, error: msg })
  }
})

/**
 * POST /session/confirm
 *
 * Called after the student approves MFA.  Checks the stored headless browser page
 * for this student (placed there by /session/login on mfa_pending), confirms the
 * MFA has been approved, captures portal cookies, and stores them in Neo4j.
 *
 * Falls back to trying SSO on a fresh page if no pending page is tracked
 * (covers the legacy OpenClaw / external browser case).
 *
 * Possible responses:
 *   { success: true, portals_captured: N }
 *   { success: false, mfa_still_pending: true }   — MFA not yet approved
 */
router.post('/session/confirm', async (req: Request, res: Response) => {
  const { university_domain, student_email } = req.body
  if (!university_domain || !student_email) {
    res.status(400).json({ error: 'university_domain and student_email are required' })
    return
  }

  try {
    const portals = getUniversityPortals(university_domain)

    // -----------------------------------------------------------------------
    // Primary: use the headless page stored on mfa_pending
    // -----------------------------------------------------------------------
    const pendingPage = mfaPendingPages.get(student_email)
    if (pendingPage && !pendingPage.isClosed()) {
      const state = await getPageState(pendingPage)

      if (state.type === 'mfa_duo' || state.type === 'mfa_authenticator') {
        res.json({
          success: false,
          mfa_still_pending: true,
          message: 'MFA has not been approved yet — please approve the request in your authenticator then try again.',
        })
        return
      }

      // Handle KMSI if it appeared after MFA approval
      if (state.type === 'kmsi') {
        await pendingPage.click('#idSIButton9').catch(() => {})
        await Promise.race([
          pendingPage.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 10000 }).catch(() => {}),
          new Promise(r => setTimeout(r, 3000)),
        ])
      }

      const captured = await captureAndPersistPortals(pendingPage, portals, student_email)
      mfaPendingPages.delete(student_email)
      await pendingPage.close().catch(() => {})

      if (captured === 0) {
        res.json({
          success: false,
          mfa_still_pending: true,
          message: 'MFA approved but could not reach any portals yet — please try again in a moment.',
        })
        return
      }

      await upsertStudentIdentity({ email: student_email, university_domain })

      console.log(`[session/confirm] success (headless) — ${student_email}, ${captured} portals captured`)
      res.json({ success: true, student_email, portals_captured: captured, ttl_minutes: 480 })
      return
    }

    // -----------------------------------------------------------------------
    // Fallback: open a fresh headless page and try SSO without credentials.
    // Works when an Azure AD / Shibboleth SSO session already exists in the
    // login browser (e.g. after a previous successful authenticate).
    // -----------------------------------------------------------------------
    const browser = await getLoginBrowser()
    const page = await browser.newPage()
    try {
      const captured = await captureAndPersistPortals(page, portals, student_email)

      if (captured === 0) {
        res.json({
          success: false,
          mfa_still_pending: true,
          message: 'Could not access any portals — MFA may not have completed yet. Please try again.',
        })
        return
      }

      await upsertStudentIdentity({ email: student_email, university_domain })

      console.log(`[session/confirm] success (SSO fallback) — ${student_email}, ${captured} portals captured`)
      res.json({ success: true, student_email, portals_captured: captured, ttl_minutes: 480 })
    } finally {
      await page.close().catch(() => {})
    }

  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session/confirm] error:', msg)
    res.status(500).json({ success: false, error: msg })
  }
})

/**
 * POST /session/sms-code
 *
 * Completes an Okta SMS-MFA login by filling the 6-digit code the student typed
 * in the dashboard modal into the persisted headless page (kept open in
 * mfaPendingPages by /session/login when SMS MFA was detected).
 *
 * Body: { student_email, university_domain, code }
 *
 * Responses:
 *   { success: true, portals_captured: N }
 *   { success: false, mfa_still_pending: true }   — code rejected, page still on MFA
 *   { success: false, error: '...' }              — no pending page, code malformed, etc.
 */
router.post('/session/sms-code', async (req: Request, res: Response) => {
  const { student_email, university_domain, code } = req.body
  if (!student_email || !university_domain || !code) {
    res.status(400).json({ error: 'student_email, university_domain, and code are required' })
    return
  }

  const pendingPage = mfaPendingPages.get(student_email)
  const allKeys = Array.from(mfaPendingPages.keys())
  if (!pendingPage) {
    console.warn(`[session/sms-code] no pending page for "${student_email}". Current keys: [${allKeys.join(', ')}]`)
    res.status(409).json({
      success: false,
      error: `No pending MFA login for ${student_email}. Re-trigger /session/login.`,
      pending_for: allKeys,
    })
    return
  }
  if (pendingPage.isClosed()) {
    console.warn(`[session/sms-code] pending page for "${student_email}" is CLOSED. Other keys: [${allKeys.join(', ')}]`)
    mfaPendingPages.delete(student_email)
    res.status(409).json({
      success: false,
      error: 'The headless page for this MFA flow has been closed (possibly due to a duplicate /session/login). Please log in again.',
    })
    return
  }
  console.log(`[session/sms-code] proceeding for ${student_email} at ${pendingPage.url()}`)

  try {
    const initialHost = (() => {
      try { return new URL(pendingPage.url()).host } catch { return '' }
    })()

    await submitOktaSmsCode(pendingPage, code)

    // Re-classify: did the code take?  If we're still on an Okta MFA screen, the code was wrong.
    const stillOnOkta = /https?:\/\/[^/]+\.okta\.com/.test(pendingPage.url())
    if (stillOnOkta) {
      const kindAfter = await classifyOktaMfa(pendingPage)
      if (kindAfter === 'sms_code_entry' || kindAfter === 'sms_factor_select') {
        // Surface inline error if Okta rendered one (e.g. "Invalid code").
        let message = 'Code was not accepted. Please try again.'
        try {
          const errorEl = await pendingPage.$('.o-form-fieldset-error, .infobox-error, [data-se="o-form-error-container"]')
          if (errorEl) {
            const text = await pendingPage.evaluate(el => (el as HTMLElement).innerText.trim(), errorEl)
            if (text) message = `Okta: ${text}`
          }
        } catch { /* ignore */ }
        res.json({ success: false, mfa_still_pending: true, message })
        return
      }
    }

    // Code was accepted — capture cookies for every configured portal.
    const portals = getUniversityPortals(university_domain)
    const captured = await captureAndPersistPortals(pendingPage, portals, student_email)

    await upsertStudentIdentity({ email: student_email, university_domain })

    if (initialHost) {
      await recordOktaSkillOutcome(initialHost, captured > 0 ? 'success' : 'failure')
    }

    mfaPendingPages.delete(student_email)
    await pendingPage.close().catch(() => {})

    if (captured === 0) {
      res.json({
        success: false,
        error: 'MFA accepted but no portals could be captured — the SSO chain may have failed.',
      })
      return
    }

    console.log(`[session/sms-code] success — ${student_email}, ${captured} portals captured`)
    res.json({ success: true, student_email, portals_captured: captured, ttl_minutes: 480 })
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session/sms-code] error:', msg)
    res.status(500).json({ success: false, error: msg })
  }
})

/**
 * POST /session
 * Frontend/tool sends cookies after student completes portal login externally.
 */
router.post('/session', async (req: Request, res: Response) => {
  const { student_email, university_domain, cookies, portal_url } = req.body
  if (!student_email || !university_domain || !cookies) {
    res.status(400).json({ error: 'student_email, university_domain, and cookies are required' })
    return
  }

  try {
    const now = new Date()
    const defaultExpiry = new Date(now.getTime() + 8 * 60 * 60 * 1000)
    let earliest = defaultExpiry
    for (const c of cookies) {
      if (c.expires && c.expires !== 'session') {
        const exp = new Date(c.expires)
        if (exp < earliest && exp > now) earliest = exp
      }
    }

    await upsertPortalSession({
      student_email,
      university_domain,
      portal_url: portal_url || null,
      cookies_json: JSON.stringify(cookies),
      captured_at: now.toISOString(),
      expires_at: earliest.toISOString(),
    })

    await upsertStudentIdentity({
      email: student_email,
      university_domain,
      portal_url: portal_url || null,
    })

    res.json({ captured: true, cookie_count: cookies.length, expires_at: earliest.toISOString(), ttl_minutes: Math.round((earliest.getTime() - now.getTime()) / 60000) })
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[session] capture error:', msg)
    res.status(500).json({ error: msg })
  }
})

/**
 * GET /session?student_email=<email>&university_domain=<domain>
 */
router.get('/session', async (req: Request, res: Response) => {
  const email = req.query.student_email as string
  const domain = req.query.university_domain as string
  if (!email) { res.status(400).json({ error: 'student_email is required' }); return }

  try {
    const rec = await findPortalSession(email, domain)

    if (!rec) { res.json({ status: 'none', message: 'No portal session. Student needs to log in.' }); return }

    if (rec.status === 'invalid') {
      res.json({
        status: 'invalid',
        reason: (rec as { invalidation_reason?: string }).invalidation_reason || 'Session was invalidated',
        invalidated_at: (rec as { invalidated_at?: string }).invalidated_at,
      })
      return
    }

    const now = new Date()
    const expiresAt = rec.expires_at ? new Date(rec.expires_at) : null
    if (expiresAt && expiresAt <= now) {
      await markPortalSessionsExpired(email)
      res.json({ status: 'expired', expired_at: rec.expires_at, message: 'Session expired. Student needs to re-login.' })
      return
    }

    const cookies = rec.cookies_json ? JSON.parse(rec.cookies_json) : []
    res.json({
      status: 'active', university_domain: rec.university_domain, portal_url: rec.portal_url,
      portal_name: rec.portal_name || null,
      cookie_count: cookies.length,
      ttl_minutes: expiresAt ? Math.round((expiresAt.getTime() - now.getTime()) / 60000) : null,
      captured_at: rec.captured_at, expires_at: rec.expires_at,
    })
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    res.status(500).json({ error: msg })
  }
})

/**
 * POST /invoke
 */
router.post('/invoke', async (req: Request, res: Response) => {
  const { message, student_email, conversation_id, agent } = req.body
  if (!message || !student_email) {
    res.status(400).json({ error: 'message and student_email are required' })
    return
  }

  try {
    const convId = conversation_id || null
    const now = new Date().toISOString()

    await appendUserMessage({
      student_email,
      conversation_id: convId ?? '',
      content: message,
      timestamp: now,
    })

    const result = await invoke({ message, student_email, conversation_id, agent })

    await appendAssistantMessage({
      student_email,
      conversation_id: convId ?? '',
      content: result.response,
      agent: result.agent || '',
      tokens: result.tokens || 0,
      timestamp: new Date().toISOString(),
    })

    res.json(result)
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    console.error('[invoke] error:', msg)
    res.status(500).json({ error: msg })
  }
})

/**
 * GET /history?student_email=<email>&limit=<n>
 */
router.get('/history', async (req: Request, res: Response) => {
  const email = req.query.student_email as string
  if (!email) { res.status(400).json({ error: 'student_email is required' }); return }
  const limit = parseInt(req.query.limit as string) || 50

  try {
    const history = await listConversationHistory(email, limit)
    res.json(history)
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err)
    res.status(500).json({ error: msg })
  }
})
