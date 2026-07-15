/**
 * Direct Falkor + fetch wrapper for the CourseAgent LangGraph.
 *
 * Bypasses lmsApiFetchTool because that tool reads PortalSession via
 * getNeo4jDriver() — which points at the deprecated bolt://neo4j hostname
 * (Travis migrated to FalkorDB; the agents tool layer hasn't been updated).
 *
 * Reads the student's :PortalSession from FalkorDB through the same
 * graphFor primitive that student-persistence.ts uses to *write* the
 * session, so the read/write paths use one driver and one URL.
 *
 * Also handles D2L PagingInfo.Bookmark, Canvas Link rel="next", and
 * Blackboard paging.nextPage transparently.
 */

import { getStudentGraph } from '../tools/neo4j.js'
import { graphWrite as toolGraphWrite } from './_persist.js'

export class SessionExpiredError extends Error {
  constructor() { super('session_expired') }
}
export class NoSessionError extends Error {
  constructor() { super('no_session') }
}

interface SessionAuth {
  cookies: Array<{ name: string; value: string; domain?: string }>
  portal_url: string
  university_domain: string
}

/** Read the active :PortalSession for (student_email, university_domain)
 *  from the student's Falkor graph. Returns null if none exists. */
async function getSessionAuth(student_email: string, university_domain: string): Promise<SessionAuth | null> {
  const graph = await getStudentGraph(student_email)
  const result = await graph.query(
    `MATCH (ps:PortalSession {student_email: $email, university_domain: $domain})
     WHERE ps.status = 'active'
     RETURN ps.cookies_json AS cj, ps.portal_url AS purl
     ORDER BY ps.captured_at DESC LIMIT 1`,
    { params: { email: student_email, domain: university_domain } },
  )
  const rows = result.data ?? []
  if (rows.length === 0) return null
  const row = rows[0] as { cj?: string; purl?: string }
  if (!row.cj) return null
  try {
    const cookies = JSON.parse(row.cj)
    if (!Array.isArray(cookies) || cookies.length === 0) return null
    return { cookies, portal_url: row.purl ?? '', university_domain }
  } catch {
    return null
  }
}

function buildCookieHeader(cookies: SessionAuth['cookies']): string {
  return cookies.map(c => `${c.name}=${c.value}`).join('; ')
}

interface FetchArgs {
  student_email: string
  university_domain: string
  portal_base_url: string
  path: string
  max_pages?: number
}

/** Authenticated fetch with pagination. Throws SessionExpiredError on
 *  redirect-to-login, NoSessionError when no :PortalSession exists. */
export async function apiFetch(args: FetchArgs): Promise<unknown> {
  // PortalSession is keyed on the LMS hostname (e.g. brightspace.nyu.edu),
  // not the student's email domain (nyu.edu). Extract from portal_base_url.
  const portalHost: string = new URL(args.portal_base_url).hostname
  const auth = await getSessionAuth(args.student_email, portalHost)
  if (!auth) throw new NoSessionError()

  const headers: Record<string, string> = {
    'Accept': 'application/json',
    'X-Requested-With': 'XMLHttpRequest',
    'Cookie': buildCookieHeader(auth.cookies),
  }

  const maxPages = args.max_pages ?? 20
  const allItems: unknown[] = []
  let currentUrl: string | null = `${args.portal_base_url.replace(/\/$/, '')}${args.path}`
  let pages = 0
  let lastJson: unknown = null

  while (currentUrl && pages < maxPages) {
    const resp: Response = await fetch(currentUrl, { headers, redirect: 'manual' })
    pages++

    if (resp.status === 301 || resp.status === 302) {
      const loc: string = resp.headers.get('location') || ''
      if (loc.includes('login') || loc.includes('auth') || loc.includes('sso')) {
        throw new SessionExpiredError()
      }
      // Otherwise follow the redirect once
      currentUrl = loc.startsWith('http') ? loc : `${args.portal_base_url.replace(/\/$/, '')}${loc}`
      continue
    }

    if (resp.status === 401 || resp.status === 403) {
      throw new SessionExpiredError()
    }

    if (!resp.ok) {
      const text = await resp.text().catch(() => '')
      throw new Error(`HTTP ${resp.status}: ${text.slice(0, 300)}`)
    }

    const ct = resp.headers.get('content-type') || ''
    if (!ct.includes('application/json')) {
      const text = await resp.text()
      if (text.toLowerCase().includes('sign in') || text.toLowerCase().includes('login')) {
        throw new SessionExpiredError()
      }
      throw new Error(`Non-JSON response (content-type=${ct}): ${text.slice(0, 200)}`)
    }

    const json: unknown = await resp.json()
    lastJson = json

    if (Array.isArray(json)) {
      allItems.push(...json)
    } else if (typeof json === 'object' && json !== null) {
      const obj = json as Record<string, unknown>

      // D2L Brightspace: {Items: [...], PagingInfo: {Bookmark, HasMoreItems}}
      if (Array.isArray(obj.Items)) {
        allItems.push(...(obj.Items as unknown[]))
        const pi = obj.PagingInfo as { Bookmark?: string; HasMoreItems?: boolean } | undefined
        if (pi?.HasMoreItems && pi.Bookmark) {
          const sep: string = currentUrl.includes('?') ? '&' : '?'
          currentUrl = `${currentUrl.split('?')[0]}?${currentUrl.split('?')[1]?.replace(/&?bookmark=[^&]*/, '') ?? ''}${sep}bookmark=${encodeURIComponent(pi.Bookmark)}`.replace('??', '?')
          continue
        }
        break
      }

      // Blackboard: {results: [...], paging: {nextPage}}
      if (Array.isArray(obj.results)) {
        allItems.push(...(obj.results as unknown[]))
        const paging = obj.paging as { nextPage?: string } | undefined
        if (paging?.nextPage) {
          currentUrl = paging.nextPage.startsWith('http')
            ? paging.nextPage
            : `${args.portal_base_url.replace(/\/$/, '')}${paging.nextPage}`
          continue
        }
        break
      }

      // Canvas: array body + Link header
      // (handled above by Array.isArray(json))

      // Single-object response — return it directly, no aggregation
      return json
    }

    // Canvas Link header pagination
    const link = resp.headers.get('link')
    if (link) {
      const next = /<([^>]+)>;\s*rel="next"/.exec(link)?.[1] ?? null
      if (next) { currentUrl = next; continue }
    }

    break
  }

  // If we accumulated array-style items, return the flat list.
  // Otherwise return the last single-object response.
  return allItems.length > 0 ? allItems : lastJson
}

// Re-export the persistence helper so nodes.ts can keep its import path stable.
export { toolGraphWrite as graphWrite }
