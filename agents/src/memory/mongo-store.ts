/**
 * Neo4j-backed MemoryStore — replaces MongoDB agent_shared_memory collection.
 * Stores :AgentMemory nodes with key/value pairs.
 */

import type { MemoryStore, MemoryEntry } from 'open-multi-agent'
import { getNeo4jDriver } from '../tools/neo4j.js'

async function runNeo4j(cypher: string, params: Record<string, unknown> = {}) {
  const driver = getNeo4jDriver()
  const s = driver.session()
  try { return await s.run(cypher, params) }
  finally { await s.close() }
}

export class MongoMemoryStore implements MemoryStore {
  async get(key: string): Promise<MemoryEntry | null> {
    const result = await runNeo4j(`MATCH (am:AgentMemory {key: $key}) RETURN am LIMIT 1`, { key })
    const rec = result.records[0]?.get('am')?.properties ?? null
    if (!rec) return null
    return { key: rec.key, value: rec.value, metadata: rec.metadata_json ? JSON.parse(rec.metadata_json) : undefined, createdAt: rec.created_at ? new Date(rec.created_at) : new Date() }
  }

  async set(key: string, value: string, metadata?: Record<string, unknown>): Promise<void> {
    await runNeo4j(
      `MERGE (am:AgentMemory {key: $key}) SET am.value = $value, am.metadata_json = $meta, am.created_at = $now`,
      { key, value, meta: metadata ? JSON.stringify(metadata) : null, now: new Date().toISOString() },
    )
  }

  async delete(key: string): Promise<void> {
    await runNeo4j(`MATCH (am:AgentMemory {key: $key}) DETACH DELETE am`, { key })
  }

  async list(): Promise<MemoryEntry[]> {
    const result = await runNeo4j(`MATCH (am:AgentMemory) RETURN am`)
    return result.records.map((r: any) => {
      const p = r.get('am').properties
      return { key: p.key, value: p.value, metadata: p.metadata_json ? JSON.parse(p.metadata_json) : undefined, createdAt: p.created_at ? new Date(p.created_at) : new Date() }
    })
  }

  async clear(): Promise<void> {
    await runNeo4j(`MATCH (am:AgentMemory) DETACH DELETE am`)
  }
}
