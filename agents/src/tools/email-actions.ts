/**
 * Email-specific tools — store scraped emails, search, triage.
 * Emails stored in Neo4j as :PortalEmail nodes.
 */

import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { config } from '../config.js'
import { getNeo4jDriver } from './neo4j.js'
import crypto from 'node:crypto'

async function runNeo4j(cypher: string, params: Record<string, unknown>) {
  const driver = getNeo4jDriver()
  const s = driver.session()
  try { return await s.run(cypher, params) }
  finally { await s.close() }
}

export const emailStoreTool = defineTool({
  name: 'email_store',
  description: `Store scraped emails in Neo4j as PortalEmail nodes with vector embeddings and auto-categorization.
Call after extracting emails from a webmail portal using browser tools.
Deduplicates by message_id — safe to call repeatedly.`,
  inputSchema: z.object({
    student_email: z.string(),
    portal_domain: z.string(),
    emails: z.array(z.object({
      message_id: z.string(),
      subject: z.string(),
      from_addr: z.string(),
      from_name: z.string().optional(),
      date: z.string().optional(),
      body: z.string(),
      body_html: z.string().optional()
        .describe('Raw HTML body (from browser_get_email_body). Stored on the node so the dashboard can re-render it inside a sandboxed iframe.'),
      snippet: z.string().optional(),
      is_read: z.boolean().optional(),
      attachments: z.array(z.object({
        filename: z.string(),
        size_bytes: z.number().optional(),
        mime_type: z.string().optional(),
        download_url: z.string().optional(),
        local_path: z.string().optional(),
      })).optional(),
    })),
  }),
  execute: async ({ student_email, portal_domain, emails }) => {
    if (emails.length === 0) return { data: JSON.stringify({ stored: 0, message: 'No emails to store.' }) }
    try {
      // Get embeddings from Python
      const textsToEmbed = emails.map((e) => `Subject: ${e.subject} | From: ${e.from_addr} | ${e.snippet || e.body.slice(0, 300)}`)
      let embeddings: number[][] = []
      const embedResp = await fetch(`${config.fastapiUrl}/api/embed`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ texts: textsToEmbed }),
      })
      if (embedResp.ok) {
        const data = await embedResp.json() as { embeddings?: number[][] }
        embeddings = data.embeddings || []
      }

      // Upsert each email — MERGE on (student_email, message_id) so re-running
      // with body_html populated will update an already-stored row.
      let inserted = 0
      let updated = 0
      for (const [origIdx, email] of emails.entries()) {
        const result = await runNeo4j(
          `MERGE (st:Student {email: $student_email})
           MERGE (pe:PortalEmail {student_email: $student_email, message_id: $message_id})
           ON CREATE SET
             pe.id = $id,
             pe.portal_domain = $portal_domain,
             pe.subject = $subject, pe.from_addr = $from_addr,
             pe.from_name = $from_name, pe.date = $date,
             pe.body = $body, pe.body_html = $body_html,
             pe.snippet = $snippet, pe.is_read = $is_read,
             pe.embedding = $embedding, pe.synced_at = $now,
             pe._created = true
           ON MATCH SET
             pe.body = CASE WHEN size($body) > size(coalesce(pe.body, '')) THEN $body ELSE pe.body END,
             pe.body_html = CASE WHEN $body_html IS NOT NULL AND size($body_html) > size(coalesce(pe.body_html, '')) THEN $body_html ELSE pe.body_html END,
             pe.snippet = coalesce(pe.snippet, $snippet),
             pe.is_read = coalesce($is_read, pe.is_read),
             pe.synced_at = $now,
             pe._created = false
           MERGE (st)-[:HAS_PORTAL_EMAIL]->(pe)
           RETURN pe._created AS created`,
          {
            id: crypto.randomUUID(), student_email, portal_domain,
            message_id: email.message_id, subject: email.subject,
            from_addr: email.from_addr, from_name: email.from_name || '',
            date: email.date || null, body: email.body,
            body_html: email.body_html || null,
            snippet: email.snippet || email.body.slice(0, 500),
            is_read: email.is_read ?? true,
            embedding: embeddings[origIdx] || null,
            now: new Date().toISOString(),
          },
        )
        const created = result.records[0]?.get('created') as boolean | undefined
        if (created) inserted++; else updated++
      }

      return { data: JSON.stringify({ stored: inserted, updated, total: emails.length }) }
    } catch (err: unknown) {
      return { data: `Email store error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const attachmentStoreTool = defineTool({
  name: 'attachment_store',
  description: 'Store email attachment metadata in Neo4j as :EmailAttachment node.',
  inputSchema: z.object({
    student_email: z.string(),
    email_message_id: z.string(),
    filename: z.string(),
    mime_type: z.string().optional(),
    size_bytes: z.number().optional(),
    local_path: z.string(),
  }),
  execute: async ({ student_email, email_message_id, filename, mime_type, size_bytes, local_path }) => {
    try {
      const id = crypto.randomUUID()
      await runNeo4j(
        `MATCH (pe:PortalEmail {student_email: $email, message_id: $mid})
         CREATE (ea:EmailAttachment {
           id: $id, student_email: $email, email_message_id: $mid,
           filename: $filename, mime_type: $mime_type,
           size_bytes: $size_bytes, local_path: $local_path, stored_at: $now
         })
         CREATE (pe)-[:HAS_ATTACHMENT]->(ea)`,
        { id, email: student_email, mid: email_message_id, filename, mime_type: mime_type || 'application/octet-stream', size_bytes: size_bytes || 0, local_path, now: new Date().toISOString() },
      )
      return { data: JSON.stringify({ stored: true, attachment_id: id, filename }) }
    } catch (err: unknown) {
      return { data: `Attachment store error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const emailSearchTool = defineTool({
  name: 'email_search',
  description: 'Search stored emails by meaning using vector similarity.',
  inputSchema: z.object({ student_email: z.string(), query: z.string(), limit: z.number().optional().default(10) }),
  execute: async ({ student_email, query, limit }) => {
    try {
      const resp = await fetch(`${config.fastapiUrl}/api/emails/search`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Student-Email': student_email, 'X-Internal-Token': process.env.INTERNAL_API_TOKEN || '' },
        body: JSON.stringify({ query, limit }),
      })
      if (!resp.ok) return { data: `Email search failed (${resp.status}): ${await resp.text()}`, isError: true }
      const results = await resp.json() as unknown[]
      if (results.length === 0) return { data: 'No emails found. Scrape the webmail portal first.' }
      return { data: JSON.stringify(results, null, 2) }
    } catch (err: unknown) {
      return { data: `Email search error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const emailDraftTool = defineTool({
  name: 'email_draft',
  description: 'Save a draft reply as a Neo4j :EmailDraft node for student review. NOT sent.',
  inputSchema: z.object({
    student_email: z.string(),
    reply_to_subject: z.string(),
    reply_to_addr: z.string(),
    draft_body: z.string(),
    tone: z.string().optional().default('formal'),
  }),
  execute: async ({ student_email, reply_to_subject, reply_to_addr, draft_body, tone }) => {
    try {
      const id = crypto.randomUUID()
      await runNeo4j(
        `MERGE (st:Student {email: $email})
         CREATE (ed:EmailDraft {
           id: $id, student_email: $email, reply_to_subject: $subject,
           reply_to_addr: $addr, draft_body: $body, tone: $tone,
           status: 'pending_review', created_at: $now
         })
         CREATE (st)-[:HAS_DRAFT]->(ed)`,
        { id, email: student_email, subject: reply_to_subject, addr: reply_to_addr, body: draft_body, tone, now: new Date().toISOString() },
      )
      return { data: JSON.stringify({ saved: true, draft_id: id, message: 'Draft saved for review.' }) }
    } catch (err: unknown) {
      return { data: `Draft save error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})
