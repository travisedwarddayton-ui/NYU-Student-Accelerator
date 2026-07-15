/**
 * Neo4j tools — direct bolt connection for graph queries.
 * Agents use these to read the student knowledge graph.
 */

import neo4j, { Driver } from 'neo4j-driver'
import { FalkorDB, Graph } from 'falkordb'
import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { config } from '../config.js'

let driver: Driver | null = null
let falkorClient: FalkorDB | null = null

export function getNeo4jDriver(): Driver {
  if (!driver) {
    driver = neo4j.driver(
      config.neo4jUri,
      neo4j.auth.basic(config.neo4jUser, config.neo4jPassword),
    )
  }
  return driver
}

export async function closeNeo4j(): Promise<void> {
  if (driver) {
    await driver.close()
    driver = null
  }
}

export async function getFalkorClient(): Promise<FalkorDB> {
  if (!falkorClient) {
    falkorClient = await FalkorDB.connect({
      socket: { host: config.falkorHost, port: config.falkorPort },
      password: config.falkorPassword || undefined,
    })
  }
  return falkorClient
}

export async function closeFalkor(): Promise<void> {
  if (falkorClient) {
    await falkorClient.close()
    falkorClient = null
  }
}

function sanitiseStudentId(id: string): string {
  const sanitised = id.replace(/[^A-Za-z0-9_]/g, '_')
  if (sanitised.length === 0) {
    throw new Error('empty studentId after sanitisation')
  }
  return sanitised
}

export async function getStudentGraph(studentId: string): Promise<Graph> {
  const client = await getFalkorClient()
  return client.selectGraph(config.falkorDbPrefix + sanitiseStudentId(studentId))
}

/**
 * Run an arbitrary read-only Cypher query.
 * Agents get full graph query power — the system prompt constrains usage.
 */
export const neo4jQueryTool = defineTool({
  name: 'neo4j_query',
  description: `Run a read-only Cypher query against the student knowledge graph.
The graph contains: Student, University, EmailThread, CalendarEvent, Contact, Course, Assignment, Exam nodes.
Relationships: ATTENDS, HAS_EMAIL, HAS_EVENT, SENT, MENTIONS, ENROLLED_IN, HAS_ASSIGNMENT, HAS_EXAM.
EmailThread has: subject, from_addr, snippet, date, category, embedding.
CalendarEvent has: title, start, end, location, embedding.
Contact has: name, email, domain.
Course has: code, name.
Always filter by student_email parameter for data isolation.`,
  inputSchema: z.object({
    cypher: z.string().describe('Read-only Cypher query'),
    params: z.record(z.unknown()).optional().describe('Query parameters'),
  }),
  execute: async ({ cypher, params }) => {
    const upperCypher = cypher.toUpperCase()
    if (
      upperCypher.includes('DELETE') ||
      upperCypher.includes('DETACH') ||
      upperCypher.includes('CREATE') ||
      upperCypher.includes('MERGE') ||
      upperCypher.includes('SET ') ||
      upperCypher.includes('REMOVE ')
    ) {
      return { data: 'Error: Only read-only queries allowed.', isError: true }
    }

    const d = getNeo4jDriver()
    const session = d.session({ defaultAccessMode: neo4j.session.READ })
    try {
      const result = await session.run(cypher, params ?? {})
      const records = result.records.map((r) => r.toObject())
      return { data: JSON.stringify(records, null, 2) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Neo4j query error: ${msg}`, isError: true }
    } finally {
      await session.close()
    }
  },
})

/**
 * Semantic search — delegates to FastAPI because embeddings are in Python.
 */
export const neo4jSemanticSearchTool = defineTool({
  name: 'neo4j_semantic_search',
  description: `Search the student's emails by meaning using vector similarity.
Returns emails ranked by semantic relevance to the query.
Example: "emails about financial aid" returns emails discussing scholarships, tuition, FAFSA, etc.`,
  inputSchema: z.object({
    student_email: z.string().describe('Student email for data isolation'),
    query: z.string().describe('Natural language search query'),
    limit: z.number().optional().default(10).describe('Max results'),
  }),
  execute: async ({ student_email, query, limit }) => {
    try {
      const url = `${config.fastapiUrl}/graph/search?q=${encodeURIComponent(query)}&limit=${limit}`
      const resp = await fetch(url, {
        headers: { 'X-Student-Email': student_email, 'X-Internal-Token': process.env.INTERNAL_API_TOKEN || '' },
      })
      if (!resp.ok) {
        return { data: `FastAPI search error: ${resp.status}`, isError: true }
      }
      const data = await resp.json()
      return { data: JSON.stringify(data, null, 2) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Semantic search error: ${msg}`, isError: true }
    }
  },
})

export const graphQueryTool = defineTool({
  name: 'graph_query',
  description: `Run a read-only Cypher query against the student's FalkorDB graph.
The graph contains: Student, University, EmailThread, CalendarEvent, Contact, Course, Assignment, Exam nodes.
Relationships: ATTENDS, HAS_EMAIL, HAS_EVENT, SENT, MENTIONS, ENROLLED_IN, HAS_ASSIGNMENT, HAS_EXAM.
EmailThread has: subject, from_addr, snippet, date, category, embedding.
CalendarEvent has: title, start, end, location, embedding.
Contact has: name, email, domain.
Course has: code, name.
Always filter by student_email parameter for data isolation.`,
  inputSchema: z.object({
    student_email: z.string().describe('Student email — routes to this student\'s FalkorDB graph'),
    cypher: z.string(),
    params: z.record(z.unknown()).optional(),
  }),
  execute: async ({ student_email, cypher, params }) => {
    const upperCypher = cypher.toUpperCase()
    if (
      upperCypher.includes('DELETE') ||
      upperCypher.includes('DETACH') ||
      upperCypher.includes('CREATE') ||
      upperCypher.includes('MERGE') ||
      upperCypher.includes('SET ') ||
      upperCypher.includes('REMOVE ')
    ) {
      return { data: 'Error: Only read-only queries allowed.', isError: true }
    }

    const graph = await getStudentGraph(student_email)
    try {
      const result = await graph.query(cypher, { params: (params ?? {}) as Record<string, any> })
      const records = (result.data ?? []).map((r: unknown) => r)
      return { data: JSON.stringify(records, null, 2) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `FalkorDB query error: ${msg}`, isError: true }
    }
  },
})

export const graphSemanticSearchTool = defineTool({
  name: 'graph_semantic_search',
  description: `Search the student's emails by meaning using vector similarity.
Returns emails ranked by semantic relevance to the query.
Example: "emails about financial aid" returns emails discussing scholarships, tuition, FAFSA, etc.`,
  inputSchema: z.object({
    student_email: z.string().describe('Student email for data isolation'),
    query: z.string().describe('Natural language search query'),
    limit: z.number().optional().default(10).describe('Max results'),
  }),
  execute: async ({ student_email, query, limit }) => {
    try {
      const url = `${config.fastapiUrl}/graph/search?q=${encodeURIComponent(query)}&limit=${limit}`
      const resp = await fetch(url, {
        headers: { 'X-Student-Email': student_email, 'X-Internal-Token': process.env.INTERNAL_API_TOKEN || '' },
      })
      if (!resp.ok) {
        return { data: `FastAPI search error: ${resp.status}`, isError: true }
      }
      const data = await resp.json()
      return { data: JSON.stringify(data, null, 2) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Semantic search error: ${msg}`, isError: true }
    }
  },
})
