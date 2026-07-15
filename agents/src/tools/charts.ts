/**
 * Chart tool — agent sends Cypher + chart config, Python renders Plotly.
 * Returns a URL to an interactive chart that the frontend embeds inline.
 */

import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { config } from '../config.js'

export const chartCreateTool = defineTool({
  name: 'chart_create',
  description: `Create an interactive Plotly chart from a Neo4j Cypher query.
Send a read-only Cypher query and chart configuration. Python runs the query, builds the chart, and returns a URL.
The frontend will render the chart inline in the chat.

Chart types: bar, hbar (horizontal bar), pie, line, treemap, scatter, table.

IMPORTANT: The Cypher query must return columns matching x_field and y_field.
Always include student_email filter. Use aliases in RETURN that match x_field/y_field.

Examples:
- Top senders bar chart: cypher returns "sender, count" → x_field="sender", y_field="count"
- Category pie: cypher returns "category, count" → x_field="category", y_field="count"
- Email volume over time: cypher returns "month, emails" → x_field="month", y_field="emails"`,
  inputSchema: z.object({
    student_email: z.string().describe("The student's email — selects whose knowledge graph to query"),
    cypher: z.string().describe('Read-only Cypher query that returns data for the chart'),
    params: z.record(z.unknown()).optional().describe('Cypher query parameters'),
    chart_type: z.enum(['bar', 'hbar', 'pie', 'line', 'treemap', 'scatter', 'table']),
    title: z.string().describe('Chart title'),
    x_field: z.string().describe('Column name for x-axis / labels'),
    y_field: z.string().describe('Column name for y-axis / values'),
    color_field: z.string().optional().describe('Optional column for color grouping'),
  }),
  execute: async ({ student_email, cypher, params, chart_type, title, x_field, y_field, color_field }) => {
    try {
      const resp = await fetch(`${config.fastapiUrl}/api/charts/create`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ student_email, cypher, params, chart_type, title, x_field, y_field, color_field }),
      })

      if (!resp.ok) {
        const text = await resp.text()
        return { data: `Chart API error (${resp.status}): ${text}`, isError: true }
      }

      const result = await resp.json() as { chart_id?: string; url?: string; rows?: number; error?: string }

      if (result.error) {
        return { data: `Chart error: ${result.error}`, isError: true }
      }

      // Return markdown-style chart embed that the frontend will detect
      return {
        data: JSON.stringify({
          chart_url: result.url,
          chart_id: result.chart_id,
          rows: result.rows,
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Chart creation error: ${msg}`, isError: true }
    }
  },
})
