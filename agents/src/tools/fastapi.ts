/**
 * FastAPI bridge tool — lets agents call any Python endpoint.
 */

import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { config } from '../config.js'

export const fastapiCallTool = defineTool({
  name: 'fastapi_call',
  description: `Call a FastAPI endpoint on the Python web service.
Available endpoints:
  GET  /graph/search?q=<query>&limit=<n> — semantic email search
  GET  /graph/stats — graph stats (emails, events, contacts count)
  GET  /graph/contacts — top contacts by email frequency
  GET  /graph/courses — enrolled courses with assignment/exam counts
  GET  /graph/upcoming?days=<n> — upcoming calendar events
  GET  /graph/dag — full knowledge graph (nodes + edges)
  GET  /graph/similar?subject=<subject> — similar emails
  GET  /nudges/current — current study nudges
  GET  /sync/status — sync status
Use X-Student-Email header for data isolation.`,
  inputSchema: z.object({
    method: z.enum(['GET', 'POST']).default('GET'),
    path: z.string().describe('Endpoint path, e.g. /graph/stats'),
    params: z.record(z.string()).optional().describe('Query parameters'),
    body: z.record(z.unknown()).optional().describe('JSON body for POST'),
    student_email: z.string().describe('Student email for auth context'),
  }),
  execute: async ({ method, path, params, body, student_email }) => {
    try {
      let url = `${config.fastapiUrl}${path}`
      if (params) {
        const qs = new URLSearchParams(params).toString()
        url += `?${qs}`
      }

      const resp = await fetch(url, {
        method,
        headers: {
          'Content-Type': 'application/json',
          'X-Student-Email': student_email, 'X-Internal-Token': process.env.INTERNAL_API_TOKEN || '',
        },
        body: body ? JSON.stringify(body) : undefined,
      })

      if (!resp.ok) {
        const text = await resp.text()
        return { data: `FastAPI error ${resp.status}: ${text}`, isError: true }
      }

      const data = await resp.json()
      return { data: JSON.stringify(data, null, 2) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `FastAPI call error: ${msg}`, isError: true }
    }
  },
})
