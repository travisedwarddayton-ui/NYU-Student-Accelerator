/**
 * StudentContext — assembled from Neo4j on every invocation.
 * Makes stateless agents feel personalized.
 *
 * PERF: 3 small parallel queries + 1-minute cache. Target: <15ms warm, <50ms cold.
 */

import { getNeo4jDriver } from './tools/neo4j.js'

export interface StudentContext {
  name: string
  email: string
  university: string
  domain: string
  activeCourses: string[]
  upcomingDeadlines: Array<{ title: string; due_date: string; course?: string; type?: string }>
  recentGrades: Array<{ course?: string; result: string; date?: string }>
  pendingActions: number
  unreadAlerts: number
  totalEmails: number
  topTopics: string[]
  recentDrift: boolean
  anomalyCount: number
  timezone: string
  communicationStyle: string
  notificationLevel: string
  // Pre-computed urgency snapshot — avoids tool calls for "what's urgent"
  recentUrgent: Array<{ subject: string; from_addr: string; date: string; category: string; gmail_url?: string }>
}

const DEFAULT_CONTEXT: StudentContext = {
  name: '', email: '', university: '', domain: '',
  activeCourses: [], upcomingDeadlines: [], recentGrades: [],
  pendingActions: 0, unreadAlerts: 0, totalEmails: 0,
  topTopics: [], recentDrift: false, anomalyCount: 0,
  timezone: 'UTC', communicationStyle: 'concise', notificationLevel: 'all',
  recentUrgent: [],
}

// 1-minute cache — repeated messages in a chat session don't re-query
const cache = new Map<string, { ctx: StudentContext; ts: number }>()
const TTL = 60_000

export async function loadStudentContext(studentEmail: string): Promise<StudentContext> {
  const hit = cache.get(studentEmail)
  if (hit && Date.now() - hit.ts < TTL) return hit.ctx

  const ctx = { ...DEFAULT_CONTEXT, email: studentEmail }

  try {
    const driver = getNeo4jDriver()

    // Each query gets its own session — Neo4j doesn't allow parallel runs on one session
    const runQuery = async (cypher: string, params: Record<string, unknown>) => {
      const s = driver.session({ defaultAccessMode: 'READ' as any })
      try { return await s.run(cypher, params) }
      finally { await s.close() }
    }

    // 4 lightweight queries in parallel
    const [q1, q2, q3, q4] = await Promise.all([
      // Q1: Identity + email count (~5ms)
      runQuery(
        `MATCH (s:Student {email: $email})-[:ATTENDS]->(u:University)
         OPTIONAL MATCH (s)-[r:HAS_EMAIL]->()
         RETURN s.name AS name, u.domain AS domain, count(r) AS emails`,
        { email: studentEmail }
      ),
      // Q2: Golden record summary — near-instant when empty
      runQuery(
        `OPTIONAL MATCH (d:Deadline {student_email: $email}) WHERE d.status = 'active'
         WITH collect(d {.title, .due_date, .course_code, .type})[..5] AS deadlines
         OPTIONAL MATCH (a:ActionItem {student_email: $email}) WHERE a.status = 'active'
         WITH deadlines, count(a) AS actions
         OPTIONAL MATCH (al:StudentAlert {student_email: $email, status: 'new'})
         RETURN deadlines, actions, count(al) AS alerts`,
        { email: studentEmail }
      ),
      // Q3: Preferences from Student node properties
      runQuery(
        `MATCH (s:Student {email: $email}) RETURN s.pref_timezone AS timezone, s.pref_communication_style AS communication_style, s.pref_notification_level AS notification_level`,
        { email: studentEmail }
      ),
      // Q4: Recent urgent emails with Gmail deep links (~10ms)
      runQuery(
        `MATCH (s:Student {email: $email})-[:HAS_EMAIL]->(e:EmailThread)
         WHERE e.category IN ['academic', 'finance', 'transactional']
         RETURN e.subject AS subject, e.from_addr AS from_addr, e.date AS date,
                e.category AS category, e.gmail_id AS gmail_id
         ORDER BY e.date DESC LIMIT 10`,
        { email: studentEmail }
      ),
    ])

    // Parse Q1
    const r1 = q1.records[0]
    if (r1) {
      ctx.name = r1.get('name') || studentEmail.split('@')[0]
      ctx.domain = r1.get('domain') || ''
      ctx.university = domainToName(ctx.domain)
      ctx.totalEmails = toNum(r1.get('emails'))
    }

    // Parse Q2
    const r2 = q2.records[0]
    if (r2) {
      ctx.upcomingDeadlines = (r2.get('deadlines') || []).filter((d: any) => d.title)
      ctx.pendingActions = toNum(r2.get('actions'))
      ctx.unreadAlerts = toNum(r2.get('alerts'))
    }

    // Parse Q4: Recent urgent emails with Gmail links
    ctx.recentUrgent = q4.records.map((r: any) => {
      const gmailId = r.get('gmail_id')
      return {
        subject: r.get('subject') || '',
        from_addr: r.get('from_addr') || '',
        date: r.get('date') || '',
        category: r.get('category') || '',
        gmail_url: gmailId ? `https://mail.google.com/mail/u/0/#inbox/${gmailId}` : undefined,
      }
    })

    // Parse Q3 (preferences from Student node)
    const r3 = (q3 as any).records?.[0]
    if (r3) {
      ctx.timezone = r3.get('timezone') || ctx.timezone
      ctx.communicationStyle = r3.get('communication_style') || ctx.communicationStyle
      ctx.notificationLevel = r3.get('notification_level') || ctx.notificationLevel
    }
  } catch (err) {
    console.error('[context] load failed:', err)
    ctx.name = studentEmail.split('@')[0]
  }

  cache.set(studentEmail, { ctx, ts: Date.now() })
  return ctx
}

