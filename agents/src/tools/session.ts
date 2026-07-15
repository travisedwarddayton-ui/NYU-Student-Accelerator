/**
 * Session management — portal cookies stored in Neo4j as :PortalSession nodes.
 */

import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { getNeo4jDriver } from './neo4j.js'

const cookieSchema = z.object({
  name: z.string(),
  value: z.string(),
  domain: z.string().optional(),
  path: z.string().optional(),
  expires: z.string().optional(),
  httpOnly: z.boolean().optional(),
  secure: z.boolean().optional(),
  sameSite: z.enum(['Strict', 'Lax', 'None']).optional(),
})

function computeExpiry(cookies: z.infer<typeof cookieSchema>[], now: Date): Date {
  const defaultExpiry = new Date(now.getTime() + 8 * 60 * 60 * 1000)
  let earliest = defaultExpiry
  for (const c of cookies) {
    if (c.expires && c.expires !== 'session') {
      const exp = new Date(c.expires)
      if (exp < earliest && exp > now) earliest = exp
    }
  }
  return earliest
}

async function runNeo4j(cypher: string, params: Record<string, unknown>) {
  const driver = getNeo4jDriver()
  const s = driver.session()
  try { return await s.run(cypher, params) }
  finally { await s.close() }
}

export const sessionCaptureTool = defineTool({
  name: 'session_capture',
  description: 'Capture cookies after student portal login. Stored in Neo4j PortalSession node.',
  inputSchema: z.object({
    student_email: z.string(),
    university_domain: z.string(),
    cookies: z.array(cookieSchema),
    portal_url: z.string(),
  }),
  execute: async ({ student_email, university_domain, cookies, portal_url }) => {
    try {
      const now = new Date()
      const expiry = computeExpiry(cookies, now)
      await runNeo4j(
        `MERGE (ps:PortalSession {student_email: $email, university_domain: $domain})
         SET ps.portal_url = $portal_url, ps.cookies_json = $cj, ps.token_type = 'cookie',
             ps.captured_at = $now, ps.expires_at = $exp, ps.last_validated_at = $now, ps.status = 'active'`,
        { email: student_email, domain: university_domain, portal_url, cj: JSON.stringify(cookies), now: now.toISOString(), exp: expiry.toISOString() },
      )
      return { data: JSON.stringify({ captured: true, cookie_count: cookies.length, expires_at: expiry.toISOString(), ttl_minutes: Math.round((expiry.getTime() - now.getTime()) / 60000) }) }
    } catch (err: unknown) {
      return { data: `Session capture error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const sessionLoadTool = defineTool({
  name: 'session_load',
  description: 'Load stored portal session cookies from Neo4j.',
  inputSchema: z.object({ student_email: z.string(), university_domain: z.string() }),
  execute: async ({ student_email, university_domain }) => {
    try {
      const result = await runNeo4j(
        `MATCH (ps:PortalSession {student_email: $email, university_domain: $domain}) RETURN ps LIMIT 1`,
        { email: student_email, domain: university_domain },
      )
      const rec = result.records[0]?.get('ps')?.properties ?? null
      if (!rec) return { data: JSON.stringify({ found: false, status: 'none', message: 'No session found. Student needs to log in.' }) }

      const now = new Date()
      const expiresAt = rec.expires_at ? new Date(rec.expires_at) : null
      if (expiresAt && expiresAt <= now) {
        await runNeo4j(`MATCH (ps:PortalSession {student_email: $e, university_domain: $d}) SET ps.status = 'expired'`, { e: student_email, d: university_domain })
        return { data: JSON.stringify({ found: true, status: 'expired', message: 'Session expired. Student needs to re-login.' }) }
      }
      const cookies = rec.cookies_json ? JSON.parse(rec.cookies_json) : []
      return { data: JSON.stringify({ found: true, status: rec.status, cookies, portal_url: rec.portal_url, ttl_minutes: expiresAt ? Math.round((expiresAt.getTime() - now.getTime()) / 60000) : null, expires_at: rec.expires_at, access_token: rec.access_token, token_type: rec.token_type }) }
    } catch (err: unknown) {
      return { data: `Session load error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const sessionValidateTool = defineTool({
  name: 'session_validate',
  description: 'Check if a stored portal session is still active.',
  inputSchema: z.object({ student_email: z.string(), university_domain: z.string() }),
  execute: async ({ student_email, university_domain }) => {
    try {
      const result = await runNeo4j(
        `MATCH (ps:PortalSession {student_email: $email, university_domain: $domain}) RETURN ps LIMIT 1`,
        { email: student_email, domain: university_domain },
      )
      const rec = result.records[0]?.get('ps')?.properties ?? null
      if (!rec || rec.status !== 'active') return { data: JSON.stringify({ valid: false, reason: rec ? `Status: ${rec.status}` : 'No session found', action: 'Student must re-login.' }) }
      const cookies = rec.cookies_json ? JSON.parse(rec.cookies_json) : []
      const expiresAt = rec.expires_at ? new Date(rec.expires_at) : null
      return { data: JSON.stringify({ needs_browser_check: true, portal_url: rec.portal_url, cookie_count: cookies.length, ttl_minutes: expiresAt ? Math.round((expiresAt.getTime() - Date.now()) / 60000) : null }) }
    } catch (err: unknown) {
      return { data: `Session validate error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const sessionInvalidateTool = defineTool({
  name: 'session_invalidate',
  description: 'Mark a portal session as invalid.',
  inputSchema: z.object({ student_email: z.string(), university_domain: z.string(), reason: z.string() }),
  execute: async ({ student_email, university_domain, reason }) => {
    try {
      await runNeo4j(
        `MATCH (ps:PortalSession {student_email: $e, university_domain: $d}) SET ps.status = 'invalid', ps.invalidated_at = $now, ps.invalidation_reason = $reason`,
        { e: student_email, d: university_domain, now: new Date().toISOString(), reason },
      )
      return { data: JSON.stringify({ invalidated: true }) }
    } catch (err: unknown) {
      return { data: `Session invalidate error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const sessionRefreshTool = defineTool({
  name: 'session_refresh',
  description: 'Update stored cookies after browser activity.',
  inputSchema: z.object({ student_email: z.string(), university_domain: z.string(), cookies: z.array(cookieSchema) }),
  execute: async ({ student_email, university_domain, cookies }) => {
    try {
      const now = new Date()
      const expiry = computeExpiry(cookies, now)
      await runNeo4j(
        `MATCH (ps:PortalSession {student_email: $e, university_domain: $d}) SET ps.cookies_json = $cj, ps.expires_at = $exp, ps.last_validated_at = $now, ps.status = 'active'`,
        { e: student_email, d: university_domain, cj: JSON.stringify(cookies), exp: expiry.toISOString(), now: now.toISOString() },
      )
      return { data: JSON.stringify({ refreshed: true, cookie_count: cookies.length, new_expiry: expiry.toISOString() }) }
    } catch (err: unknown) {
      return { data: `Session refresh error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})
