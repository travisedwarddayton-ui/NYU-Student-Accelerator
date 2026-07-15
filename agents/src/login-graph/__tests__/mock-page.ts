/**
 * Mock Puppeteer Page for LoginGraph tests.
 *
 * Pages in real life expose: url(), title(), evaluate(), $, type, click,
 * focus, cookies(), goto(), keyboard, waitForSelector, isClosed.
 *
 * For classifier-driven tests we only need url/title/evaluate. For node
 * tests we add stubs for the action methods so they record the calls
 * without doing anything.
 *
 * A test can supply a SCRIPT — an array of snapshots that the page advances
 * through each time a "navigation-like" action runs (goto, click, type-then-
 * submit). This lets us model a real login flow as a sequence of page states
 * without spinning up Chromium.
 */
import { vi, type Mock } from 'vitest'

export interface PageSnapshot {
  url: string
  title: string
  /** Visible body text — used by body.innerText matchers. */
  bodyText?: string
  /**
   * Selectors that should exist + be "visible". Used by classifyPageState's
   * `has()` checks. Examples: 'input[name="loginfmt"]', '#i0116', '#KmsiCheckboxField'.
   */
  presentSelectors?: string[]
  /** Optional document.readyState. Defaults to 'complete'. */
  readyState?: 'loading' | 'interactive' | 'complete'
  /** Optional outer HTML override (KMSI detection uses outerHTML regex). */
  outerHtml?: string
}

export interface MockPage {
  // Real-Page-shape methods
  url: () => string
  title: () => Promise<string>
  evaluate: Mock<(fn: any, ...args: any[]) => Promise<any>>
  goto: Mock<(url: string, opts?: any) => Promise<void>>
  $: Mock<(sel: string) => Promise<any>>
  $$: Mock<(sel: string) => Promise<any[]>>
  type: Mock<(sel: string, value: string, opts?: any) => Promise<void>>
  focus: Mock<(sel: string) => Promise<void>>
  click: Mock<(sel: string) => Promise<void>>
  waitForSelector: Mock<(sel: string, opts?: any) => Promise<any>>
  waitForNavigation: Mock<(opts?: any) => Promise<any>>
  cookies: Mock<() => Promise<any[]>>
  isClosed: Mock<() => boolean>
  close: Mock<() => Promise<void>>
  screenshot: Mock<() => Promise<void>>
  keyboard: { press: Mock<(k: string) => Promise<void>> }

  // Test instrumentation
  _advance: () => void
  _setSnapshot: (snap: PageSnapshot) => void
  _calls: { type: Array<{ sel: string; value: string }>; click: string[]; goto: string[] }
}

export function makeMockPage(initial: PageSnapshot | PageSnapshot[]): MockPage {
  const script: PageSnapshot[] = Array.isArray(initial) ? [...initial] : [initial]
  let idx = 0
  let current: PageSnapshot = script[0] ?? { url: 'about:blank', title: '' }
  let closed = false

  const calls: MockPage['_calls'] = { type: [], click: [], goto: [] }

  const setSnapshot = (snap: PageSnapshot): void => {
    current = { readyState: 'complete', ...snap }
  }

  const advance = (): void => {
    if (idx + 1 < script.length) {
      idx += 1
      current = { readyState: 'complete', ...script[idx] }
    }
  }

  /**
   * Mimic the page.evaluate() contract for the classifier's probe blob.
   * The classifier's evaluate body inspects DOM via document.querySelector,
   * document.body.innerText, document.documentElement.outerHTML, performance
   * timing, and document.readyState. We synthesise the response object the
   * classifier expects without running any DOM code.
   */
  const evaluate = vi.fn(async (fn: any) => {
    const src = fn.toString()
    const has = (sel: string): boolean => (current.presentSelectors ?? []).includes(sel)
    const body = (current.bodyText ?? '').toLowerCase().slice(0, 3000)

    // Path 1: the classifier's structural probe (the big object literal).
    if (src.includes('hasMsLoginfmt') || src.includes('hasOktaIdent')) {
      return {
        hasMsLoginfmt:   has('input[name="loginfmt"]') || has('#i0116'),
        hasMsPasswd:     has('input[name="passwd"]')   || has('#i0118'),
        hasMsKmsi:       has('#KmsiCheckboxField')     ||
                         /idsibutton9.*value=.yes/i.test(current.outerHtml ?? ''),
        hasOktaIdent:    has('input[name="identifier"]'),
        hasOktaPasscode: has('input[name="credentials.passcode"]') || has('input[name="password"][type="password"]'),
        hasGenericUser:  has('input[type="email"]') || has('input[type="text"][name*="user" i]') || has('input[name="username"]'),
        hasGenericPwd:   has('input[type="password"]'),
        body,
        readyState: current.readyState ?? 'complete',
        lastNavTs: 0,
      }
    }

    // Path 2: body.innerText slice — used by classifyMfa and clear-field helpers.
    if (src.includes('document.body?.innerText') || src.includes('document.body.innerText')) {
      return body
    }

    // Path 3: clear-field helpers (return undefined / no-op).
    if (src.includes('el.value =') || src.includes('querySelector<HTMLInputElement>')) {
      return undefined
    }

    // Path 4: hasCodeInput probe in classifyMfa.
    if (src.includes('passCode') || src.includes('one-time-code')) {
      return body.includes('enter the code') || body.includes('one-time-code')
    }

    // Default: undefined. Tests that need other paths should extend.
    return undefined
  })

  const dollar = vi.fn(async (sel: string) => {
    if ((current.presentSelectors ?? []).includes(sel) ||
        (current.presentSelectors ?? []).some(s => sel.includes(s)) ||
        // common selector OR-list matching
        sel.split(',').some(p => (current.presentSelectors ?? []).includes(p.trim()))) {
      return {
        async click() { /* no-op */ },
        async type(_v: string) { /* no-op */ },
      }
    }
    return null
  })

  return {
    url:   () => current.url,
    title: async () => current.title,
    evaluate,
    goto: vi.fn(async (u: string) => {
      calls.goto.push(u)
      // Goto means we move to the next snapshot in the script (if present).
      advance()
    }),
    $:    dollar,
    $$:   vi.fn(async () => []),
    type: vi.fn(async (sel: string, value: string) => { calls.type.push({ sel, value }) }),
    focus: vi.fn(async () => {}),
    click: vi.fn(async (sel: string) => {
      calls.click.push(sel)
      // Click is a navigation-like action — advance to the next snapshot.
      advance()
    }),
    waitForSelector: vi.fn(async () => ({})),
    waitForNavigation: vi.fn(async () => ({})),
    cookies: vi.fn(async () => ([
      { name: 'session', value: 'abc', domain: '.example.edu', path: '/' },
    ])),
    isClosed: vi.fn(() => closed),
    close: vi.fn(async () => { closed = true }),
    screenshot: vi.fn(async () => {}),
    keyboard: { press: vi.fn(async () => { advance() }) },

    _advance: advance,
    _setSnapshot: setSnapshot,
    _calls: calls,
  } satisfies MockPage
}
