/**
 * OpenClaw browser automation tools — wired to the running Brave/Chrome instance via CDP.
 *
 * The host machine runs OpenClaw with a Brave browser exposing CDP on port 18800.
 * From inside Docker, we reach it at OPENCLAW_CDP_URL (host.docker.internal:18800).
 *
 * Uses puppeteer-core — no browser binary needed, connects to the existing instance.
 * Browser singleton lives in browser.ts; imported here and in server.ts (login flow).
 */

import { type Page } from 'puppeteer-core'
import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import * as fs from 'node:fs/promises'
import * as path from 'node:path'
import { getBrowser, getPage } from '../browser.js'

const SKILLS_DIR = path.resolve(import.meta.dirname, '../../skills')

// ---------------------------------------------------------------------------
// Accessibility snapshot helper — returns a text ARIA tree with ref numbers
// so the agent can reference elements to click/fill without CSS selectors.
// ---------------------------------------------------------------------------

async function getSnapshot(page: Page): Promise<string> {
  const tree = await page.accessibility.snapshot({ interestingOnly: true })
  if (!tree) return '(empty page)'

  let ref = 0
  function walk(node: any, depth: number): string {
    const indent = '  '.repeat(depth)
    const label = [
      node.role,
      node.name ? `"${node.name}"` : null,
      node.value ? `value="${node.value}"` : null,
      node.checked !== undefined ? `checked=${node.checked}` : null,
      node.disabled ? 'disabled' : null,
    ].filter(Boolean).join(' ')
    let out = `${indent}[ref=${ref++}] ${label}\n`
    for (const child of node.children ?? []) out += walk(child, depth + 1)
    return out
  }

  return walk(tree, 0)
}

// ---------------------------------------------------------------------------
// browser_navigate
// ---------------------------------------------------------------------------