export function contextToPrompt(ctx: StudentContext): string {
  const lines: string[] = [
    `[Student Profile]`,
    `Name: ${ctx.name} | University: ${ctx.university || ctx.domain} | Email: ${ctx.email}`,
  ]

  if (ctx.totalEmails > 0) lines.push(`Inbox: ${ctx.totalEmails.toLocaleString()} emails synced`)
  if (ctx.activeCourses.length) lines.push(`Courses: ${ctx.activeCourses.join(', ')}`)

  if (ctx.upcomingDeadlines.length) {
    lines.push(`\n[Upcoming Deadlines]`)
    for (const d of ctx.upcomingDeadlines) {
      lines.push(`- ${d.title}${d.course ? ` (${d.course})` : ''} — due ${d.due_date}`)
    }
  }

  if (ctx.recentUrgent.length > 0) {
    lines.push(`\n[Recent Important Emails]`)
    for (const e of ctx.recentUrgent) {
      const link = e.gmail_url ? ` | [Open in Gmail](${e.gmail_url})` : ''
      lines.push(`- [${e.category}] "${e.subject}" from ${e.from_addr} (${e.date})${link}`)
    }
  }

  if (ctx.pendingActions > 0) lines.push(`\n[Action Items] ${ctx.pendingActions} pending`)
  if (ctx.unreadAlerts > 0) lines.push(`[Alerts] ${ctx.unreadAlerts} new`)
  if (ctx.topTopics.length) lines.push(`[Topics] ${ctx.topTopics.join(', ')}`)
  if (ctx.anomalyCount > 0) lines.push(`[Anomalies] ${ctx.anomalyCount} unusual emails`)
  if (ctx.recentDrift) lines.push(`[Drift] Inbox pattern shift detected`)

  lines.push(`\n[Preferences] Timezone: ${ctx.timezone} | Style: ${ctx.communicationStyle}`)

  return lines.join('\n')
}

function toNum(val: unknown): number {
  if (typeof val === 'number') return val
  if (val && typeof val === 'object' && 'toNumber' in val) return (val as any).toNumber()
  return 0
}

function domainToName(domain: string): string {
  const m: Record<string, string> = {
    'wgu.edu': 'Western Governors University',
    'nyu.edu': 'New York University',
    'asu.edu': 'Arizona State University',
    'uw.edu': 'University of Washington',
    'fiu.edu': 'Florida International University',
    'ucf.edu': 'University of Central Florida',
    'tamu.edu': 'Texas A&M University',
    'osu.edu': 'Ohio State University',
    'psu.edu': 'Penn State University',
  }
  return m[domain] || domain
}
