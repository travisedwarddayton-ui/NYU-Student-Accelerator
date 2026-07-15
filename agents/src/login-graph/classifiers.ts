/**
 * Deterministic page-state + MFA classifiers — design §4.2 + §4.6.
 *
 * No LLM. Inspects URL + DOM. These are the keystone nodes — the bug we're
 * fixing exists today because page-state classification was distributed
 * across many switch-on-IdP functions, each of which had its own implicit
 * idea of what page it was on. Centralising it here makes the routing
 * deterministic and testable.
 */
import type { Page } from 'puppeteer-core'
import type { PageStateKind, MfaKind, IdpKind } from './state.js'

export interface ClassifiedPage {
  pageState: PageStateKind
  idp: IdpKind
  url: string
  title: string
}

function detectIdp(url: string, title: string): IdpKind {
  const u = url.toLowerCase()
  const t = title.toLowerCase()
  if (u.includes('login.microsoftonline.com') || u.includes('login.windows.net')) return 'microsoft_entra'
  if (/https?:\/\/[^/]+\.okta\.com(?::\d+)?\//.test(u) || t.includes('okta')) return 'okta'
  if (u.includes('/idp/') || u.includes('shibboleth') || t.includes('shibboleth')) return 'shibboleth'
  return 'generic'
}

/**
 * Classify what's currently on the page. Probe DOM selectors in priority
 * order; the first match wins. Returns 'unknown' if nothing matches — caller
 * should retry after a short delay (capped at BUDGETS.CLASSIFY_RETRY_CAP).
 */
export async function classifyPageState(page: Page): Promise<ClassifiedPage> {
  const url = page.url()
  const title = await page.title().catch(() => '')
  const idp = detectIdp(url, title)
  const u = url.toLowerCase()

  // Read body text + structural signals in a single page evaluate (one IPC).
  const probe = await page.evaluate(() => {
    const visible = (el: HTMLElement): boolean => {
      const r = el.getBoundingClientRect()
      if (r.width < 4 || r.height < 4) return false
      const cs = window.getComputedStyle(el)
      return cs.display !== 'none' && cs.visibility !== 'hidden'
    }
    const has = (sel: string): boolean => {
      const el = document.querySelector(sel) as HTMLElement | null
      return !!el && visible(el)
    }
    const body = (document.body?.innerText ?? '').toLowerCase().slice(0, 3000)
    return {
      hasMsLoginfmt:   has('input[name="loginfmt"]') || has('#i0116'),
      hasMsPasswd:     has('input[name="passwd"]')   || has('#i0118'),
      hasMsKmsi:       has('#KmsiCheckboxField')     || /idsibutton9.*value=.yes/i.test(document.documentElement.outerHTML),
      hasOktaIdent:    has('input[name="identifier"]'),
      hasOktaPasscode: has('input[name="credentials.passcode"]') || has('input[name="password"][type="password"]'),
      hasGenericUser:  has('input[type="email"]') || has('input[type="text"][name*="user" i]') || has('input[name="username"]'),
      hasGenericPwd:   has('input[type="password"]'),
      body,
      readyState: document.readyState,
      lastNavTs: (performance.timing?.navigationStart ?? 0),
    }
  })

  // Recent redirect? Wait one more tick.
  if (probe.readyState !== 'complete') {
    return { pageState: 'redirect_settle', idp, url, title }
  }

  // ─── error states first (cheapest body-text match) ─────────────────────
  if (
    probe.body.includes('invalid credentials') ||
    probe.body.includes('incorrect username or password') ||
    probe.body.includes('your account or password is incorrect') ||
    probe.body.includes("that microsoft account doesn't exist") ||
    probe.body.includes("that account doesn't exist") ||
    probe.body.includes("we couldn't find an account") ||
    probe.body.includes('your account is locked') ||
    probe.body.includes('username or password is incorrect') ||
    probe.body.includes('password is incorrect') ||
    probe.body.includes('account does not exist')
  ) {
    return { pageState: 'login_error', idp, url, title }
  }

  // ─── Duo "Send a passcode" prompt page ──────────────────────────────────
  // Duo's universal prompt shows a "Send a passcode" button when SMS is the
  // factor; clicking it dispatches the SMS. Match BEFORE duo_sms_code_entry
  // because both pages mention "passcode" in body text, but only this one
  // has the explicit "send" CTA.
  if (
    (u.includes('duosecurity.com') || u.includes('duofed')) &&
    (probe.body.includes('send a passcode') ||
     probe.body.includes('send me a passcode') ||
     probe.body.includes('send a text passcode'))
  ) {
    return { pageState: 'duo_send_passcode_required', idp, url, title }
  }

  // ─── Duo SMS code-entry page (post-tile-click) ──────────────────────────
  // After the student (or duoChooseFactor) clicks "Approve with MFA (Duo)",
  // NYU's Duo flow sends an SMS passcode and renders a code-input form.
  // We may be on the MS Entra surface (login.microsoftonline.com) still or
  // on Duo's own surface (api-XXXX.duosecurity.com / *.duofed.com). Match
  // on body text + URL signals.
  if (
    (probe.body.includes('passcode') ||
     probe.body.includes('enter the code') ||
     probe.body.includes('enter your code') ||
     probe.body.includes('we sent a code') ||
     probe.body.includes('text message')) &&
    (u.includes('duosecurity.com') ||
     u.includes('duofed') ||
     u.includes('login.microsoftonline.com'))
  ) {
    return { pageState: 'duo_sms_code_entry', idp, url, title }
  }

  // ─── Duo factor-selector page (NYU pattern) ─────────────────────────────
  // The MS Entra MFA page renders a clickable tile "Approve with MFA (Duo)"
  // that the user must click to trigger the actual Duo push. The text
  // "you will be redirected to complete sign-in" is the unambiguous signal
  // that nothing has been sent yet — distinct from "approve sign-in request"
  // which fires on the post-push waiting page.
  if (
    probe.body.includes('approve with mfa (duo)') &&
    (probe.body.includes('you will be redirected') ||
     probe.body.includes('redirected to complete sign-in'))
  ) {
    return { pageState: 'duo_selection_required', idp, url, title }
  }

  // ─── MFA detection (must come BEFORE form detection — MFA pages on
  //     login.microsoftonline.com sometimes also have residual form inputs) ─
  if (
    probe.body.includes('approve with mfa (duo)') ||
    probe.body.includes('duo push') ||
    probe.body.includes('open the okta verify app') ||
    probe.body.includes('approve sign-in request') ||
    probe.body.includes('check your phone') ||
    probe.body.includes('verify your identity') ||
    probe.body.includes('number matching') ||
    probe.body.includes('sent a push') ||
    probe.body.includes('enter the code we sent') ||
    probe.body.includes('we sent a code') ||
    probe.body.includes('enter a code from the authenticator app') ||
    probe.body.includes('sent a code to your email')
  ) {
    return { pageState: 'mfa_in_progress', idp, url, title }
  }

  // ─── Microsoft Entra forms ─────────────────────────────────────────────
  // Microsoft's SPA mounts BOTH loginfmt and passwd inputs in the DOM at
  // various points in the flow — selector presence alone is not enough to
  // distinguish the steps. Use body-text signals (the visible UX strings)
  // to disambiguate. Anchored on real production page snapshots.
  if (idp === 'microsoft_entra') {
    // KMSI first — its body string is unambiguous.
    if (probe.hasMsKmsi || probe.body.includes('stay signed in')) {
      return { pageState: 'ms_kmsi', idp, url, title }
    }
    // Password step — UI strings that ONLY appear on the password prompt.
    const isPasswordStep =
      probe.hasMsPasswd && (
        probe.body.includes('enter password') ||
        probe.body.includes('enter the password') ||
        probe.body.includes('welcome back') ||
        probe.body.includes('forgotten my password') ||
        probe.body.includes('forgot my password')
      )
    if (isPasswordStep) return { pageState: 'ms_password_form', idp, url, title }
    // Username step — visible loginfmt OR UI strings unique to that prompt.
    const isUsernameStep =
      probe.hasMsLoginfmt ||
      probe.body.includes('enter a valid email') ||
      probe.body.includes('use your email, phone') ||
      probe.body.includes("doesn't look like an email")
    if (isUsernameStep) return { pageState: 'ms_username_form', idp, url, title }
    // Final fallback (uncommon — e.g. Microsoft re-skinned the page):
    // passwd input present but no corroborating text → call it a password
    // step rather than getting stuck.
    if (probe.hasMsPasswd) return { pageState: 'ms_password_form', idp, url, title }
  }

  // ─── Okta forms ────────────────────────────────────────────────────────
  if (idp === 'okta') {
    if (probe.hasOktaPasscode) return { pageState: 'okta_password_form', idp, url, title }
    if (probe.hasOktaIdent)    return { pageState: 'okta_username_form', idp, url, title }
  }

  // ─── Shibboleth / generic forms ────────────────────────────────────────
  if (idp === 'shibboleth' && probe.hasGenericUser && probe.hasGenericPwd) {
    return { pageState: 'shib_login_form', idp, url, title }
  }
  if (probe.hasGenericUser && probe.hasGenericPwd) {
    return { pageState: 'generic_login_form', idp, url, title }
  }

  // ─── Portal-landed heuristic ───────────────────────────────────────────
  // No login forms, no MFA UI, not on a known IdP host — likely the LMS itself.
  if (
    !probe.hasMsLoginfmt && !probe.hasMsPasswd &&
    !probe.hasOktaIdent  && !probe.hasOktaPasscode &&
    !probe.hasGenericPwd &&
    !u.includes('login.microsoftonline.com') &&
    !u.includes('.okta.com') &&
    !u.includes('duosecurity.com') &&
    !u.includes('shibboleth')
  ) {
    return { pageState: 'portal_landed', idp, url, title }
  }

  // ─── IdP-host fallback ─────────────────────────────────────────────────
  // We're on a known IdP host but no form or MFA UI is rendered yet —
  // the page is mid-redirect (e.g. /saml2?SAMLRequest=... before MS resolves
  // the tenant) or the SPA is still mounting. Treat as transient so the
  // graph waits 1.5s and retries instead of bailing with NO_LOGIN_FORM.
  if (
    idp === 'microsoft_entra' ||
    idp === 'okta' ||
    u.includes('duosecurity.com') ||
    u.includes('shibboleth')
  ) {
    return { pageState: 'redirect_settle', idp, url, title }
  }

  return { pageState: 'unknown', idp, url, title }
}

/**
 * Classify the MFA factor being requested. Called when pageState =
 * 'mfa_in_progress'. Deterministic — URL + body-text matching.
 */
export async function classifyMfa(page: Page): Promise<MfaKind> {
  const url = page.url().toLowerCase()
  const body = (await page.evaluate(() =>
    (document.body?.innerText ?? '').toLowerCase().slice(0, 3000)
  )).slice(0, 3000)

  // ── Microsoft Entra federated Duo Push (NYU and many similar) ──────────
  if (
    url.includes('login.microsoftonline.com') ||
    url.includes('login.windows.net') ||
    url.includes('duosecurity.com') ||
    url.includes('duofed')
  ) {
    if (body.includes('approve with mfa (duo)') || body.includes('duo push')) return 'duo_push'
    if (body.includes('passcode') && body.includes('duo'))                     return 'duo_totp'
    if (body.includes('sms') && body.includes('duo'))                          return 'duo_sms'
    if (body.includes('approve sign-in request') || body.includes('check your phone') ||
        body.includes('verify your identity') || body.includes('number matching')) {
      return 'authenticator_app'
    }
  }

  // ── Okta MFA variants ──────────────────────────────────────────────────
  const hasCodeInput = await page.evaluate(() => {
    const inputs = Array.from(document.querySelectorAll<HTMLInputElement>('input'))
    return inputs.some(i =>
      (i.name?.includes('passCode') || i.name?.includes('code') || i.autocomplete === 'one-time-code') &&
      i.type !== 'hidden'
    )
  })
  if (hasCodeInput && (body.includes('enter the code') || body.includes('enter your code') ||
                       body.includes('we sent a code') || body.includes('check your text messages'))) {
    return 'okta_sms'
  }
  if (body.includes('send a code via sms') || body.includes('verify with your phone') ||
      body.includes('receive a voice call')) {
    return 'okta_sms'
  }
  if (body.includes('open the okta verify app') || body.includes('push notification') ||
      body.includes('approve sign-in') || body.includes('get a push notification')) {
    return 'okta_push'
  }
  if (body.includes('enter a code from the authenticator app')) return 'okta_totp'
  if (body.includes('sent a code to your email'))               return 'okta_email'

  return 'unknown'
}
