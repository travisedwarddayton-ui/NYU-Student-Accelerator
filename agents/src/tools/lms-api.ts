/**
 * LMS API tools — authenticated REST API access for Canvas, Blackboard, Moodle, D2L, Schoology.
 *
 * Strategy: API-first, browser fallback.
 * Every major LMS exposes a REST API. Session cookies captured at login work as auth.
 * This is 10x faster and 100% more reliable than browser scraping.
 *
 * Platform API bases:
 *   Canvas:      /api/v1/       (paginated via Link header, per_page=100)
 *   Blackboard:  /learn/api/public/v1/  (paginated via paging.nextPage)
 *   Moodle:      /webservice/rest/server.php  (token-based, wsfunction param)
 *   D2L:         /d2l/api/lp/{ver}/  (paginated via PagingInfo.Bookmark)
 *   Schoology:   /v1/  (paginated via total/links)
 */

import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { getNeo4jDriver } from './neo4j.js'

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

interface SessionAuth {
  type: 'bearer' | 'cookie'
  value: string
  portal_url?: string
}

async function getSessionAuth(student_email: string, university_domain: string): Promise<SessionAuth | null> {
  const driver = getNeo4jDriver()
  const s = driver.session()
  let rec: any = null
  try {
    const result = await s.run(
      `MATCH (ps:PortalSession {student_email: $email, university_domain: $domain, status: 'active'})
       RETURN ps ORDER BY ps.token_type DESC LIMIT 1`,
      { email: student_email, domain: university_domain },
    )
    rec = result.records[0]?.get('ps')?.properties ?? null
  } finally { await s.close() }

  if (!rec) return null

  // Prefer Bearer token
  if (rec.token_type === 'bearer' && rec.access_token) {
    return { type: 'bearer', value: rec.access_token, portal_url: rec.portal_url }
  }

  // Fall back to session cookies
  const cookies: { name: string; value: string }[] = rec.cookies_json ? JSON.parse(rec.cookies_json) : []
  if (!cookies.length) return null
  const cookieStr = cookies.map((c) => `${c.name}=${c.value}`).join('; ')
  if (cookieStr.includes('stub_')) return null
  return { type: 'cookie', value: cookieStr, portal_url: rec.portal_url }
}

function parseLinkNext(linkHeader: string | null): string | null {
  if (!linkHeader) return null
  // Link: <https://canvas.edu/api/v1/courses?page=2>; rel="next"
  const match = linkHeader.match(/<([^>]+)>;\s*rel="next"/)
  return match ? match[1] : null
}

// ---------------------------------------------------------------------------
// lms_api_fetch — the main workhorse
// ---------------------------------------------------------------------------

