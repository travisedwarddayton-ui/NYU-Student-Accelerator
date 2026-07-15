/**
 * Neo4j read/write tools — replaces mongoReadTool / mongoWriteTool.
 * Agents use neo4j_query (read) and neo4j_write (write) for graph access.
 */

import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { getNeo4jDriver } from './neo4j.js'

// Legacy export stub — agents should use neo4jQueryTool / neo4jWriteTool instead
export async function getMongoDb(): Promise<never> {
  throw new Error('MongoDB removed. Use Neo4j tools instead.')
}

export async function closeMongo(): Promise<void> {
  // no-op
}

export const mongoReadTool = defineTool({
  name: 'mongo_read',
  description: `Read data from Neo4j. Replaces MongoDB read.
Provide a Cypher query filtered by student_email. Common node types:
  - ConversationMessage {student_email, conversation_id, role, content, timestamp}
  - StudentProfile properties on Student node (profile_full_name, profile_phone, etc.)
  - StudyPlan {student_email, plan, created_at, status}
  - EmailDraft {student_email, reply_to_subject, draft_body, status}
Always filter by student_email for data isolation.`,
  inputSchema: z.object({
    collection: z.string().describe('Logical collection name (used to construct a sensible default query)'),
    filter: z.record(z.unknown()).describe('Filter fields — must include student_email'),
    limit: z.number().optional().describe('Max results (default 20)'),
    sort: z.record(z.number()).optional().describe('Sort spec e.g. {"timestamp": -1}'),
  }),
  execute: async ({ collection, filter, limit, sort }) => {
    try {
      const nodeType = collectionToNodeType(collection)
      const filterStr = Object.keys(filter).map((k) => `n.${k} = $${k}`).join(' AND ')
      const orderStr = sort ? `ORDER BY ${Object.entries(sort).map(([k, v]) => `n.${k} ${v === -1 ? 'DESC' : 'ASC'}`).join(', ')}` : ''
      const limitStr = `LIMIT ${limit ?? 20}`
      const cypher = `MATCH (n:${nodeType}) WHERE ${filterStr || 'true'} RETURN n ${orderStr} ${limitStr}`

      const driver = getNeo4jDriver()
      const s = driver.session()
      let records: any[] = []
      try {
        const result = await s.run(cypher, filter as Record<string, unknown>)
        records = result.records.map((r: any) => r.get('n').properties)
      } finally { await s.close() }

      return { data: JSON.stringify(records, null, 2) }
    } catch (err: unknown) {
      return { data: `Neo4j read error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

export const mongoWriteTool = defineTool({
  name: 'mongo_write',
  description: `Write data to Neo4j. Replaces MongoDB write.
Creates a node of the appropriate type linked to the student.`,
  inputSchema: z.object({
    collection: z.string().describe('Logical collection name'),
    document: z.record(z.unknown()).describe('Document to store — must include student_email'),
  }),
  execute: async ({ collection, document }) => {
    try {
      const nodeType = collectionToNodeType(collection)
      const props = { ...document, created_at: new Date().toISOString() }
      const setParts = Object.keys(props).map((k) => `n.${k} = $${k}`).join(', ')

      const driver = getNeo4jDriver()
      const s = driver.session()
      let nodeId: string | null = null
      try {
        const id = crypto.randomUUID()
        const result = await s.run(
          `CREATE (n:${nodeType} {id: $__id}) SET ${setParts} RETURN n.id AS id`,
          { __id: id, ...props },
        )
        nodeId = result.records[0]?.get('id') ?? id
      } finally { await s.close() }

      return { data: JSON.stringify({ insertedId: nodeId }) }
    } catch (err: unknown) {
      return { data: `Neo4j write error: ${err instanceof Error ? err.message : String(err)}`, isError: true }
    }
  },
})

function collectionToNodeType(collection: string): string {
  const map: Record<string, string> = {
    conversation_history: 'ConversationMessage',
    student_profiles: 'Student',
    student_preferences: 'Student',
    study_plans: 'StudyPlan',
    campus_data: 'CampusData',
    notification_log: 'Notification',
    email_drafts: 'EmailDraft',
    attachments: 'EmailAttachment',
    portal_sessions: 'PortalSession',
    agent_shared_memory: 'AgentMemory',
  }
  return map[collection] ?? collection
}
