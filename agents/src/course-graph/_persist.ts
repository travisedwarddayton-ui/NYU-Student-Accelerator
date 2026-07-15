/**
 * Falkor persistence for CourseAgent — bypasses lmsGraphWriteTool (same
 * neo4j-driver issue as lmsApiFetchTool). Writes directly via getStudentGraph.
 */
import { getStudentGraph } from '../tools/neo4j.js'

interface CourseRow {
  lms_id: string
  title: string
  code?: string
  term?: string
  instructor?: string
  description?: string
  lms_url?: string
}
interface ModuleRow {
  lms_id: string
  course_lms_id: string
  title: string
  position?: number
  state?: string
}
interface AssignmentRow {
  lms_id: string
  course_lms_id: string
  module_lms_id?: string
  title: string
  due_date?: string
  points_possible?: number
  description?: string
  submission_status?: string
}
interface AnnouncementRow {
  lms_id: string
  course_lms_id: string
  title: string
  body?: string
  posted_at?: string
  author?: string
}
interface DiscussionRow {
  lms_id: string
  course_lms_id: string
  forum_id?: string
  title: string
  body?: string
  posted_at?: string
  reply_count?: number
}
interface GradeRow {
  lms_id: string
  course_lms_id: string
  item_name: string
  points_earned?: number
  points_possible?: number
  letter_grade?: string
  weighted_pct?: number
}
interface QuizRow {
  lms_id: string
  course_lms_id: string
  title: string
  due_date?: string
  start_date?: string
  attempts_allowed?: number
  time_limit_min?: number
  points_possible?: number
}
interface CalendarEventRow {
  lms_id: string
  course_lms_id?: string
  title: string
  start: string
  end?: string
  location?: string
  description?: string
}
interface SyllabusRow {
  course_lms_id: string
  body_html?: string
  body_text?: string
  fetched_at: string
}

interface ResourceRow {
  resource_id: string
  course_lms_id?: string
  module_lms_id?: string
  title: string
  url?: string
  resource_type: string
  filename?: string
}

export interface GraphWriteArgs {
  student_email: string
  courses?: CourseRow[]
  modules?: ModuleRow[]
  assignments?: AssignmentRow[]
  resources?: ResourceRow[]
  announcements?: AnnouncementRow[]
  discussions?: DiscussionRow[]
  grades?: GradeRow[]
  syllabi?: SyllabusRow[]
  quizzes?: QuizRow[]
  calendarEvents?: CalendarEventRow[]
}

