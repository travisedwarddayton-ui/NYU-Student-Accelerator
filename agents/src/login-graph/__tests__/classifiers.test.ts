/**
 * Deterministic classifier tests — design §4.2 + §4.6, acceptance suite.
 *
 * These are the high-leverage tests: adding a new IdP or MFA type means
 * adding one fixture + one assertion below. The classifiers themselves
 * contain no LLM calls, so the tests are fast and stable.
 */
import { describe, it, expect } from 'vitest'
import { classifyPageState, classifyMfa } from '../classifiers.js'
import { makeMockPage } from './mock-page.js'
import * as fx from './fixtures.js'

describe('classifyPageState', () => {
  // ── Microsoft Entra ID ────────────────────────────────────────────────
  it('classifies Microsoft loginfmt as ms_username_form', async () => {
    const page = makeMockPage(fx.msUsernameForm)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('ms_username_form')
    expect(result.idp).toBe('microsoft_entra')
  })

  it('classifies Microsoft password page as ms_password_form', async () => {
    const page = makeMockPage(fx.msPasswordForm)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('ms_password_form')
  })

  // ── Regression: the bug that took 4 attempts against real NYU on 2026-05-20.
  // Microsoft's SPA mounts BOTH inputs in the DOM; selector presence cannot
  // disambiguate, the classifier MUST use body text.
  it('classifies overlapping-DOM page as ms_username_form when body says "enter a valid email"', async () => {
    const page = makeMockPage(fx.msUsernameFormWithGhostPasswd)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('ms_username_form')
  })

  it('classifies overlapping-DOM page as ms_password_form when body says "welcome back / enter password"', async () => {
    const page = makeMockPage(fx.msPasswordFormWithGhostLoginfmt)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('ms_password_form')
  })

  it('classifies Microsoft KMSI page as ms_kmsi', async () => {
    const page = makeMockPage(fx.msKmsiPage)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('ms_kmsi')
  })

  // ── The NYU + Duo bug fixture (the original failure case) ─────────────
  it('classifies NYU Duo MFA page as mfa_in_progress (NOT ms_username_form)', async () => {
    const page = makeMockPage(fx.nyuDuoMfaPage)
    const result = await classifyPageState(page as any)
    // This is the assertion that proves the original bug is fixed —
    // pre-LoginGraph, performMicrosoftLogin blindly assumed loginfmt.
    expect(result.pageState).toBe('mfa_in_progress')
    expect(result.idp).toBe('microsoft_entra')
  })

  it('classifies Microsoft Authenticator MFA as mfa_in_progress', async () => {
    const page = makeMockPage(fx.msAuthenticatorMfaPage)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('mfa_in_progress')
  })

  it('classifies Microsoft invalid-credentials page as login_error', async () => {
    const page = makeMockPage(fx.msInvalidCreds)
    const result = await classifyPageState(page as any)
    // Body contains "incorrect" which the classifier's error-detector picks up
    // before falling through to form detection.
    expect(result.pageState).toBe('login_error')
  })

  // ── Okta ──────────────────────────────────────────────────────────────
  it('classifies Okta username form as okta_username_form', async () => {
    const page = makeMockPage(fx.oktaUsernameForm)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('okta_username_form')
    expect(result.idp).toBe('okta')
  })

  it('classifies Okta password form as okta_password_form', async () => {
    const page = makeMockPage(fx.oktaPasswordForm)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('okta_password_form')
  })

  it('classifies Okta push MFA as mfa_in_progress', async () => {
    const page = makeMockPage(fx.oktaPushMfaPage)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('mfa_in_progress')
  })

  it('classifies Okta SMS code-entry as mfa_in_progress', async () => {
    const page = makeMockPage(fx.oktaSmsCodeEntry)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('mfa_in_progress')
  })

  // ── Other IdPs ────────────────────────────────────────────────────────
  it('classifies Shibboleth form as shib_login_form', async () => {
    const page = makeMockPage(fx.shibLoginForm)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('shib_login_form')
    expect(result.idp).toBe('shibboleth')
  })

  it('classifies generic portal login as generic_login_form', async () => {
    const page = makeMockPage(fx.genericLoginForm)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('generic_login_form')
  })

  it('classifies portal-landed page as portal_landed', async () => {
    const page = makeMockPage(fx.portalLandedPage)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('portal_landed')
  })

  it('classifies fully-unknown page as unknown', async () => {
    const page = makeMockPage(fx.unknownPage)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('unknown')
  })

  it('classifies in-flight redirect (readyState=loading) as redirect_settle', async () => {
    const page = makeMockPage(fx.redirectInFlight)
    const result = await classifyPageState(page as any)
    expect(result.pageState).toBe('redirect_settle')
  })

  // ── IdP-detection sanity ───────────────────────────────────────────────
  it('detects microsoft_entra IdP from the URL even for unknown page shape', async () => {
    const page = makeMockPage({
      url: 'https://login.microsoftonline.com/common/oauth2/v2.0/authorize',
      title: 'Microsoft',
      bodyText: '',
      presentSelectors: [],
    })
    const result = await classifyPageState(page as any)
    expect(result.idp).toBe('microsoft_entra')
  })

  it('detects okta IdP from a *.okta.com URL', async () => {
    const page = makeMockPage({
      url: 'https://utampa.okta.com/some/page',
      title: '',
      bodyText: '',
      presentSelectors: [],
    })
    const result = await classifyPageState(page as any)
    expect(result.idp).toBe('okta')
  })
})

describe('classifyMfa', () => {
  // ── The NYU bug fixture ───────────────────────────────────────────────
  it('classifies NYU Duo Push as duo_push (the credit case from the original bug)', async () => {
    const page = makeMockPage(fx.nyuDuoMfaPage)
    const result = await classifyMfa(page as any)
    // Pre-fix, classifyOktaMfa (Okta-only) returned 'unknown' here.
    expect(result).toBe('duo_push')
  })

  it('classifies Microsoft Authenticator push as authenticator_app', async () => {
    const page = makeMockPage(fx.msAuthenticatorMfaPage)
    const result = await classifyMfa(page as any)
    expect(result).toBe('authenticator_app')
  })

  it('classifies Okta push as okta_push', async () => {
    const page = makeMockPage(fx.oktaPushMfaPage)
    const result = await classifyMfa(page as any)
    expect(result).toBe('okta_push')
  })

  it('classifies Okta SMS code-entry as okta_sms', async () => {
    const page = makeMockPage(fx.oktaSmsCodeEntry)
    const result = await classifyMfa(page as any)
    expect(result).toBe('okta_sms')
  })

  it('classifies Okta SMS factor-select as okta_sms', async () => {
    const page = makeMockPage(fx.oktaSmsFactorSelect)
    const result = await classifyMfa(page as any)
    expect(result).toBe('okta_sms')
  })

  it('returns unknown for non-MFA pages', async () => {
    const page = makeMockPage(fx.portalLandedPage)
    const result = await classifyMfa(page as any)
    expect(result).toBe('unknown')
  })
})
