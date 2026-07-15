/**
 * Brightspace LMS graph write tool.
 *
 * The Brightspace agent calls this as it crawls — passing scraped data to build
 * the Course → Module → Assignment → Resource DAG in Neo4j.
 *
 * Design:
 * - All writes are UPSERT (merge on lms_id) so re-crawls update, not duplicate
 * - Embedding happens via FastAPI /api/embed call (sentence-transformers)
 * - Each node carries a last_crawled_at so staleness is queryable
 */

import neo4j from 'neo4j-driver'
import { defineTool } from 'open-multi-agent'
import { z } from 'zod'
import { getNeo4jDriver } from './neo4j.js'
import { config } from '../config.js'

// ---------------------------------------------------------------------------
// Embed helper — calls FastAPI sentence-transformers
// ---------------------------------------------------------------------------

async function embedText(text: string): Promise<number[] | null> {
  try {
    const resp = await fetch(`${config.fastapiUrl}/api/embed`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ texts: [text] }),
    })
    if (!resp.ok) return null
    const data = await resp.json() as { embeddings?: number[][] }
    return data.embeddings?.[0] ?? null
  } catch {
    return null
  }
}

// ---------------------------------------------------------------------------
// lms_graph_write — main tool the Brightspace agent uses to persist everything
// ---------------------------------------------------------------------------

