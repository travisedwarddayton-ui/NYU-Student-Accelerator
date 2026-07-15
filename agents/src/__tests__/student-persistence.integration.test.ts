/**
 * Integration tests for student-persistence — runs against the LIVE FalkorDB +
 * MongoDB containers (port 6379 on the pac docker network, port 27017).
 *
 * Skipped under `npm test` (which is unit-only). Run with:
 *   npm run test:integration
 *
 * Uses a unique scratch-email per run to avoid cross-test contamination, and
 * cleans both stores in the `afterAll` hook so re-runs stay green.
 */
import { describe, it, expect, beforeAll, afterAll } from 'vitest'
import { MongoClient } from 'mongodb'
import {
  upsertStudentIdentity,
  upsertPortalSession,
  findPortalSession,
  markPortalSessionsExpired,
  appendUserMessage,
  appendAssistantMessage,
  listConversationHistory,
  closeMongo,
} from '../student-persistence.js'
import { getStudentGraph, closeNeo4j } from '../tools/neo4j.js'
import { config } from '../config.js'

const SCRATCH_EMAIL = `vitest-${Date.now()}@scratch.test`
const SCRATCH_DOMAIN = 'scratch.test'

beforeAll(async () => {
  // Verify connectivity up front so misleading test failures don't happen
  // when the docker network is unavailable.
  const client = new MongoClient(config.mongoUri, { serverSelectionTimeoutMS: 3_000 })
  await client.connect()
  await client.close()
})

afterAll(async () => {
  // Mongo cleanup.
  try {
    const client = new MongoClient(config.mongoUri)
    await client.connect()
    await client.db(config.mongoDb).collection(config.mongoStudentsCollection)
      .deleteOne({ email: SCRATCH_EMAIL })
    await client.close()
  } catch { /* swallow */ }
  // FalkorDB cleanup — drop the entire per-student graph.
  try {
    const graph = await getStudentGraph(SCRATCH_EMAIL)
    await graph.delete()
  } catch { /* swallow — graph may not exist if writes failed */ }
  await closeMongo()
  await closeNeo4j()
})

describe('student-persistence (integration)', () => {
  it('upsertStudentIdentity inserts and then updates the same doc', async () => {
    await upsertStudentIdentity({
      email: SCRATCH_EMAIL,
      university_domain: SCRATCH_DOMAIN,
      portal_url: 'https://scratch.test/portal',
    })

    const client = new MongoClient(config.mongoUri)
    await client.connect()
    const col = client.db(config.mongoDb).collection(config.mongoStudentsCollection)
    const first = await col.findOne({ email: SCRATCH_EMAIL })
    expect(first?.email).toBe(SCRATCH_EMAIL)
    expect(first?.university_domain).toBe(SCRATCH_DOMAIN)
    expect(first?.portal_url).toBe('https://scratch.test/portal')
    expect(first?.created_at).toBeDefined()

    // Second call WITHOUT portal_url — should update domain/updated_at,
    // leave portal_url intact.
    await upsertStudentIdentity({
      email: SCRATCH_EMAIL,
      university_domain: SCRATCH_DOMAIN + '.v2',
    })
    const second = await col.findOne({ email: SCRATCH_EMAIL })
    expect(second?.university_domain).toBe(SCRATCH_DOMAIN + '.v2')
    expect(second?.portal_url).toBe('https://scratch.test/portal')
    expect(second?.created_at).toBe(first?.created_at)
    expect(second?.updated_at).not.toBe(first?.updated_at)
    await client.close()
  })

  it('upsertPortalSession → findPortalSession round-trips fields', async () => {
    const captured_at = new Date().toISOString()
    const expires_at = new Date(Date.now() + 60 * 60 * 1000).toISOString()
    await upsertPortalSession({
      student_email: SCRATCH_EMAIL,
      university_domain: SCRATCH_DOMAIN,
      portal_url: 'https://scratch.test/lms',
      portal_name: 'ScratchLMS',
      cookies_json: JSON.stringify([{ name: 'sess', value: 'abc' }]),
      captured_at,
      expires_at,
    })

    const rec = await findPortalSession(SCRATCH_EMAIL, SCRATCH_DOMAIN)
    expect(rec).not.toBeNull()
    expect(rec?.portal_url).toBe('https://scratch.test/lms')
    expect(rec?.portal_name).toBe('ScratchLMS')
    expect(rec?.captured_at).toBe(captured_at)
    expect(rec?.expires_at).toBe(expires_at)
    expect(rec?.status).toBe('active')
    expect(rec?.token_type).toBe('cookie')
  })

  it('markPortalSessionsExpired flips status to expired', async () => {
    await markPortalSessionsExpired(SCRATCH_EMAIL)
    const rec = await findPortalSession(SCRATCH_EMAIL, SCRATCH_DOMAIN)
    expect(rec?.status).toBe('expired')
  })

  it('conversation messages append + list in oldest-first order', async () => {
    const conv = 'vt-conv-1'
    const t0 = new Date().toISOString()
    const t1 = new Date(Date.now() + 1000).toISOString()
    const t2 = new Date(Date.now() + 2000).toISOString()

    await appendUserMessage({
      student_email: SCRATCH_EMAIL,
      conversation_id: conv,
      content: 'hello',
      timestamp: t0,
    })
    await appendAssistantMessage({
      student_email: SCRATCH_EMAIL,
      conversation_id: conv,
      content: 'hi back',
      agent: 'TestAgent',
      tokens: 42,
      timestamp: t1,
    })
    await appendUserMessage({
      student_email: SCRATCH_EMAIL,
      conversation_id: conv,
      content: 'how are you',
      timestamp: t2,
    })

    const history = await listConversationHistory(SCRATCH_EMAIL, 50)
    expect(history.length).toBeGreaterThanOrEqual(3)
    // Latest 3 entries should be ours in time order.
    const tail = history.slice(-3)
    expect(tail.map(m => m.role)).toEqual(['user', 'assistant', 'user'])
    expect(tail[0].content).toBe('hello')
    expect(tail[1].content).toBe('hi back')
    expect((tail[1] as { agent?: string }).agent).toBe('TestAgent')
    expect(tail[2].content).toBe('how are you')
  })
})
