/**
 * Student persistence — post-FalkorDB-migration replacements for the legacy
 * `runNeo4j(...)` callsites in server.ts.
 *
 * Shape (matches the web-side post-migration design):
 *   • Identity / registry: Mongo `students` collection (one doc per email)
 *   • PortalSession (cookies, OAuth tokens)        : per-student FalkorDB graph
 *   • ConversationMessage (chat history)           : per-student FalkorDB graph
 *
 * The per-student graph name is `<falkorDbPrefix><sanitisedEmail>` — same
 * algorithm the web side uses (see app/neo4j_driver.py::_sanitise_id).
 */

import { MongoClient, type Collection } from 'mongodb'
import type { Graph } from 'falkordb'
import { config } from './config.js'
import { getStudentGraph } from './tools/neo4j.js'

// ─── Mongo client (lazy, one per process) ──────────────────────────────

let _mongo: MongoClient | null = null

async function getMongo(): Promise<MongoClient> {
  if (!_mongo) {
    _mongo = new MongoClient(config.mongoUri)
    await _mongo.connect()
  }
  return _mongo
}

async function studentsCollection(): Promise<Collection> {
  const client = await getMongo()
  return client.db(config.mongoDb).collection(config.mongoStudentsCollection)
}

export async function closeMongo(): Promise<void> {
  if (_mongo) {
    await _mongo.close()
    _mongo = null
  }
}

// ─── Identity (Mongo students) ─────────────────────────────────────────

export interface StudentIdentityFields {
  email: string
  university_domain: string
  /** Optional — only present on portal-capture writes, not on every Student touch. */
  portal_url?: string | null
}

/**
 * Upsert the student's identity record. Idempotent. Always updates
 * `university_domain` and `updated_at`; sets `portal_url` only when provided.
 *
 * Replaces every `MERGE (st:Student {email: $email}) SET ...` in server.ts.
 */
export async function upsertStudentIdentity(fields: StudentIdentityFields): Promise<void> {
  const col = await studentsCollection()
  const now = new Date().toISOString()
  const set: Record<string, unknown> = {
    university_domain: fields.university_domain,
    updated_at: now,
  }
  if (fields.portal_url !== undefined) {
    set.portal_url = fields.portal_url
  }
  await col.updateOne(
    { email: fields.email },
    {
      $set: set,
      $setOnInsert: { email: fields.email, created_at: now },
    },
    { upsert: true },
  )
}

// ─── PortalSession (per-student FalkorDB graph) ────────────────────────

export interface PortalSessionFields {
  student_email: string
  university_domain: string
  portal_url: string | null
  /** Human-readable portal label (e.g. "Brightspace"). Optional. */
  portal_name?: string | null
  /** Serialised cookie array — the agents pre-stringify via JSON.stringify. */
  cookies_json: string
  captured_at: string
  expires_at: string
}

/**
 * Upsert a PortalSession node inside the student's FalkorDB graph.
 * Marks the row `status='active'` and `token_type='cookie'`.
 *
 * Replaces:
 *   MERGE (ps:PortalSession {student_email, university_domain})
 *   SET ps.portal_url, ps.cookies_json, ps.portal_name, ps.captured_at,
 *       ps.expires_at, ps.last_validated_at, ps.status, ps.token_type
 */
export async function upsertPortalSession(fields: PortalSessionFields): Promise<void> {
  const graph = await graphFor(fields.student_email)
  await graph.query(
    `MERGE (ps:PortalSession {student_email: $email, university_domain: $domain})
     SET ps.portal_url = $portal_url,
         ps.cookies_json = $cj,
         ps.token_type = 'cookie',
         ps.portal_name = $name,
         ps.captured_at = $now,
         ps.expires_at = $exp,
         ps.last_validated_at = $now,
         ps.status = 'active'`,
    {
      params: {
        email: fields.student_email,
        domain: fields.university_domain,
        portal_url: fields.portal_url,
        cj: fields.cookies_json,
        name: fields.portal_name ?? null,
        now: fields.captured_at,
        exp: fields.expires_at,
      },
    },
  )
}