export const lmsApiFetchTool = defineTool({
  name: 'lms_api_fetch',
  description: `Make authenticated REST API calls to the student's LMS using stored session cookies.
This is the PRIMARY way to get LMS data — far more reliable than browser scraping.

Supports Canvas, Blackboard, Moodle, D2L/Brightspace, and Schoology.

## Canvas API examples:
- List courses:          GET /api/v1/courses?enrollment_state=active&per_page=100
- List modules:          GET /api/v1/courses/{id}/modules?include[]=items&per_page=100
- List assignments:      GET /api/v1/courses/{id}/assignments?per_page=100&include[]=submission
- List files:            GET /api/v1/courses/{id}/files?per_page=100
- List pages:            GET /api/v1/courses/{id}/pages?per_page=100
- List announcements:    GET /api/v1/courses/{id}/discussion_topics?only_announcements=true&per_page=100
- List discussions:      GET /api/v1/courses/{id}/discussion_topics?per_page=100
- Get assignment:        GET /api/v1/courses/{id}/assignments/{assignment_id}
- Get file content:      GET /api/v1/files/{file_id}
- Module items:          GET /api/v1/courses/{id}/modules/{module_id}/items?per_page=100&include[]=content_details
- Syllabus:              GET /api/v1/courses/{id}?include[]=syllabus_body
- Quiz questions:        GET /api/v1/courses/{id}/quizzes/{quiz_id}/questions?per_page=100

## Blackboard API examples:
- List courses:          GET /learn/api/public/v1/courses?limit=200
- Course memberships:    GET /learn/api/public/v1/users/me/courses?limit=200
- List content:          GET /learn/api/public/v1/courses/{courseId}/contents?recursive=true
- Announcements:         GET /learn/api/public/v1/courses/{courseId}/announcements
- Assignments:           GET /learn/api/public/v1/courses/{courseId}/gradebook/columns?limit=200

## D2L Brightspace API examples (version 1.45+):
- My enrollments:        GET /d2l/api/lp/1.45/enrollments/myenrollments/
- Course modules:        GET /d2l/api/le/1.53/{orgUnitId}/content/toc
- Get topics:            GET /d2l/api/le/1.53/{orgUnitId}/content/modules/{moduleId}/structure/
- Assignments:           GET /d2l/api/le/1.53/{orgUnitId}/dropbox/folders/

## Moodle Web Services (requires token from wstoken cookie or login):
- Get courses:           GET /webservice/rest/server.php?wsfunction=core_enrol_get_users_courses&wstoken=TOKEN&userid=ME
- Get course content:    GET /webservice/rest/server.php?wsfunction=core_course_get_contents&wstoken=TOKEN&courseid=ID

Set follow_pagination=true to automatically follow all pages and return merged results.
Always use per_page=100 (Canvas) or limit=200 (Blackboard) to minimize API calls.`,

  inputSchema: z.object({
    student_email: z.string(),
    university_domain: z.string().describe('e.g. nyu.edu, heritage.edu'),
    portal_base_url: z.string().describe('Base URL of the LMS, e.g. https://canvas.nyu.edu'),
    path: z.string().describe('API path, e.g. /api/v1/courses?enrollment_state=active&per_page=100'),
    method: z.enum(['GET', 'POST', 'PUT']).default('GET'),
    body: z.record(z.unknown()).optional().describe('JSON body for POST/PUT'),
    follow_pagination: z.boolean().default(true).describe('Follow Link/paging headers to get all pages'),
    max_pages: z.number().default(20).describe('Safety cap on pagination'),
  }),

  execute: async ({ student_email, university_domain, portal_base_url, path, method = 'GET', body, follow_pagination = true, max_pages = 20 }) => {
    try {
      const auth = await getSessionAuth(student_email, university_domain)
      if (!auth) {
        return {
          data: JSON.stringify({
            error: 'No active Brightspace session found. Student must log in via the Brightspace panel.',
            status: 'no_session',
            action: 'Prompt the student to connect their Brightspace account from the Brightspace panel.',
          }),
          isError: true,
        }
      }

      const headers: Record<string, string> = {
        'Accept': 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
      }
      if (auth.type === 'bearer') {
        headers['Authorization'] = `Bearer ${auth.value}`
      } else {
        headers['Cookie'] = auth.value
      }
      if (body) headers['Content-Type'] = 'application/json'

      const allData: unknown[] = []
      let currentUrl = `${portal_base_url.replace(/\/$/, '')}${path}`
      let pages = 0

      while (currentUrl && pages < max_pages) {
        const resp = await fetch(currentUrl, {
          method,
          headers,
          body: body ? JSON.stringify(body) : undefined,
          redirect: 'manual', // catch login redirects
        })

        pages++

        // Login redirect = session expired
        if (resp.status === 302 || resp.status === 301) {
          const location = resp.headers.get('location') || ''
          if (location.includes('login') || location.includes('auth')) {
            return {
              data: JSON.stringify({
                error: 'Session expired — portal redirected to login.',
                status: 'session_expired',
                action: 'Call session_invalidate, then tell student to re-login.',
              }),
              isError: true,
            }
          }
        }

        if (resp.status === 401 || resp.status === 403) {
          return {
            data: JSON.stringify({
              error: `Auth failed: HTTP ${resp.status}`,
              status: 'auth_failed',
              action: 'Call session_invalidate, then tell student to re-login.',
            }),
            isError: true,
          }
        }

        if (!resp.ok && resp.status !== 200) {
          const text = await resp.text().catch(() => '')
          return {
            data: JSON.stringify({ error: `HTTP ${resp.status}`, body: text.slice(0, 500) }),
            isError: true,
          }
        }

        const contentType = resp.headers.get('content-type') || ''
        if (!contentType.includes('application/json')) {
          // Might be HTML login page
          const text = await resp.text()
          if (text.includes('login') || text.includes('sign in') || text.includes('password')) {
            return {
              data: JSON.stringify({
                error: 'Got HTML login page instead of JSON. Session likely expired.',
                status: 'session_expired',
              }),
              isError: true,
            }
          }
          return { data: JSON.stringify({ html_content: text.slice(0, 2000) }) }
        }

        const json = await resp.json()

        if (Array.isArray(json)) {
          allData.push(...json)
        } else {
          // Non-array response (single object) — return directly
          if (!follow_pagination) {
            return { data: JSON.stringify(json) }
          }
          // Check for nested arrays (Blackboard paging, D2L)
          allData.push(json)
        }

        if (!follow_pagination) break

        // Canvas: Link header pagination
        const linkHeader = resp.headers.get('link')
        const nextFromLink = parseLinkNext(linkHeader)
        if (nextFromLink) {
          currentUrl = nextFromLink
          continue
        }

        // Blackboard: paging.nextPage
        if (typeof json === 'object' && json !== null && 'paging' in json) {
          const paging = (json as { paging?: { nextPage?: string } }).paging
          if (paging?.nextPage) {
            currentUrl = `${portal_base_url.replace(/\/$/, '')}${paging.nextPage}`
            continue
          }
        }

        // D2L: PagingInfo.Bookmark
        if (typeof json === 'object' && json !== null && 'PagingInfo' in json) {
          const info = (json as { PagingInfo?: { Bookmark?: string; HasMoreItems?: boolean } }).PagingInfo
          if (info?.HasMoreItems && info.Bookmark) {
            const sep = currentUrl.includes('?') ? '&' : '?'
            currentUrl = `${currentUrl}${sep}bookmark=${encodeURIComponent(info.Bookmark)}`
            continue
          }
        }

        break // no more pages
      }

      return {
        data: JSON.stringify({
          items: allData,
          count: allData.length,
          pages_fetched: pages,
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `lms_api_fetch error: ${msg}`, isError: true }
    }
  },
})

// ---------------------------------------------------------------------------
// lms_detect — identify which LMS platform is running and its API base URL
// ---------------------------------------------------------------------------

export const lmsDetectTool = defineTool({
  name: 'lms_detect',
  description: `Detect which LMS platform a portal URL is running and return its API configuration.

Given a base URL, probes common LMS fingerprints to identify the platform.
Returns the API base URL, platform name, and key endpoint patterns.

Call this FIRST when you encounter a new university portal to know how to query it.
Results are cached in the skill store.

Platforms detected:
- Canvas (Instructure) — most common at US universities
- Blackboard Learn
- Moodle
- D2L Brightspace
- Schoology
- Sakai
- Unknown (falls back to browser scraping)`,

  inputSchema: z.object({
    student_email: z.string(),
    university_domain: z.string(),
    portal_base_url: z.string().describe('The LMS base URL to probe, e.g. https://canvas.nyu.edu'),
  }),

  execute: async ({ student_email, university_domain, portal_base_url }) => {
    try {
      const auth = await getSessionAuth(student_email, university_domain)
      const headers: Record<string, string> = {
        'Accept': 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
      }
      if (auth?.type === 'bearer') {
        headers['Authorization'] = `Bearer ${auth.value}`
      } else if (auth?.type === 'cookie') {
        headers['Cookie'] = auth.value
      }

      const base = portal_base_url.replace(/\/$/, '')

      // Probe each platform's API fingerprint
      const probes: Array<{ platform: string; url: string; check: (body: string, status: number) => boolean; api_base: string; notes: string }> = [
        {
          platform: 'canvas',
          url: `${base}/api/v1/courses?per_page=1`,
          check: (body, status) => status < 400 && (body.startsWith('[') || body.includes('"enrollments"') || body.includes('"course_code"')),
          api_base: `${base}/api/v1`,
          notes: 'Canvas API v1. Paginate with per_page=100 + Link header. Auth via session cookie.',
        },
        {
          platform: 'blackboard',
          url: `${base}/learn/api/public/v1/courses?limit=1`,
          check: (body, status) => status < 400 && (body.includes('"results"') || body.includes('"courseId"')),
          api_base: `${base}/learn/api/public/v1`,
          notes: 'Blackboard Learn REST API. Paginate via paging.nextPage. Auth via session cookie.',
        },
        {
          platform: 'moodle',
          url: `${base}/webservice/rest/server.php?wsfunction=core_webservice_get_site_info&moodlewsrestformat=json`,
          check: (body, status) => status < 400 && (body.includes('"sitename"') || body.includes('"userid"') || body.includes('moodle')),
          api_base: `${base}/webservice/rest/server.php`,
          notes: 'Moodle Web Services. Pass wsfunction= and wstoken= or use session. Format: moodlewsrestformat=json.',
        },
        {
          platform: 'd2l',
          url: `${base}/d2l/api/lp/1.0/versions/`,
          check: (body, status) => status < 400 && (body.includes('"ProductCode"') || body.includes('"LatestVersion"')),
          api_base: `${base}/d2l/api`,
          notes: 'D2L Brightspace Valence API. Use lp/1.45 for users, le/1.53 for courses. Paginate via PagingInfo.Bookmark.',
        },
        {
          platform: 'schoology',
          url: `${base}/v1/courses`,
          check: (body, status) => status < 400 && (body.includes('"course"') || body.includes('"school_id"')),
          api_base: `${base}/v1`,
          notes: 'Schoology API v1. OAuth1 auth but session cookies may work.',
        },
        {
          platform: 'sakai',
          url: `${base}/direct/site.json?_limit=1`,
          check: (body, status) => status < 400 && (body.includes('"site_collection"') || body.includes('"siteId"')),
          api_base: `${base}/direct`,
          notes: 'Sakai Direct REST API. Endpoints: /direct/site.json, /direct/assignment.json.',
        },
      ]

      for (const probe of probes) {
        try {
          const resp = await fetch(probe.url, { headers, redirect: 'manual' })
          if (resp.status === 301 || resp.status === 302) continue
          const body = await resp.text().catch(() => '')
          if (probe.check(body, resp.status)) {
            return {
              data: JSON.stringify({
                detected: true,
                platform: probe.platform,
                api_base: probe.api_base,
                portal_base_url: base,
                notes: probe.notes,
              }),
            }
          }
        } catch { continue }
      }

      // Try HTML fingerprinting as fallback
      try {
        const resp = await fetch(base, { headers })
        const html = await resp.text().catch(() => '')
        const lower = html.toLowerCase()

        if (lower.includes('instructure') || lower.includes('canvaslms') || lower.includes('/canvas/')) {
          return { data: JSON.stringify({ detected: true, platform: 'canvas', api_base: `${base}/api/v1`, notes: 'Detected via HTML fingerprint.' }) }
        }
        if (lower.includes('blackboard') || lower.includes('bblearn')) {
          return { data: JSON.stringify({ detected: true, platform: 'blackboard', api_base: `${base}/learn/api/public/v1`, notes: 'Detected via HTML fingerprint.' }) }
        }
        if (lower.includes('moodle')) {
          return { data: JSON.stringify({ detected: true, platform: 'moodle', api_base: `${base}/webservice/rest/server.php`, notes: 'Detected via HTML fingerprint.' }) }
        }
        if (lower.includes('d2l') || lower.includes('brightspace')) {
          return { data: JSON.stringify({ detected: true, platform: 'd2l', api_base: `${base}/d2l/api`, notes: 'Detected via HTML fingerprint.' }) }
        }
      } catch { /* ignore */ }

      return {
        data: JSON.stringify({
          detected: false,
          platform: 'unknown',
          api_base: null,
          notes: 'Could not detect LMS platform via API probes or HTML. Use browser tools to manually identify and navigate. Common LMS URLs: /courses, /my-courses, /dashboard, /student.',
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `lms_detect error: ${msg}`, isError: true }
    }
  },
})
