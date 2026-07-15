/**
 * calendar_add — additive-only write tool for the student calendar.
 *
 * Strictly INSERT only: uses MERGE so duplicates are safe, never touches
 * existing nodes. No DELETE / SET on existing records.
 */

import neo4j from 'neo4j-driver'
import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { getNeo4jDriver } from './neo4j.js'

export const calendarAddTool = defineTool({
  name: 'calendar_add',
  description: `Add a new event or deadline to the student's calendar.
ADDITIVE ONLY — never modifies or removes existing items.

Use type "event" for meetings, classes, appointments (needs start datetime).
Use type "deadline" for assignments, exams, payments (needs due_date YYYY-MM-DD).

Always pass the source_subject so the item is traceable back to the email it came from.`,
  inputSchema: z.object({
    student_email: z.string().describe('Student email — required for isolation'),
    type: z.enum(['event', 'deadline']).describe('event = CalendarEvent node, deadline = Deadline node'),
    title: z.string().describe('Clear, concise title for the item'),
    start: z.string().optional().describe('ISO datetime for events, e.g. 2026-04-15T14:00:00'),
    end: z.string().optional().describe('ISO datetime for event end'),
    due_date: z.string().optional().describe('YYYY-MM-DD for deadlines'),
    location: z.string().optional(),
    priority: z.enum(['critical', 'high', 'normal', 'low']).optional().default('normal'),
    course_code: z.string().optional().describe('Course code if deadline is course-related'),
    source_subject: z.string().optional().describe('Subject line of the email this came from'),
  }),
  execute: async ({ student_email, type, title, start, end, due_date, location, priority, course_code, source_subject }) => {
    const driver = getNeo4jDriver()
    const session = driver.session({ defaultAccessMode: neo4j.session.WRITE as any })
    try {
      if (type === 'event') {
        if (!start) return { data: 'Error: start datetime required for event type', isError: true }

        await session.run(
          `MATCH (s:Student {email: $email})
           MERGE (ev:CalendarEvent {title: $title, start: $start, student_email: $email})
           ON CREATE SET ev.end = $end,
                         ev.location = $location,
                         ev.source_email = $source,
                         ev.embedding = []
           MERGE (s)-[:HAS_EVENT]->(ev)`,
          { email: student_email, title, start, end: end ?? null, location: location ?? null, source: source_subject ?? null },
        )
      } else {
        if (!due_date) return { data: 'Error: due_date required for deadline type', isError: true }

        // Import uuid inline to avoid top-level dep
        const id = `${student_email}-${title}-${due_date}`.replace(/[^a-z0-9]/gi, '-').toLowerCase()

        await session.run(
          `MATCH (s:Student {email: $email})
           MERGE (d:Deadline {title: $title, student_email: $email, due_date: $due_date})
           ON CREATE SET d.id = $id,
                         d.status = 'active',
                         d.priority = $priority,
                         d.course_code = $course_code,
                         d.source_email = $source,
                         d.created_at = datetime()
           MERGE (s)-[:HAS_DEADLINE]->(d)`,
          {
            email: student_email,
            title,
            due_date,
            id,
            priority: priority ?? 'normal',
            course_code: course_code ?? null,
            source: source_subject ?? null,
          },
        )
      }

      return {
        data: JSON.stringify({
          success: true,
          added: { type, title, ...(type === 'event' ? { start } : { due_date }) },
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `calendar_add error: ${msg}`, isError: true }
    } finally {
      await session.close()
    }
  },
})