export const lmsGraphWriteTool = defineTool({
  name: 'lms_graph_write',
  description: `Write scraped Brightspace LMS data into the Neo4j knowledge graph.
Call this continuously as you crawl — once per batch of data.

Writes are UPSERT — safe to call repeatedly. Re-crawling updates existing nodes with fresh data.

Supports four operations (can mix in one call):
- courses: create/update Course nodes + enroll Student
- modules: create/update Module nodes under courses
- assignments: create/update Assignment nodes under modules with resources
- resources: create/update standalone Resource nodes (files, pages, links)

Always pass student_email so all nodes are scoped correctly.
After writing, mark items as verified (last_crawled_at = now).`,
  inputSchema: z.object({
    student_email: z.string(),
    courses: z.array(z.object({
      lms_id: z.string().describe('LMS internal course ID'),
      title: z.string(),
      code: z.string().optional().describe('e.g. CSCI-UA 480'),
      term: z.string().optional().describe('e.g. Spring 2026'),
      instructor: z.string().optional(),
      credits: z.number().optional(),
      color: z.string().optional().describe('Course color from Brightspace'),
      lms_url: z.string().optional().describe('Direct URL to course in Brightspace'),
      description: z.string().optional().describe('Course public description or syllabus summary'),
    })).optional().default([]),
    modules: z.array(z.object({
      lms_id: z.string(),
      course_lms_id: z.string(),
      title: z.string(),
      position: z.number().optional(),
      unlock_date: z.string().optional(),
      state: z.string().optional().describe('locked|unlocked|completed'),
    })).optional().default([]),
    assignments: z.array(z.object({
      lms_id: z.string(),
      course_lms_id: z.string(),
      module_lms_id: z.string().optional(),
      title: z.string(),
      due_date: z.string().optional(),
      available_from: z.string().optional(),
      lock_date: z.string().optional(),
      points: z.number().optional(),
      submission_type: z.string().optional().describe('online_text_entry|online_upload|online_quiz|discussion_topic|none'),
      description: z.string().optional().describe('Full HTML-stripped assignment description'),
      html_url: z.string().optional(),
      item_type: z.string().optional().describe('Assignment|Quiz|Discussion|Page|File|ExternalUrl'),
      rubric_criteria: z.string().optional().describe('JSON string of rubric if available'),
      resources: z.array(z.object({
        url: z.string(),
        title: z.string(),
        resource_type: z.string().describe('pdf|link|video|image|file|page'),
        filename: z.string().optional(),
        content_text: z.string().optional().describe('Extracted text content if available'),
      })).optional().default([]),
    })).optional().default([]),
    resources: z.array(z.object({
      assignment_lms_id: z.string().optional(),
      module_lms_id: z.string().optional(),
      course_lms_id: z.string().optional(),
      url: z.string(),
      title: z.string(),
      resource_type: z.string().describe('pdf|link|video|image|file|page|announcement'),
      filename: z.string().optional(),
      content_text: z.string().optional(),
    })).optional().default([]),
    // From /api/v1/courses/{cid}/modules?include[]=items — emit one entry
    // per (module, item) pair so the writer can wire HAS_ITEM edges.  Even
    // when the assignments[] list is collected separately via /assignments,
    // these edges are what make the dashboard tree group correctly.
    module_items: z.array(z.object({
      module_lms_id: z.string(),
      course_lms_id: z.string(),
      content_id: z.string().describe('Canvas module item content_id (assignment/quiz/discussion id)'),
      content_type: z.string().describe('Assignment|Quiz|Discussion|Page|File|ExternalUrl'),
      title: z.string().optional().describe('Used as a fallback match when content_id ≠ assignment lms_id (Canvas Quiz items)'),
      position: z.number().optional(),
    })).optional().default([]),
  }),
  execute: async ({ student_email, courses = [], modules = [], assignments = [], resources = [], module_items = [] }) => {
    const driver = getNeo4jDriver()
    const session = driver.session({ defaultAccessMode: neo4j.session.WRITE as any })
    const now = new Date().toISOString()
    const counts = { courses: 0, modules: 0, assignments: 0, resources: 0 }

    try {
      // ── Courses ─────────────────────────────────────────────────────────
      for (const c of courses) {
        await session.run(
          `MERGE (u:University {domain: $domain})
           MERGE (s:Student {email: $email})
           MERGE (co:LMSCourse {lms_id: $lms_id, student_email: $email})
           SET co.title = $title,
               co.code = $code,
               co.term = $term,
               co.instructor = $instructor,
               co.credits = $credits,
               co.color = $color,
               co.lms_url = $lms_url,
               co.description = $description,
               co.last_crawled_at = datetime($now),
               co.crawl_status = 'crawling'
           MERGE (s)-[:ENROLLED_IN]->(co)`,
          {
            domain: student_email.split('@')[1],
            email: student_email,
            lms_id: c.lms_id,
            title: c.title,
            code: c.code ?? null,
            term: c.term ?? null,
            instructor: c.instructor ?? null,
            credits: c.credits != null ? neo4j.int(c.credits) : null,
            color: c.color ?? null,
            lms_url: c.lms_url ?? null,
            description: c.description ?? null,
            now,
          },
        )
        counts.courses++
      }

      // ── Modules ──────────────────────────────────────────────────────────
      for (const m of modules) {
        await session.run(
          `MATCH (co:LMSCourse {lms_id: $course_lms_id, student_email: $email})
           MERGE (mo:LMSModule {lms_id: $lms_id, student_email: $email})
           SET mo.title = $title,
               mo.position = $position,
               mo.unlock_date = $unlock_date,
               mo.state = $state,
               mo.course_lms_id = $course_lms_id,
               mo.last_crawled_at = datetime($now)
           MERGE (co)-[:HAS_MODULE]->(mo)`,
          {
            email: student_email,
            lms_id: m.lms_id,
            course_lms_id: m.course_lms_id,
            title: m.title,
            position: m.position != null ? neo4j.int(m.position) : null,
            unlock_date: m.unlock_date ?? null,
            state: m.state ?? 'unlocked',
            now,
          },
        )
        counts.modules++
      }

      // ── Assignments ───────────────────────────────────────────────────────
      for (const a of assignments) {
        // Embed title + description for semantic search
        const embedText_ = `${a.title} ${(a.description ?? '').slice(0, 800)}`
        const embedding = await embedText(embedText_)

        await session.run(
          `MATCH (co:LMSCourse {lms_id: $course_lms_id, student_email: $email})
           MERGE (asgn:LMSAssignment {lms_id: $lms_id, student_email: $email})
           SET asgn.title = $title,
               asgn.due_date = $due_date,
               asgn.available_from = $available_from,
               asgn.lock_date = $lock_date,
               asgn.points = $points,
               asgn.submission_type = $submission_type,
               asgn.description = $description,
               asgn.html_url = $html_url,
               asgn.item_type = $item_type,
               asgn.rubric_criteria = $rubric_criteria,
               asgn.course_lms_id = $course_lms_id,
               asgn.module_lms_id = $module_lms_id,
               asgn.embedding = $embedding,
               asgn.last_crawled_at = datetime($now)
           MERGE (co)-[:HAS_ASSIGNMENT]->(asgn)`,
          {
            email: student_email,
            lms_id: a.lms_id,
            course_lms_id: a.course_lms_id,
            title: a.title,
            due_date: a.due_date ?? null,
            available_from: a.available_from ?? null,
            lock_date: a.lock_date ?? null,
            points: a.points ?? null,
            submission_type: a.submission_type ?? null,
            description: a.description ?? null,
            html_url: a.html_url ?? null,
            item_type: a.item_type ?? 'Assignment',
            rubric_criteria: a.rubric_criteria ?? null,
            module_lms_id: a.module_lms_id ?? null,
            embedding,
            now,
          },
        )

        // Link to module if provided
        if (a.module_lms_id) {
          await session.run(
            `MATCH (mo:LMSModule {lms_id: $module_lms_id, student_email: $email})
             MATCH (asgn:LMSAssignment {lms_id: $lms_id, student_email: $email})
             MERGE (mo)-[:HAS_ITEM]->(asgn)`,
            { email: student_email, module_lms_id: a.module_lms_id, lms_id: a.lms_id },
          )
        }

        // Write inline resources
        for (const r of (a.resources ?? [])) {
          const resourceId = Buffer.from(`${a.lms_id}:${r.url}`).toString('base64').slice(0, 24)
          const rEmbedding = r.content_text ? await embedText(r.content_text.slice(0, 800)) : null
          await session.run(
            `MATCH (asgn:LMSAssignment {lms_id: $lms_id, student_email: $email})
             MERGE (res:LMSResource {resource_id: $resource_id, student_email: $email})
             SET res.url = $url,
                 res.title = $title,
                 res.resource_type = $resource_type,
                 res.filename = $filename,
                 res.content_text = $content_text,
                 res.embedding = $embedding,
                 res.last_fetched_at = datetime($now)
             MERGE (asgn)-[:HAS_RESOURCE]->(res)`,
            {
              email: student_email,
              lms_id: a.lms_id,
              resource_id: resourceId,
              url: r.url,
              title: r.title,
              resource_type: r.resource_type,
              filename: r.filename ?? null,
              content_text: r.content_text ?? null,
              embedding: rEmbedding,
              now,
            },
          )
          counts.resources++
        }
        counts.assignments++
      }

      // ── Standalone resources ─────────────────────────────────────────────
      for (const r of resources) {
        const resourceId = Buffer.from(`${r.course_lms_id ?? ''}:${r.url}`).toString('base64').slice(0, 24)
        const rEmbedding = r.content_text ? await embedText(r.content_text.slice(0, 800)) : null

        await session.run(
          `MERGE (res:LMSResource {resource_id: $resource_id, student_email: $email})
           SET res.url = $url,
               res.title = $title,
               res.resource_type = $resource_type,
               res.filename = $filename,
               res.content_text = $content_text,
               res.embedding = $embedding,
               res.last_fetched_at = datetime($now)`,
          {
            email: student_email,
            resource_id: resourceId,
            url: r.url,
            title: r.title,
            resource_type: r.resource_type,
            filename: r.filename ?? null,
            content_text: r.content_text ?? null,
            embedding: rEmbedding,
            now,
          },
        )

        // Link to assignment, module, or course
        if (r.assignment_lms_id) {
          await session.run(
            `MATCH (asgn:LMSAssignment {lms_id: $lms_id, student_email: $email})
             MATCH (res:LMSResource {resource_id: $resource_id, student_email: $email})
             MERGE (asgn)-[:HAS_RESOURCE]->(res)`,
            { email: student_email, lms_id: r.assignment_lms_id, resource_id: resourceId },
          )
        } else if (r.module_lms_id) {
          await session.run(
            `MATCH (mo:LMSModule {lms_id: $lms_id, student_email: $email})
             MATCH (res:LMSResource {resource_id: $resource_id, student_email: $email})
             MERGE (mo)-[:HAS_RESOURCE]->(res)`,
            { email: student_email, lms_id: r.module_lms_id, resource_id: resourceId },
          )
        } else if (r.course_lms_id) {
          await session.run(
            `MATCH (co:LMSCourse {lms_id: $lms_id, student_email: $email})
             MATCH (res:LMSResource {resource_id: $resource_id, student_email: $email})
             MERGE (co)-[:HAS_RESOURCE]->(res)`,
            { email: student_email, lms_id: r.course_lms_id, resource_id: resourceId },
          )
        }
        counts.resources++
      }

      // ── Module items (HAS_ITEM edges from modules to assignments) ─────
      // Canvas exposes module ↔ assignment linkage only via the
      // /modules?include[]=items endpoint — assignment objects don't carry
      // their parent module.  This block does the wiring.  Tries direct
      // content_id match first; falls back to case-insensitive title match
      // scoped to the course (Canvas Quiz items return quiz_id, not the
      // matching assignment_id).
      let item_links = 0
      let item_misses = 0
      for (const it of module_items) {
        const ctype = (it.content_type || '').toLowerCase()
        if (!['assignment', 'quiz', 'discussion'].includes(ctype)) continue
        const direct = await session.run(
          `MATCH (m:LMSModule {student_email: $email, lms_id: $mid})
           MATCH (a:LMSAssignment {student_email: $email, lms_id: $aid})
           MERGE (m)-[:HAS_ITEM]->(a)
           SET a.module_lms_id = $mid
           RETURN a.lms_id AS hit`,
          { email: student_email, mid: it.module_lms_id, aid: it.content_id },
        )
        if (direct.records.length > 0) {
          item_links++
          continue
        }
        if (!it.title) {
          item_misses++
          continue
        }
        const fallback = await session.run(
          `MATCH (c:LMSCourse {student_email: $email, lms_id: $cid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
           WHERE toLower(trim(a.title)) = toLower($t)
           WITH a LIMIT 1
           MATCH (m:LMSModule {student_email: $email, lms_id: $mid})
           MERGE (m)-[:HAS_ITEM]->(a)
           SET a.module_lms_id = $mid
           RETURN a.lms_id AS hit`,
          { email: student_email, cid: it.course_lms_id, mid: it.module_lms_id, t: it.title },
        )
        if (fallback.records.length > 0) item_links++
        else item_misses++
      }

      return {
        data: JSON.stringify({
          written: { ...counts, module_item_links: item_links, module_item_misses: item_misses },
          student_email,
          timestamp: now,
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `lms_graph_write error: ${msg}`, isError: true }
    } finally {
      await session.close()
    }
  },
})

// ---------------------------------------------------------------------------
// lms_crawl_checkpoint — track what's been crawled, detect stale nodes
// ---------------------------------------------------------------------------

export const lmsCrawlCheckpointTool = defineTool({
  name: 'lms_crawl_checkpoint',
  description: `Query the crawl state of the student's Brightspace graph.
Returns:
- courses not yet crawled (no last_crawled_at)
- assignments with no resources fetched (missing last_crawled_at or resources)
- oldest verified assignments (due for re-verification)

Use this to know WHERE to crawl next. Always crawl uncrawled items first,
then re-verify the oldest verified items.`,
  inputSchema: z.object({
    student_email: z.string(),
    limit: z.number().optional().default(20),
  }),
  execute: async ({ student_email, limit = 20 }) => {
    const driver = getNeo4jDriver()
    const session = driver.session({ defaultAccessMode: neo4j.session.READ as any })
    try {
      const result = await session.run(
        `MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(co:LMSCourse)
         RETURN co.lms_id AS course_id,
                co.title AS title,
                co.lms_url AS lms_url,
                co.last_crawled_at AS last_crawled,
                co.crawl_status AS status,
                count { (co)-[:HAS_ASSIGNMENT]->() } AS assignment_count,
                count { (co)-[:HAS_MODULE]->() } AS module_count
         ORDER BY COALESCE(co.last_crawled_at, datetime('1970-01-01')) ASC
         LIMIT $limit`,
        { email: student_email, limit: neo4j.int(limit ?? 20) },
      )
      const courses = result.records.map(r => ({
        course_id: r.get('course_id'),
        title: r.get('title'),
        lms_url: r.get('lms_url'),
        last_crawled: r.get('last_crawled'),
        status: r.get('status'),
        assignment_count: r.get('assignment_count')?.toNumber?.() ?? r.get('assignment_count'),
        module_count: r.get('module_count')?.toNumber?.() ?? r.get('module_count'),
      }))

      const staleResult = await session.run(
        `MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(:LMSCourse)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
         WHERE a.last_crawled_at IS NULL OR a.last_crawled_at < datetime() - duration({hours: 12})
         RETURN a.lms_id AS lms_id, a.title AS title, a.course_lms_id AS course_id,
                a.html_url AS url, a.last_crawled_at AS last_crawled
         ORDER BY COALESCE(a.last_crawled_at, datetime('1970-01-01')) ASC
         LIMIT $limit`,
        { email: student_email, limit: neo4j.int(limit ?? 20) },
      )
      const stale = staleResult.records.map(r => ({
        lms_id: r.get('lms_id'),
        title: r.get('title'),
        course_id: r.get('course_id'),
        url: r.get('url'),
        last_crawled: r.get('last_crawled'),
      }))

      return {
        data: JSON.stringify({
          courses,
          stale_assignments: stale,
          summary: `${courses.length} courses, ${stale.length} assignments need crawling/re-verification`,
        }),
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      return { data: `lms_crawl_checkpoint error: ${msg}`, isError: true }
    } finally {
      await session.close()
    }
  },
})