export interface PortalSessionRecord {
  student_email: string
  university_domain: string
  portal_url?: string | null
  portal_name?: string | null
  cookies_json?: string | null
  captured_at?: string | null
  expires_at?: string | null
  last_validated_at?: string | null
  status?: string | null
  token_type?: string | null
}

/**
 * Find a single PortalSession row for the student, optionally filtered to
 * one university_domain. Returns its properties as a plain object, or null.
 */
export async function findPortalSession(
  student_email: string,
  university_domain?: string,
): Promise<PortalSessionRecord | null> {
  const graph = await graphFor(student_email)
  const cypher = university_domain
    ? `MATCH (ps:PortalSession {student_email: $email, university_domain: $domain}) RETURN ps LIMIT 1`
    : `MATCH (ps:PortalSession {student_email: $email}) RETURN ps LIMIT 1`
  const params: Record<string, string> = university_domain
    ? { email: student_email, domain: university_domain }
    : { email: student_email }
  const result = await graph.query(cypher, { params })
  // falkordb-node client shape: { metadata, data: [{ <alias>: {id, labels, properties} }] }
  const rows = (result as { data?: Array<Record<string, { properties?: PortalSessionRecord }>> }).data ?? []
  if (rows.length === 0) return null
  return rows[0]?.ps?.properties ?? null
}

/** Mark every PortalSession row for the student as expired. */
export async function markPortalSessionsExpired(student_email: string): Promise<void> {
  const graph = await graphFor(student_email)
  await graph.query(
    `MATCH (ps:PortalSession {student_email: $email}) SET ps.status = 'expired'`,
    { params: { email: student_email } },
  )
}

// ─── ConversationMessage (per-student FalkorDB graph) ──────────────────

export interface UserMessageFields {
  student_email: string
  conversation_id: string
  content: string
  timestamp: string
}

export interface AssistantMessageFields {
  student_email: string
  conversation_id: string
  content: string
  agent: string
  tokens: number
  timestamp: string
}

export async function appendUserMessage(fields: UserMessageFields): Promise<void> {
  const graph = await graphFor(fields.student_email)
  await graph.query(
    `CREATE (cm:ConversationMessage {
       student_email: $email, conversation_id: $conv_id,
       role: 'user', content: $content, timestamp: $now
     })`,
    {
      params: {
        email: fields.student_email,
        conv_id: fields.conversation_id,
        content: fields.content,
        now: fields.timestamp,
      },
    },
  )
}

export async function appendAssistantMessage(fields: AssistantMessageFields): Promise<void> {
  const graph = await graphFor(fields.student_email)
  await graph.query(
    `CREATE (cm:ConversationMessage {
       student_email: $email, conversation_id: $conv_id,
       role: 'assistant', content: $content, agent: $agent,
       tokens: $tokens, timestamp: $now
     })`,
    {
      params: {
        email: fields.student_email,
        conv_id: fields.conversation_id,
        content: fields.content,
        agent: fields.agent,
        tokens: fields.tokens,
        now: fields.timestamp,
      },
    },
  )
}

export interface ConversationMessageRow {
  student_email: string
  conversation_id: string
  role: 'user' | 'assistant'
  content: string
  agent?: string
  tokens?: number
  timestamp: string
}

export async function listConversationHistory(
  student_email: string,
  limit: number,
): Promise<ConversationMessageRow[]> {
  const graph = await graphFor(student_email)
  const result = await graph.query(
    `MATCH (cm:ConversationMessage {student_email: $email})
     RETURN cm ORDER BY cm.timestamp DESC LIMIT $limit`,
    { params: { email: student_email, limit } },
  )
  const rows = (result as { data?: Array<Record<string, { properties?: ConversationMessageRow }>> }).data ?? []
  const out: ConversationMessageRow[] = []
  for (const row of rows) {
    const props = row?.cm?.properties
    if (props) out.push(props)
  }
  // Caller expects oldest-first (the previous Neo4j code reversed the DESC result).
  return out.reverse()
}

// ─── internals ─────────────────────────────────────────────────────────

async function graphFor(student_email: string): Promise<Graph> {
  return getStudentGraph(student_email)
}
