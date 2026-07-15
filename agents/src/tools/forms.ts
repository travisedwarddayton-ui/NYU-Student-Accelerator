/**
 * Form auto-fill tool — looks up student profile data and fills form fields.
 * The agent describes what fields it needs, the tool returns pre-filled values.
 */

import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { config } from '../config.js'

export const formAutofillTool = defineTool({
  name: 'form_autofill',
  description: `Auto-fill form fields from the student's stored profile.
Use this when a task requires filling out a form (Intent to Graduate, address change, financial aid, etc).

Provide a list of field names you need (e.g., ["full_name", "phone", "address_line1", "city", "state", "zip"]).
The tool returns pre-filled values from the student profile, plus any fields that are missing.

Common fields: full_name, preferred_name, student_id, date_of_birth, phone, address_line1, address_line2,
city, state, postal_code, country, emergency_contact_name, emergency_contact_phone, program, major,
expected_graduation, advisor_name, advisor_email, mentor_name, mentor_email.

If fields are missing, ask the student to provide them — they'll be saved to the profile for next time.`,
  inputSchema: z.object({
    student_email: z.string(),
    fields: z.array(z.string()).describe('List of form field names to auto-fill'),
    form_context: z.string().optional().describe('What form is being filled (for logging)'),
  }),
  execute: async ({ student_email, fields, form_context }) => {
    try {
      const resp = await fetch(`${config.fastapiUrl}/api/profile/autofill`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Student-Email': student_email, 'X-Internal-Token': process.env.INTERNAL_API_TOKEN || '',
        },
        body: JSON.stringify({ fields }),
      })

      if (!resp.ok) {
        const text = await resp.text()
        return { data: `Form autofill failed (${resp.status}): ${text}`, isError: true }
      }

      const result = await resp.json() as { filled: Record<string, string>; missing: string[] }

      return {
        data: JSON.stringify({
          filled: result.filled,
          missing: result.missing,
          context: form_context,
          note: result.missing.length > 0
            ? `Missing fields need to be asked from the student: ${result.missing.join(', ')}`
            : 'All fields filled from profile',
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Form autofill error: ${msg}`, isError: true }
    }
  },
})

/**
 * Profile update tool — agent can save new info to the student's profile.
 */
export const profileUpdateTool = defineTool({
  name: 'profile_update',
  description: `Save student profile information for future form auto-fill.
Use this when the student provides personal info (their address, phone, student ID, etc) that
would be useful for filling out forms later.

Only set fields you have explicit information for. Don't guess.`,
  inputSchema: z.object({
    student_email: z.string(),
    full_name: z.string().optional(),
    preferred_name: z.string().optional(),
    student_id: z.string().optional(),
    date_of_birth: z.string().optional(),
    phone: z.string().optional(),
    address_line1: z.string().optional(),
    address_line2: z.string().optional(),
    city: z.string().optional(),
    state: z.string().optional(),
    postal_code: z.string().optional(),
    country: z.string().optional(),
    emergency_contact_name: z.string().optional(),
    emergency_contact_phone: z.string().optional(),
    program: z.string().optional(),
    major: z.string().optional(),
    advisor_name: z.string().optional(),
    advisor_email: z.string().optional(),
    mentor_name: z.string().optional(),
    mentor_email: z.string().optional(),
  }),
  execute: async ({ student_email, ...fields }) => {
    try {
      // Strip undefined fields
      const cleanFields: Record<string, string> = {}
      for (const [k, v] of Object.entries(fields)) {
        if (v !== undefined && v !== null && v !== '') cleanFields[k] = v as string
      }

      if (Object.keys(cleanFields).length === 0) {
        return { data: 'No fields to update', isError: true }
      }

      const resp = await fetch(`${config.fastapiUrl}/api/profile`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Student-Email': student_email, 'X-Internal-Token': process.env.INTERNAL_API_TOKEN || '',
        },
        body: JSON.stringify(cleanFields),
      })

      if (!resp.ok) {
        return { data: `Profile update failed (${resp.status})`, isError: true }
      }

      const result = await resp.json()
      return { data: JSON.stringify(result) }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `Profile update error: ${msg}`, isError: true }
    }
  },
})
