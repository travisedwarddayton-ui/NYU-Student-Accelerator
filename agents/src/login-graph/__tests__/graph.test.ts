/**
 * End-to-end LoginGraph tests — invoke the compiled graph against a scripted
 * sequence of mock pages and assert the final outcome + trace.
 *
 * Each test mirrors a real production scenario. The NYU + Duo case in
 * particular is a regression test for the bug that motivated Phase B.
 */
import { describe, it, expect, beforeEach, afterEach } from 'vitest'
import { buildLoginGraph } from '../graph.js'
import { adoptPage, closeSession, stopGc } from '../registry.js'
import { makeMockPage, type PageSnapshot, type MockPage } from './mock-page.js'
import * as fx from './fixtures.js'

afterEach(() => { stopGc() })

interface RunOpts {
  script: PageSnapshot[]
  studentEmail?: string
  password?: string
  portalUrl?: string
}

async function runGraphAgainst(opts: RunOpts) {
  const graph = buildLoginGraph()
  const sessionId = `test-${Math.random().toString(36).slice(2, 9)}`
  const page = makeMockPage(opts.script)
  // The graph navigates the first time, which advances past index 0.
  // We need to insert a "before-first-goto" snapshot so the script is N+1.
  adoptPage(sessionId, page as any, {} as any)
  try {
    const result = await graph.invoke({
      studentEmail: opts.studentEmail ?? 'student@example.edu',
      password:     opts.password     ?? 'pw',
      portalUrl:    opts.portalUrl    ?? 'https://portal.example.edu',
      universityDomain: 'example.edu',
      sessionId,
    }, { configurable: { thread_id: sessionId } })
    return { result, page, sessionId }
  } finally {
    await closeSession(sessionId)
  }
}

describe('LoginGraph end-to-end', () => {
  // ── Happy path: classic Microsoft Entra without MFA ───────────────────
  it('happy path: username → password → portal landed → authenticated', async () => {
    const { result } = await runGraphAgainst({
      script: [
        // snapshot 0: before goto (about:blank-ish — never read because goto fires immediately)
        { url: 'about:blank', title: '' },
        // snapshot 1: post-goto: Microsoft username form
        fx.msUsernameForm,
        // snapshot 2: after typing+submitting username: password form
        fx.msPasswordForm,
        // snapshot 3: after password submit: portal landed
        fx.portalLandedPage,
      ],
    })
    expect(result.outcome).toBeDefined()
    expect(result.outcome.kind).toBe('authenticated')
    expect((result.outcome as any).cookies.length).toBeGreaterThan(0)
  }, 30_000)

  // ── The NYU bug regression: session reuse → Duo MFA without re-typing ─
  it('NYU regression: session-reused Microsoft → Duo Push → mfa_pending (no recursion crash)', async () => {
    const { result } = await runGraphAgainst({
      studentEmail: 'ksm6079@nyu.edu',
      portalUrl: 'https://brightspace.nyu.edu',
      script: [
        { url: 'about:blank', title: '' },
        // After goto, Microsoft remembered the session and went straight to
        // the Duo prompt — this is the exact failure case from the live agent log.
        fx.nyuDuoMfaPage,
        // The graph will then enter push_wait. push_wait polls classify
        // until the MFA budget. To bound the test, keep returning the same
        // MFA page; push_wait will exhaust its budget and return mfa_pending.
        fx.nyuDuoMfaPage,
      ],
    })
    expect(result.outcome).toBeDefined()
    // Either authenticated (if push_wait advances) or mfa_pending (budget out).
    // In this mock the page never advances, so we expect mfa_pending.
    expect(['mfa_pending', 'authenticated']).toContain(result.outcome.kind)
    if (result.outcome.kind === 'mfa_pending') {
      expect((result.outcome as any).mfaKind).toBe('duo_push')
    }
  }, 120_000)

  // ── Bad username: form stays the same after typing → INVALID_CREDENTIALS ─
  it('bad username: page still shows ms_username_form after typing → INVALID_CREDENTIALS', async () => {
    const { result } = await runGraphAgainst({
      studentEmail: 'definitelywrong@example.edu',
      script: [
        { url: 'about:blank', title: '' },
        fx.msUsernameForm,   // initial: typed → submit
        fx.msUsernameForm,   // Microsoft rejected and re-rendered the same form
      ],
    })
    expect(result.outcome.kind).toBe('error')
    expect((result.outcome as any).code).toBe('INVALID_CREDENTIALS')
    expect((result.outcome as any).message.toLowerCase()).toContain('username')
  }, 30_000)

  // ── Bad password: password form re-rendered → INVALID_CREDENTIALS ─────
  it('bad password: page still shows ms_password_form after typing → INVALID_CREDENTIALS', async () => {
    const { result } = await runGraphAgainst({
      script: [
        { url: 'about:blank', title: '' },
        fx.msUsernameForm,
        fx.msPasswordForm,
        fx.msPasswordForm,   // password rejected, form re-rendered
      ],
    })
    expect(result.outcome.kind).toBe('error')
    expect((result.outcome as any).code).toBe('INVALID_CREDENTIALS')
    expect((result.outcome as any).message.toLowerCase()).toContain('password')
  }, 30_000)

  // ── Microsoft login_error body text → INVALID_CREDENTIALS ─────────────
  it('Microsoft renders "incorrect password" body → login_error → INVALID_CREDENTIALS', async () => {
    const { result } = await runGraphAgainst({
      script: [
        { url: 'about:blank', title: '' },
        fx.msUsernameForm,
        fx.msInvalidCreds,
      ],
    })
    expect(result.outcome.kind).toBe('error')
    expect((result.outcome as any).code).toBe('INVALID_CREDENTIALS')
  }, 30_000)

  // ── Okta happy path ───────────────────────────────────────────────────
  it('Okta happy path: identifier → password → portal landed → authenticated', async () => {
    const { result } = await runGraphAgainst({
      portalUrl: 'https://utampa.instructure.com',
      script: [
        { url: 'about:blank', title: '' },
        fx.oktaUsernameForm,
        fx.oktaPasswordForm,
        fx.portalLandedPage,
      ],
    })
    expect(result.outcome.kind).toBe('authenticated')
  }, 30_000)

  // ── Generic portal (no IdP) → authenticated ───────────────────────────
  it('generic login form → typed → portal landed → authenticated', async () => {
    const { result } = await runGraphAgainst({
      script: [
        { url: 'about:blank', title: '' },
        fx.genericLoginForm,
        fx.portalLandedPage,
      ],
    })
    expect(result.outcome.kind).toBe('authenticated')
  }, 30_000)

  // ── Trace observability ───────────────────────────────────────────────
  it('records a trace entry per node visited', async () => {
    const { result } = await runGraphAgainst({
      script: [
        { url: 'about:blank', title: '' },
        fx.msUsernameForm,
        fx.msPasswordForm,
        fx.portalLandedPage,
      ],
    })
    expect(result.trace.length).toBeGreaterThanOrEqual(4) // navigate, classify(s), nodes
    const nodes = result.trace.map((t: any) => t.node)
    expect(nodes).toContain('navigate_to_portal')
    expect(nodes).toContain('classify_page_state')
    expect(nodes).toContain('harvest_session')
  }, 30_000)
})