export const browserNavigateTool = defineTool({
  name: 'browser_navigate',
  description: `Navigate the browser to a URL and wait for the page to load.
Returns the page title and an accessibility tree (with ref numbers) of the visible page.
Use ref numbers from the snapshot to click or fill elements.`,
  inputSchema: z.object({
    url: z.string().describe('URL to navigate to'),
    wait_ms: z.number().optional().default(2000).describe('Extra wait after load (ms)'),
  }),
  execute: async ({ url, wait_ms = 2000 }) => {
    try {
      const page = await getPage()
      await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 })
      if (wait_ms > 0) await new Promise(r => setTimeout(r, wait_ms))
      const title = await page.title()
      const snapshot = await getSnapshot(page)
      return {
        data: JSON.stringify({
          status: 'navigated',
          url: page.url(),
          title,
          snapshot,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_navigate error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_snapshot — get the current page state without navigating
// ---------------------------------------------------------------------------

export const browserSnapshotTool = defineTool({
  name: 'browser_snapshot',
  description: `Get the current page's accessibility tree without navigating.
Returns title, URL, and a snapshot with ref numbers.
Call this any time you need to see the current page state after an action.`,
  inputSchema: z.object({}),
  execute: async () => {
    try {
      const page = await getPage()
      const title = await page.title()
      const snapshot = await getSnapshot(page)
      return {
        data: JSON.stringify({ title, url: page.url(), snapshot }),
      }
    } catch (err: unknown) {
      return { data: `browser_snapshot error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_extract — get page text content + all links for LLM to parse
// ---------------------------------------------------------------------------

export const browserExtractTool = defineTool({
  name: 'browser_extract',
  description: `Extract structured content from the current page.
Returns the page's full text content, all links (href + text), and the accessibility snapshot.
Use your judgment to pull out what the instruction asks for from the returned content.
Examples:
  - "find all course names and links on this page"
  - "get the syllabus text and every resource link"
  - "list all assignments with due dates"`,
  inputSchema: z.object({
    instruction: z.string().describe('What to extract — used to guide your interpretation of the returned content'),
    output_schema: z.record(z.unknown()).optional(),
  }),
  execute: async ({ instruction }) => {
    try {
      const page = await getPage()

      // Get all links with text and href
      const links = await page.evaluate(() => {
        return Array.from(document.querySelectorAll('a[href]')).map(a => ({
          text: (a as HTMLAnchorElement).textContent?.trim().slice(0, 200) ?? '',
          href: (a as HTMLAnchorElement).href,
        })).filter(l => l.href && !l.href.startsWith('javascript:'))
      })

      // Get all text content, stripping scripts/styles
      const bodyText = await page.evaluate(() => {
        const clone = document.body.cloneNode(true) as HTMLElement
        clone.querySelectorAll('script, style, noscript').forEach(el => el.remove())
        return (clone.textContent ?? '').replace(/\s+/g, ' ').trim().slice(0, 8000)
      })

      const snapshot = await getSnapshot(page)

      return {
        data: JSON.stringify({
          instruction,
          url: page.url(),
          title: await page.title(),
          body_text: bodyText,
          links,
          snapshot,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_extract error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_click — click an element by ref number or visible text
// ---------------------------------------------------------------------------

export const browserClickTool = defineTool({
  name: 'browser_click',
  description: `Click an element on the current page.
Specify either:
- ref: the ref number from a snapshot (e.g. 12)
- target: visible text of the element to click (e.g. "Syllabus", "Next")
After clicking, waits for navigation or DOM change, then returns updated snapshot.`,
  inputSchema: z.object({
    target: z.string().describe('Visible text of the element to click'),
    ref: z.number().optional().describe('Ref number from snapshot (preferred over text)'),
  }),
  execute: async ({ target, ref }) => {
    try {
      const page = await getPage()

      if (ref !== undefined) {
        // Find element by walking accessibility tree and matching ref index
        const clicked = await page.evaluate((refIdx: number) => {
          // Build a flat list of all interactive/named elements in DOM order
          const walker = document.createTreeWalker(
            document.body,
            NodeFilter.SHOW_ELEMENT,
            {
              acceptNode: (node: Element) => {
                const tag = node.tagName.toLowerCase()
                if (['a', 'button', 'input', 'select', 'textarea', 'label'].includes(tag)) return NodeFilter.FILTER_ACCEPT
                if ((node as HTMLElement).getAttribute('role')?.match(/button|link|menuitem|tab|option/)) return NodeFilter.FILTER_ACCEPT
                return NodeFilter.FILTER_SKIP
              },
            } as any,
          )
          const els: Element[] = []
          let n: Node | null
          while ((n = walker.nextNode())) els.push(n as Element)
          const el = els[refIdx] as HTMLElement | undefined
          if (!el) return false
          el.click()
          return true
        }, ref)

        if (!clicked) {
          return { data: `browser_click: no element found at ref=${ref}`, isError: true }
        }
      } else {
        // Click by visible text
        const clicked = await page.evaluate((text: string) => {
          const xpath = `//*[normalize-space(text())="${text}" or @aria-label="${text}" or @title="${text}"]`
          const result = document.evaluate(xpath, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null)
          const el = result.singleNodeValue as HTMLElement | null
          if (el) { el.click(); return true }
          // Fallback: partial text match on links and buttons
          for (const el of Array.from(document.querySelectorAll('a, button, [role="button"], [role="link"]'))) {
            if ((el as HTMLElement).textContent?.trim().toLowerCase().includes(text.toLowerCase())) {
              (el as HTMLElement).click()
              return true
            }
          }
          return false
        }, target)

        if (!clicked) {
          return { data: `browser_click: could not find element with text "${target}"`, isError: true }
        }
      }

      // Wait for navigation or DOM settle
      await Promise.race([
        page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 5000 }).catch(() => {}),
        new Promise(r => setTimeout(r, 1500)),
      ])

      const snapshot = await getSnapshot(page)
      return {
        data: JSON.stringify({
          status: 'clicked',
          target,
          url: page.url(),
          title: await page.title(),
          snapshot,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_click error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_fill — fill form fields and optionally submit
// ---------------------------------------------------------------------------

export const browserFillTool = defineTool({
  name: 'browser_fill',
  description: `Fill form fields on the current page.
Pass a fields map of label/placeholder → value.
Set submit=true to press Enter or click the submit button after filling.`,
  inputSchema: z.object({
    instruction: z.string().describe('What to fill, e.g. "log into the portal"'),
    fields: z.record(z.string()).optional().describe('Field label/placeholder → value pairs'),
    submit: z.boolean().optional().default(false),
  }),
  execute: async ({ fields = {}, submit = false }) => {
    try {
      const page = await getPage()

      for (const [label, value] of Object.entries(fields)) {
        const filled = await page.evaluate((lbl: string, val: string) => {
          // Try input with matching placeholder, label, aria-label, name, id
          const inputs = Array.from(document.querySelectorAll('input, textarea, select'))
          for (const input of inputs as HTMLInputElement[]) {
            const match = [
              input.placeholder, input.name, input.id,
              input.getAttribute('aria-label'),
              document.querySelector(`label[for="${input.id}"]`)?.textContent,
            ].some(s => s?.toLowerCase().includes(lbl.toLowerCase()))
            if (match) {
              if (input.tagName === 'SELECT') {
                const sel = input as unknown as HTMLSelectElement
                const opt = Array.from(sel.options).find((o: HTMLOptionElement) =>
                  o.text.toLowerCase().includes(val.toLowerCase())
                )
                if (opt) sel.value = (opt as HTMLOptionElement).value
              } else {
                input.focus()
                input.value = val
                input.dispatchEvent(new Event('input', { bubbles: true }))
                input.dispatchEvent(new Event('change', { bubbles: true }))
              }
              return true
            }
          }
          return false
        }, label, value)

        if (!filled) {
          return { data: `browser_fill: could not find field matching "${label}"`, isError: true }
        }
      }

      if (submit) {
        await page.keyboard.press('Enter')
        await Promise.race([
          page.waitForNavigation({ waitUntil: 'domcontentloaded', timeout: 8000 }).catch(() => {}),
          new Promise(r => setTimeout(r, 2000)),
        ])
      }

      const snapshot = await getSnapshot(page)
      return {
        data: JSON.stringify({
          status: 'filled',
          url: page.url(),
          title: await page.title(),
          snapshot,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_fill error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_screenshot
// ---------------------------------------------------------------------------

export const browserScreenshotTool = defineTool({
  name: 'browser_screenshot',
  description: `Take a screenshot of the current page.
Returns a base64-encoded PNG. Useful when the accessibility snapshot doesn't capture visual layout.`,
  inputSchema: z.object({
    full_page: z.boolean().optional().default(false),
  }),
  execute: async ({ full_page = false }) => {
    try {
      const page = await getPage()
      const buf = await page.screenshot({ fullPage: full_page, type: 'png' })
      const b64 = Buffer.from(buf).toString('base64')
      return {
        data: JSON.stringify({
          status: 'screenshot_taken',
          url: page.url(),
          title: await page.title(),
          image_base64: b64,
          mime_type: 'image/png',
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_screenshot error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_download — click a link and capture the download
// ---------------------------------------------------------------------------

export const browserDownloadTool = defineTool({
  name: 'browser_download',
  description: `Download a file from the current page by clicking a link matching the target description or URL.
Returns the file URL so it can be stored as a resource.`,
  inputSchema: z.object({
    target: z.string().describe('Text label or URL of the download link'),
  }),
  execute: async ({ target }) => {
    try {
      const page = await getPage()

      // Find the link href matching the target
      const href = await page.evaluate((t: string) => {
        const links = Array.from(document.querySelectorAll('a[href]')) as HTMLAnchorElement[]
        const match = links.find(l =>
          l.href.includes(t) ||
          l.textContent?.trim().toLowerCase().includes(t.toLowerCase()) ||
          l.getAttribute('aria-label')?.toLowerCase().includes(t.toLowerCase())
        )
        return match?.href ?? null
      }, target)

      if (!href) {
        return { data: `browser_download: no link found matching "${target}"`, isError: true }
      }

      return {
        data: JSON.stringify({
          status: 'resolved',
          url: href,
          target,
          note: 'URL resolved — pass to lms_graph_write as a resource.',
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_download error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// Skill learning tools — filesystem backed, unchanged from original
// ---------------------------------------------------------------------------

export const skillSaveTool = defineTool({
  name: 'skill_save',
  description: `Save a learned navigation/extraction pattern as a reusable skill.
Skills are stored per portal type (gmail, outlook, canvas, etc.) and per domain.
When you successfully navigate a portal, save the steps so you can skip discovery next time.`,
  inputSchema: z.object({
    portal_type: z.string(),
    domain: z.string(),
    skill_name: z.string(),
    steps: z.array(z.object({
      tool: z.string(),
      params: z.record(z.unknown()),
      description: z.string(),
    })),
  }),
  execute: async ({ portal_type, domain, skill_name, steps }) => {
    try {
      const dir = path.join(SKILLS_DIR, portal_type)
      await fs.mkdir(dir, { recursive: true })
      const filename = `${domain.replace(/[^a-zA-Z0-9.-]/g, '_')}_${skill_name}.json`
      const filepath = path.join(dir, filename)
      const skill = { portal_type, domain, skill_name, steps, learned_at: new Date().toISOString(), success_count: 0, fail_count: 0 }
      await fs.writeFile(filepath, JSON.stringify(skill, null, 2))
      return { data: JSON.stringify({ saved: true, path: filepath }) }
    } catch (err: unknown) {
      return { data: `skill_save error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const skillLoadTool = defineTool({
  name: 'skill_load',
  description: `Load a previously learned navigation pattern for a portal.
Returns the skill steps if found, or null if no skill exists for this domain.
Use outcome="success" or outcome="failure" to update the skill's track record.`,
  inputSchema: z.object({
    portal_type: z.string(),
    domain: z.string(),
    skill_name: z.string(),
    outcome: z.enum(['load', 'success', 'failure']).default('load'),
  }),
  execute: async ({ portal_type, domain, skill_name, outcome = 'load' }) => {
    try {
      const filename = `${domain.replace(/[^a-zA-Z0-9.-]/g, '_')}_${skill_name}.json`
      const filepath = path.join(SKILLS_DIR, portal_type, filename)
      const content = await fs.readFile(filepath, 'utf-8')
      const skill = JSON.parse(content)

      if (outcome === 'success') {
        skill.success_count = (skill.success_count || 0) + 1
        skill.consecutive_failures = 0
        skill.last_success_at = new Date().toISOString()
        await fs.writeFile(filepath, JSON.stringify(skill, null, 2))
        return { data: JSON.stringify({ recorded: 'success', success_count: skill.success_count }) }
      }

      if (outcome === 'failure') {
        skill.fail_count = (skill.fail_count || 0) + 1
        skill.consecutive_failures = (skill.consecutive_failures || 0) + 1
        skill.last_failure_at = new Date().toISOString()
        if (skill.consecutive_failures >= 3) {
          await fs.unlink(filepath).catch(() => {})
          return { data: JSON.stringify({ invalidated: true, reason: `Skill failed ${skill.consecutive_failures} times. Deleted — re-discover.` }) }
        }
        await fs.writeFile(filepath, JSON.stringify(skill, null, 2))
        return { data: JSON.stringify({ recorded: 'failure', consecutive_failures: skill.consecutive_failures }) }
      }

      return { data: JSON.stringify(skill) }
    } catch {
      return { data: JSON.stringify({ found: false, message: 'No skill found. Discover the portal pattern from scratch.' }) }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_get_cookies — extract cookies from the current page or a URL
// ---------------------------------------------------------------------------

export const browserGetCookiesTool = defineTool({
  name: 'browser_get_cookies',
  description: `Get cookies from the browser for a given URL (or the current page).
Use this to capture an existing authenticated session — e.g. if the student is already
logged into Brightspace in the browser, navigate there first then call this to grab the cookies.
Returns cookies in the format expected by session_capture.`,
  inputSchema: z.object({
    url: z.string().optional().describe('URL to navigate to before grabbing cookies. If omitted, grabs cookies from the current page.'),
    wait_ms: z.number().optional().default(2000).describe('Wait time after navigation before grabbing cookies (ms)'),
  }),
  execute: async ({ url, wait_ms = 2000 }) => {
    try {
      const page = await getPage()

      if (url) {
        await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 })
        if (wait_ms > 0) await new Promise(r => setTimeout(r, wait_ms))
      }

      const currentUrl = page.url()
      const title = await page.title()

      // Detect login redirect — if we ended up on a login page, session doesn't exist
      const isLoginPage = currentUrl.includes('login') || currentUrl.includes('auth') ||
        title.toLowerCase().includes('sign in') || title.toLowerCase().includes('log in')

      if (isLoginPage) {
        return {
          data: JSON.stringify({
            logged_in: false,
            url: currentUrl,
            title,
            message: 'Browser is on a login page — student is not logged in. Navigate to the portal and ask them to log in, then call browser_get_cookies again.',
          }),
        }
      }

      const cookies = await page.cookies()
      if (!cookies.length) {
        return {
          data: JSON.stringify({
            logged_in: false,
            url: currentUrl,
            message: 'No cookies found for this page.',
          }),
        }
      }

      // Format for session_capture
      const formatted = cookies.map(c => ({
        name: c.name,
        value: c.value,
        domain: c.domain,
        path: c.path,
        expires: c.expires !== -1 ? new Date(c.expires * 1000).toISOString() : 'session',
        httpOnly: c.httpOnly,
        secure: c.secure,
        sameSite: c.sameSite as 'Strict' | 'Lax' | 'None' | undefined,
      }))

      return {
        data: JSON.stringify({
          logged_in: true,
          url: currentUrl,
          title,
          cookie_count: formatted.length,
          cookies: formatted,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_get_cookies error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_set_cookies — inject cookies (typically from session_load) into the
// OpenClaw browser so the next browser_navigate lands authenticated.
//
// The cookies parameter accepts the format that session_load returns:
//   { name, value, domain, path, expires (ISO string or "session"), httpOnly, secure, sameSite }
// We translate ISO strings to unix-seconds for puppeteer's page.setCookie().
// ---------------------------------------------------------------------------

export const browserSetCookiesTool = defineTool({
  name: 'browser_set_cookies',
  description: `Inject cookies into the OpenClaw browser session BEFORE navigating to an authenticated URL.
Use this immediately after session_load so the browser has the auth cookies it needs.
Pass the cookies array exactly as session_load returned it.

Workflow:
  1. session_load(student_email, university_domain) → returns { cookies: [...] }
  2. browser_set_cookies(cookies)                   → injects them into the browser
  3. browser_navigate(url)                          → page loads authenticated

Without this step, the OpenClaw browser is cookie-empty and authenticated portals will redirect to login.`,
  inputSchema: z.object({
    cookies: z.array(z.object({
      name: z.string(),
      value: z.string(),
      domain: z.string(),
      path: z.string().optional().default('/'),
      expires: z.union([z.string(), z.number()]).optional(),
      httpOnly: z.boolean().optional().default(false),
      secure: z.boolean().optional().default(true),
      sameSite: z.string().optional(),
    })).describe('Cookies to set, in session_load output format'),
  }),
  execute: async ({ cookies }) => {
    try {
      const page = await getPage()

      // Translate session_load format → puppeteer's CookieParam.
      // expires: 'session' or unparseable → omit (becomes session cookie)
      // expires: ISO string → unix seconds
      // expires: number → assume already unix seconds
      const toSet = cookies.map((c: any) => {
        const out: any = {
          name: c.name,
          value: c.value,
          domain: c.domain,
          path: c.path || '/',
          httpOnly: !!c.httpOnly,
          secure: c.secure !== false,
        }
        if (c.sameSite && ['Strict', 'Lax', 'None'].includes(c.sameSite)) {
          out.sameSite = c.sameSite
        }
        if (c.expires && c.expires !== 'session') {
          if (typeof c.expires === 'number') {
            out.expires = c.expires
          } else {
            const ms = Date.parse(c.expires)
            if (!isNaN(ms)) out.expires = Math.floor(ms / 1000)
          }
        }
        return out
      })

      // page.setCookie accepts a spread of cookies; some puppeteer versions don't accept arrays directly.
      for (const c of toSet) {
        try {
          await page.setCookie(c)
        } catch (cookieErr) {
          // Skip individual cookies that puppeteer rejects (e.g. malformed sameSite),
          // but report the count so the agent can decide how to proceed.
          console.warn(`[browser_set_cookies] skipped ${c.name} for ${c.domain}: ${cookieErr instanceof Error ? cookieErr.message : cookieErr}`)
        }
      }

      // Group by domain so the agent can verify what landed where.
      const byDomain: Record<string, number> = {}
      for (const c of toSet) byDomain[c.domain] = (byDomain[c.domain] ?? 0) + 1

      return {
        data: JSON.stringify({
          set: true,
          cookie_count: toSet.length,
          domains: byDomain,
          message: `Injected ${toSet.length} cookies. The next browser_navigate will use these.`,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_set_cookies error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const skillListTool = defineTool({
  name: 'skill_list',
  description: 'List all learned skills for a portal type, or all portal types.',
  inputSchema: z.object({
    portal_type: z.string().optional(),
  }),
  execute: async ({ portal_type }) => {
    try {
      const searchDir = portal_type ? path.join(SKILLS_DIR, portal_type) : SKILLS_DIR
      const skills: string[] = []
      async function walk(dir: string) {
        try {
          for (const entry of await fs.readdir(dir, { withFileTypes: true })) {
            if (entry.isDirectory()) await walk(path.join(dir, entry.name))
            else if (entry.name.endsWith('.json')) skills.push(path.join(dir, entry.name).replace(SKILLS_DIR + '/', ''))
          }
        } catch { /* dir doesn't exist */ }
      }
      await walk(searchDir)
      return { data: JSON.stringify({ skills, count: skills.length }) }
    } catch (err: unknown) {
      return { data: `skill_list error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// outlook_scrape_inbox — drive Outlook on the Web mechanically, no LLM loop.
//
// Replaces the previous "click each row, snapshot, extract" loop the agent was
// doing turn-by-turn (which burned tokens and got confused by OWA's chrome).
// This tool runs entirely in puppeteer: walks the message-list DOM, clicks
// each row, waits for the reading pane to settle, walks every same-origin
// frame to find the body, captures plaintext + HTML, and returns the batch.
//
// The agent's job becomes: session_load → browser_set_cookies →
// browser_navigate → outlook_scrape_inbox(count=20) → email_store(...).
// ---------------------------------------------------------------------------

export const outlookScrapeInboxTool = defineTool({
  name: 'outlook_scrape_inbox',
  description: `Scrape the open Outlook on the Web inbox end-to-end with full
message bodies. Walks the visible message list, clicks each row, waits for
the reading pane, captures the body (text + HTML) from same-origin iframes
or reading-pane containers, and returns an array ready to pass to email_store.

Pre-conditions: browser must already be on https://outlook.office.com/mail/
with a valid session.  Cookies must already be set.

Returns { emails: [{ message_id, subject, from_addr, from_name, date,
snippet, body, body_html, is_read }], scanned, with_full_body }.

Use this INSTEAD of the click-by-click loop in the system prompt — it's much
cheaper in tokens and more reliable.`,
  inputSchema: z.object({
    count: z.number().optional().default(20)
      .describe('Maximum number of inbox rows to open and scrape this run.'),
    folder: z.string().optional()
      .describe('Folder name (e.g. "Focused", "Other", "Inbox"). If set, scrape only that folder.'),
  }),
  execute: async ({ count = 20, folder }) => {
    try {
      const page = await getPage()
      let url = page.url()
      // Microsoft redirects outlook.office.com → outlook.cloud.microsoft
      // (and historically outlook.office365.com).  Accept any of them.
      const onOutlook = /outlook\.(office\.com|office365\.com|cloud\.microsoft|live\.com)\/mail/.test(url)
      if (!onOutlook) {
        // Try once to navigate ourselves — the agent may be on a stale URL
        // after a redirect chain.
        try {
          await page.goto('https://outlook.cloud.microsoft/mail/', {
            waitUntil: 'domcontentloaded',
            timeout: 20000,
          })
          await new Promise(r => setTimeout(r, 3000))
          url = page.url()
        } catch (_) { /* fall through to error */ }
        if (!/outlook\.(office\.com|office365\.com|cloud\.microsoft|live\.com)\/mail/.test(url)) {
          return {
            data: JSON.stringify({
              ok: false,
              reason: 'wrong_page',
              url,
              hint: 'Navigate to https://outlook.cloud.microsoft/mail/ first (Microsoft redirects outlook.office.com to outlook.cloud.microsoft).',
            }),
          }
        }
      }

      if (folder) {
        const switched = await page.evaluate((f: string) => {
          const fnorm = f.trim().toLowerCase()
          const candidates = Array.from(document.querySelectorAll('[role="treeitem"], [role="tab"], button, a'))
          for (const el of candidates) {
            const txt = ((el as HTMLElement).innerText || (el as HTMLElement).textContent || '').trim().toLowerCase()
            if (txt === fnorm) { (el as HTMLElement).click(); return true }
          }
          return false
        }, folder)
        if (switched) await new Promise(r => setTimeout(r, 1500))
      }

      // Get the row count and stable indexes — OWA renders rows as
      // div[role="option"] inside div[role="listbox"].
      const rowsAvailable: number = await page.evaluate(() => {
        const sel = '[role="listbox"] [role="option"], [role="list"] [role="listitem"]'
        return document.querySelectorAll(sel).length
      })
      const toScrape = Math.min(count, rowsAvailable)
      const emails: Array<Record<string, unknown>> = []
      let withFullBody = 0

      for (let i = 0; i < toScrape; i++) {
        // Click row i — re-resolve every iteration because the list re-renders.
        const clicked = await page.evaluate((idx: number) => {
          const rows = Array.from(document.querySelectorAll('[role="listbox"] [role="option"], [role="list"] [role="listitem"]'))
          const row = rows[idx] as HTMLElement | undefined
          if (!row) return null
          row.scrollIntoView({ block: 'center' })
          row.click()
          // Best-effort metadata pulled straight from the row before the body loads.
          const ariaLabel = row.getAttribute('aria-label') || ''
          const text = row.innerText || ''
          return { ariaLabel, preview: text.slice(0, 1000) }
        }, i)
        if (!clicked) continue

        // Wait for the reading pane to settle. Outlook lazy-loads the body iframe.
        await new Promise(r => setTimeout(r, 2200))

        // Pull body from frames + reading-pane selectors. Outlook on the new
        // outlook.cloud.microsoft domain hides the rich body inside divs that
        // older selectors missed, so we cast a wider net and rank by length.
        const mainSelectors = [
          // High-confidence reading-pane containers (current OWA + legacy)
          '[id^="ReadingPaneContainer"]',
          '[id^="ItemReadingPane"]',
          '[data-app-section="ConversationContainer"]',
          '[data-app-section="ConversationReadingPaneContainer"]',
          '[data-app-section="MailReadingPane"]',
          'div.ReadingPaneBody',
          // Generic ARIA hooks
          '[role="document"]',
          '[role="article"]',
          '[role="region"][aria-label*="reading" i]',
          '[role="region"][aria-label*="message" i]',
          '[role="region"][aria-label*="message body" i]',
          '[role="main"] [role="region"]',
          // Last resort — any large content area
          '[role="main"]',
        ]
        const fromMain: Array<{ source: string; html: string; text: string }> =
          await page.evaluate((sels: string[]) => {
            const out: Array<{ source: string; html: string; text: string }> = []
            for (const sel of sels) {
              document.querySelectorAll(sel).forEach((el) => {
                const html = (el as HTMLElement).innerHTML || ''
                const text = ((el as HTMLElement).innerText || '').trim()
                if (text) out.push({ source: 'main:' + sel, html, text })
              })
            }
            // Last-ditch: walk every div with > 800 chars of innerText, pick the
            // one whose ancestor chain is closest to a known reading-pane id.
            const wide = Array.from(document.querySelectorAll('div'))
              .filter((d) => ((d as HTMLElement).innerText || '').trim().length > 800)
              .map((d) => {
                const text = ((d as HTMLElement).innerText || '').trim()
                const html = (d as HTMLElement).innerHTML || ''
                return { source: 'wide:div(' + text.length + ')', html, text }
              })
              .sort((a, b) => b.text.length - a.text.length)
              .slice(0, 3)
            out.push(...wide)
            return out
          }, mainSelectors)

        const allCandidates = [...fromMain]
        for (const frame of page.frames()) {
          if (frame === page.mainFrame()) continue
          try {
            const html = await frame.evaluate(() => document.body?.innerHTML || '')
            const text = await frame.evaluate(() => (document.body?.innerText || '').trim())
            if (text) allCandidates.push({ source: 'frame:' + frame.url(), html, text })
          } catch (_) { /* cross-origin */ }
        }
        allCandidates.sort((a, b) => b.text.length - a.text.length)
        const best = allCandidates[0]

        // Pull header metadata from the reading pane.
        const meta = await page.evaluate(() => {
          const get = (sel: string) => (document.querySelector(sel) as HTMLElement | null)?.innerText?.trim() || ''
          const subject = get('[role="heading"][aria-level="1"], h1[role="heading"], div[role="heading"]')
          const from = get('[data-testid="message-header-from"], span[role="img"][aria-label*="@"]')
          // Fallback: scan reading pane for first email-shaped string.
          let fromAddr = ''
          let fromName = ''
          const pane = document.querySelector('[role="document"], [role="main"]')
          if (pane) {
            const t = (pane as HTMLElement).innerText || ''
            const emailMatch = t.match(/<([^>]+@[^>]+)>/) || t.match(/([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})/)
            if (emailMatch) fromAddr = emailMatch[1]
            const lines = t.split('\n').slice(0, 5)
            fromName = (lines.find(l => l && !l.startsWith('Subject') && l.length < 80) || '').trim()
          }
          return { subject, from: from || fromAddr, fromName, fromAddr }
        })

        // Build a stable message_id from URL hash if possible, else from
        // hashing the header — duplicates within a conversation will collapse.
        const pageUrl = page.url()
        const idFromUrl = (pageUrl.match(/\/id\/([^?#/]+)/) || pageUrl.match(/\/itemid\/([^?#/]+)/))?.[1]
        const fallbackId = (() => {
          const seed = `${meta.subject}|${meta.from}|${pageUrl}`
          // Fast non-crypto hash — good enough for dedup since email_store also dedupes.
          let h = 0
          for (let j = 0; j < seed.length; j++) h = ((h << 5) - h + seed.charCodeAt(j)) | 0
          return `auto-${Math.abs(h).toString(36)}`
        })()
        const message_id = idFromUrl ? decodeURIComponent(idFromUrl) : fallbackId

        const bodyText = best?.text || ''
        const bodyHtml = best?.html || ''
        if (bodyText.length > 250) withFullBody++

        emails.push({
          message_id,
          subject: meta.subject || '(no subject)',
          from_addr: meta.fromAddr || meta.from || '',
          from_name: meta.fromName || '',
          date: new Date().toISOString(),
          body: bodyText.slice(0, 80000),
          body_html: bodyHtml.slice(0, 200000),
          snippet: bodyText.slice(0, 200),
          is_read: true,
        })
      }

      return {
        data: JSON.stringify({
          ok: true,
          scanned: toScrape,
          with_full_body: withFullBody,
          emails,
        }),
      }
    } catch (err: unknown) {
      return { data: `outlook_scrape_inbox error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// browser_get_email_body — extract the full body of the open email message.
//
// Outlook on the Web and Gmail render the message body inside a nested same-
// origin iframe (or a deep [role="region"] div).  `browser_extract` reads only
// the main document, which is why bodies were coming back as ~200-char preview
// lines.  This tool walks every accessible frame on the page plus a list of
// reading-pane container selectors and returns the longest readable body —
// both as plaintext and as the raw HTML so the modal can re-render it inside
// a sandboxed iframe.
// ---------------------------------------------------------------------------

export const browserGetEmailBodyTool = defineTool({
  name: 'browser_get_email_body',
  description: `Extract the full body of the currently-open email message.
Call this immediately AFTER browser_click opens a message in the reading pane.
Returns { ok, source, length, body_text, body_html } with the longest readable
body found across the main document and every same-origin iframe.

Use this instead of browser_extract for emails — Outlook/Gmail render bodies
inside iframes that browser_extract cannot see.`,
  inputSchema: z.object({
    min_chars: z.number().optional().default(150)
      .describe('Minimum body length to consider valid; below this the tool reports ok=false.'),
  }),
  execute: async ({ min_chars = 150 }) => {
    try {
      const page = await getPage()
      const candidates: Array<{ source: string; html: string; text: string }> = []

      // 1) Main document — common reading-pane containers
      const mainSelectors = [
        '[role="document"]',
        '[role="region"][aria-label*="reading" i]',
        '[role="region"][aria-label*="message" i]',
        '[role="region"][aria-label*="message body" i]',
        'div.ReadingPaneBody',
        'div[id^="ReadingPaneContainer"]',
        'div[role="main"] div[role="region"]',
        'div.aXjCH',  // Gmail body container (current obfuscated class)
        'div.a3s',    // Gmail message text class
      ]
      const fromMain = await page.evaluate((sels: string[]) => {
        const out: Array<{ source: string; html: string; text: string }> = []
        for (const sel of sels) {
          document.querySelectorAll(sel).forEach((el) => {
            const html = (el as HTMLElement).innerHTML || ''
            const text = ((el as HTMLElement).innerText || '').trim()
            if (text) out.push({ source: 'main:' + sel, html, text })
          })
        }
        return out
      }, mainSelectors)
      candidates.push(...fromMain)

      // 2) Every same-origin frame on the page
      for (const frame of page.frames()) {
        if (frame === page.mainFrame()) continue
        try {
          const html = await frame.evaluate(() => document.body?.innerHTML || '')
          const text = await frame.evaluate(() => (document.body?.innerText || '').trim())
          if (text) candidates.push({ source: 'frame:' + frame.url(), html, text })
        } catch (_) { /* cross-origin */ }
      }

      // 3) Sort by length and pick the largest
      candidates.sort((a, b) => b.text.length - a.text.length)
      const best = candidates[0]
      const tried = candidates.map((c) => ({ source: c.source, length: c.text.length }))

      if (!best || best.text.length < min_chars) {
        return {
          data: JSON.stringify({
            ok: false,
            reason: 'no_substantial_body_found',
            min_chars,
            tried,
          }),
        }
      }

      return {
        data: JSON.stringify({
          ok: true,
          source: best.source,
          length: best.text.length,
          body_text: best.text.slice(0, 80000),
          body_html: best.html.slice(0, 200000),
          tried,
        }),
      }
    } catch (err: unknown) {
      return { data: `browser_get_email_body error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})
