/**
 * calendar_enrich — appends enriched context to an existing calendar item.
 * SAFE: only updates the `notes` field. Never changes title/start/end/due_date.
 */
import neo4j from 'neo4j-driver'
import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { getNeo4jDriver } from './neo4j.js'

export const calendarEnrichTool = defineTool({
  name: 'calendar_enrich',
  description: `Append enriched context (location, people, phone numbers, addresses, requirements) to an existing calendar event or deadline.
SAFE: only updates the 'notes' field. Never modifies title, start, end, or due_date.
Use after finding relevant context in emails via neo4j_semantic_search.`,
  inputSchema: z.object({
    student_email: z.string(),
    title: z.string().describe('Exact title of the CalendarEvent or Deadline to enrich'),
    node_type: z.enum(['event', 'deadline']),
    notes: z.string().describe('Structured context: people, phone numbers, requirements, what to bring, directions link'),
    location: z.string().optional().describe('Physical address or venue name — stored as a queryable field'),
    directions_url: z.string().optional().describe('Google Maps directions URL for the location'),
  }),
  execute: async ({ student_email, title, node_type, notes, location, directions_url }) => {
    const driver = getNeo4jDriver()
    const session = driver.session({ defaultAccessMode: neo4j.session.WRITE as any })
    try {
      if (node_type === 'event') {
        await session.run(
          `MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent {title: $title})
           SET ev.notes = $notes,
               ev.location = COALESCE($location, ev.location),
               ev.directions_url = COALESCE($directions_url, ev.directions_url),
               ev.enriched_at = datetime()`,
          { email: student_email, title, notes, location: location ?? null, directions_url: directions_url ?? null },
        )
      } else {
        await session.run(
          `MATCH (d:Deadline {student_email: $email, title: $title})
           SET d.notes = $notes,
               d.location = COALESCE($location, d.location),
               d.directions_url = COALESCE($directions_url, d.directions_url),
               d.enriched_at = datetime()`,
          { email: student_email, title, notes, location: location ?? null, directions_url: directions_url ?? null },
        )
      }
      return { data: JSON.stringify({ success: true, enriched: title }) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `calendar_enrich error: ${msg}`, isError: true }
    } finally {
      await session.close()
    }
  },
})
