/**
 * Board management tool — lets the calendar agent modify the kanban board.
 * Supports: move items between lanes, complete, archive stale items, bulk clean.
 */

import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { config } from '../config.js'

export const boardManageTool = defineTool({
  name: 'board_manage',
  description: `Manage the student's kanban board. You can:
- **complete**: Mark items as done (moves to Done column)
- **archive**: Remove stale/irrelevant items (sets status to 'dismissed')
- **reschedule**: Move items to a different time lane by setting due_date
- **bulk_clean**: Archive all overdue items older than N days
- **prioritize**: Set priority on action items

Actions and their params:
- complete: {title, type} — mark as completed
- archive: {title, type} — dismiss/archive
- reschedule: {title, type, new_due_date} — set new due date (YYYY-MM-DD)
- bulk_clean: {older_than_days} — archive all overdue items older than N days
- prioritize: {title, priority} — set priority (critical/high/normal/low)

Type must be one of: deadline, action, financial
Always confirm with the student before bulk operations.`,
  inputSchema: z.object({
    student_email: z.string(),
    action: z.enum(['complete', 'archive', 'reschedule', 'bulk_clean', 'prioritize']),
    title: z.string().optional().describe('Item title to act on'),
    type: z.string().optional().describe('deadline | action | financial'),
    new_due_date: z.string().optional().describe('YYYY-MM-DD for reschedule'),
    priority: z.string().optional().describe('critical | high | normal | low'),
    older_than_days: z.number().optional().describe('For bulk_clean: archive items older than N days'),
  }),
  execute: async ({ student_email, action, title, type, new_due_date, priority, older_than_days }) => {
    try {
      const resp = await fetch(`${config.fastapiUrl}/api/calendar/board-action`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          student_email,
          action,
          title,
          item_type: type,
          new_due_date,
          priority,
          older_than_days,
        }),
      })

      if (!resp.ok) {
        const text = await resp.text()
        return { data: `Board action failed (${resp.status}): ${text}`, isError: true }
      }

      const result = await resp.json() as Record<string, unknown>
      return { data: JSON.stringify(result) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Board action error: ${msg}`, isError: true }
    }
  },
})