export async function graphWrite(args: GraphWriteArgs): Promise<{ written: number; error?: string }> {
  const email = args.student_email
  const graph = await getStudentGraph(email)
  const now = new Date().toISOString()
  let written = 0

  try {
    for (const c of args.courses ?? []) {
      await graph.query(
        `MERGE (st:Student {email: $email})
         MERGE (co:LMSCourse {lms_id: $lms_id, student_email: $email})
         MERGE (st)-[:ENROLLED_IN]->(co)
         SET co.title = $title,
             co.code = $code,
             co.term = $term,
             co.instructor = $instructor,
             co.description = $description,
             co.lms_url = $lms_url,
             co.last_crawled_at = $now`,
        { params: {
            email, lms_id: c.lms_id, title: c.title, code: c.code ?? null,
            term: c.term ?? null, instructor: c.instructor ?? null,
            description: c.description ?? null, lms_url: c.lms_url ?? null, now,
        } },
      )
      written++
    }

    for (const m of args.modules ?? []) {
      await graph.query(
        `MATCH (co:LMSCourse {lms_id: $course_id, student_email: $email})
         MERGE (mo:LMSModule {lms_id: $lms_id, student_email: $email})
         MERGE (co)-[:HAS_MODULE]->(mo)
         SET mo.title = $title,
             mo.position = $position,
             mo.state = $state,
             mo.last_crawled_at = $now`,
        { params: {
            email, course_id: m.course_lms_id, lms_id: m.lms_id,
            title: m.title, position: m.position ?? null, state: m.state ?? null, now,
        } },
      )
      written++
    }

    for (const a of args.assignments ?? []) {
      await graph.query(
        `MATCH (co:LMSCourse {lms_id: $course_id, student_email: $email})
         MERGE (asgn:LMSAssignment {lms_id: $lms_id, student_email: $email})
         MERGE (co)-[:HAS_ASSIGNMENT]->(asgn)
         SET asgn.title = $title,
             asgn.due_date = $due_date,
             asgn.points_possible = $points_possible,
             asgn.description = $description,
             asgn.submission_status = $submission_status,
             asgn.last_crawled_at = $now`,
        { params: {
            email, course_id: a.course_lms_id, lms_id: a.lms_id,
            title: a.title, due_date: a.due_date ?? null,
            points_possible: a.points_possible ?? null,
            description: a.description ?? null,
            submission_status: a.submission_status ?? null, now,
        } },
      )
      written++
    }

    for (const r of args.resources ?? []) {
      await graph.query(
        `MERGE (res:LMSResource {resource_id: $resource_id, student_email: $email})
         SET res.title = $title,
             res.url = $url,
             res.resource_type = $resource_type,
             res.filename = $filename,
             res.course_lms_id = $course_lms_id,
             res.module_lms_id = $module_lms_id,
             res.last_crawled_at = $now`,
        { params: {
            email, resource_id: r.resource_id, title: r.title,
            url: r.url ?? null, resource_type: r.resource_type,
            filename: r.filename ?? null,
            course_lms_id: r.course_lms_id ?? null,
            module_lms_id: r.module_lms_id ?? null, now,
        } },
      )
      // Anchor resource to its module if present
      if (r.module_lms_id) {
        await graph.query(
          `MATCH (mo:LMSModule {lms_id: $mod_id, student_email: $email}),
                 (res:LMSResource {resource_id: $resource_id, student_email: $email})
           MERGE (mo)-[:HAS_ITEM]->(res)`,
          { params: { email, mod_id: r.module_lms_id, resource_id: r.resource_id } },
        )
      }
      written++
    }

    for (const an of args.announcements ?? []) {
      await graph.query(
        `MATCH (co:LMSCourse {lms_id: $course_id, student_email: $email})
         MERGE (an:LMSAnnouncement {lms_id: $lms_id, student_email: $email})
         MERGE (co)-[:HAS_ANNOUNCEMENT]->(an)
         SET an.title = $title,
             an.body = $body,
             an.posted_at = $posted_at,
             an.author = $author,
             an.last_crawled_at = $now`,
        { params: {
            email, course_id: an.course_lms_id, lms_id: an.lms_id,
            title: an.title, body: an.body ?? null,
            posted_at: an.posted_at ?? null, author: an.author ?? null, now,
        } },
      )
      written++
    }

    for (const d of args.discussions ?? []) {
      await graph.query(
        `MATCH (co:LMSCourse {lms_id: $course_id, student_email: $email})
         MERGE (d:LMSDiscussion {lms_id: $lms_id, student_email: $email})
         MERGE (co)-[:HAS_DISCUSSION]->(d)
         SET d.title = $title,
             d.body = $body,
             d.posted_at = $posted_at,
             d.reply_count = $reply_count,
             d.forum_id = $forum_id,
             d.last_crawled_at = $now`,
        { params: {
            email, course_id: d.course_lms_id, lms_id: d.lms_id,
            title: d.title, body: d.body ?? null,
            posted_at: d.posted_at ?? null,
            reply_count: d.reply_count ?? null,
            forum_id: d.forum_id ?? null, now,
        } },
      )
      written++
    }

    for (const g of args.grades ?? []) {
      await graph.query(
        `MATCH (co:LMSCourse {lms_id: $course_id, student_email: $email})
         MERGE (g:LMSGrade {lms_id: $lms_id, student_email: $email})
         MERGE (co)-[:HAS_GRADE]->(g)
         SET g.item_name = $item_name,
             g.points_earned = $points_earned,
             g.points_possible = $points_possible,
             g.letter_grade = $letter_grade,
             g.weighted_pct = $weighted_pct,
             g.last_crawled_at = $now`,
        { params: {
            email, course_id: g.course_lms_id, lms_id: g.lms_id,
            item_name: g.item_name,
            points_earned: g.points_earned ?? null,
            points_possible: g.points_possible ?? null,
            letter_grade: g.letter_grade ?? null,
            weighted_pct: g.weighted_pct ?? null, now,
        } },
      )
      written++
    }

    for (const q of args.quizzes ?? []) {
      await graph.query(
        `MATCH (co:LMSCourse {lms_id: $course_id, student_email: $email})
         MERGE (q:LMSQuiz {lms_id: $lms_id, student_email: $email})
         MERGE (co)-[:HAS_QUIZ]->(q)
         SET q.title = $title,
             q.due_date = $due_date,
             q.start_date = $start_date,
             q.attempts_allowed = $attempts_allowed,
             q.time_limit_min = $time_limit_min,
             q.points_possible = $points_possible,
             q.last_crawled_at = $now`,
        { params: {
            email, course_id: q.course_lms_id, lms_id: q.lms_id,
            title: q.title,
            due_date: q.due_date ?? null,
            start_date: q.start_date ?? null,
            attempts_allowed: q.attempts_allowed ?? null,
            time_limit_min: q.time_limit_min ?? null,
            points_possible: q.points_possible ?? null, now,
        } },
      )
      written++
    }

    for (const ce of args.calendarEvents ?? []) {
      // Course-scoped calendar events anchor to LMSCourse; floating events
      // (no course_lms_id) anchor directly to Student.
      const anchorMatch = ce.course_lms_id
        ? `MATCH (anchor:LMSCourse {lms_id: $course_id, student_email: $email})`
        : `MATCH (anchor:Student {email: $email})`
      const anchorRel = ce.course_lms_id ? `[:HAS_CALENDAR_EVENT]` : `[:HAS_LMS_CAL_EVENT]`
      await graph.query(
        `${anchorMatch}
         MERGE (ev:LMSCalendarEvent {lms_id: $lms_id, student_email: $email})
         MERGE (anchor)-${anchorRel}->(ev)
         SET ev.title = $title,
             ev.start = $start,
             ev.end = $end,
             ev.location = $location,
             ev.description = $description,
             ev.last_crawled_at = $now`,
        { params: {
            email, course_id: ce.course_lms_id ?? null,
            lms_id: ce.lms_id, title: ce.title, start: ce.start,
            end: ce.end ?? null, location: ce.location ?? null,
            description: ce.description ?? null, now,
        } },
      )
      written++
    }

    for (const sy of args.syllabi ?? []) {
      await graph.query(
        `MATCH (co:LMSCourse {lms_id: $course_id, student_email: $email})
         SET co.syllabus_html = $body_html,
             co.syllabus_text = $body_text,
             co.syllabus_fetched_at = $fetched_at`,
        { params: {
            email, course_id: sy.course_lms_id,
            body_html: sy.body_html ?? null,
            body_text: sy.body_text ?? null,
            fetched_at: sy.fetched_at,
        } },
      )
      written++
    }
  } catch (err) {
    return { written, error: err instanceof Error ? err.message : String(err) }
  }

  return { written }
}
