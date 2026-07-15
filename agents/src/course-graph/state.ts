/**
 * CourseAgent LangGraph — typed state.
 *
 * Deterministic course/module/assignment fetcher for D2L Brightspace (NYU
 * et al.), Canvas, Blackboard, Moodle, Schoology. Wraps the existing
 * lmsApiFetchTool + lmsGraphWriteTool with a state machine that GUARANTEES
 * every course is walked, in contrast to the LLM-freeform brightspace_agent.
 *
 * No vision. No browser scraping. API-only using the cookie session already
 * captured by the login-graph + persisted as :PortalSession in Falkor.
 */

import { Annotation } from '@langchain/langgraph'

export type LmsPlatform = 'd2l' | 'canvas' | 'blackboard' | 'moodle' | 'schoology' | 'populi' | 'unknown'

export interface CourseRecord {
  lms_id: string
  title: string
  code?: string
  term?: string
  instructor?: string
  description?: string
  lms_url?: string
}

export interface ModuleRecord {
  lms_id: string
  course_lms_id: string
  title: string
  position?: number
  state?: string
}

export interface AssignmentRecord {
  lms_id: string
  course_lms_id: string
  module_lms_id?: string
  title: string
  due_date?: string
  points_possible?: number
  description?: string
  submission_status?: string
}

export interface AnnouncementRecord {
  lms_id: string
  course_lms_id: string
  title: string
  body?: string
  posted_at?: string
  author?: string
}

export interface DiscussionRecord {
  lms_id: string
  course_lms_id: string
  forum_id?: string
  title: string
  body?: string
  posted_at?: string
  reply_count?: number
}

export interface GradeRecord {
  lms_id: string
  course_lms_id: string
  item_name: string
  points_earned?: number
  points_possible?: number
  letter_grade?: string
  weighted_pct?: number
}

export interface QuizRecord {
  lms_id: string
  course_lms_id: string
  title: string
  due_date?: string
  start_date?: string
  attempts_allowed?: number
  time_limit_min?: number
  points_possible?: number
}

export interface CalendarEventRecord {
  lms_id: string
  course_lms_id?: string
  title: string
  start: string
  end?: string
  location?: string
  description?: string
}

export interface SyllabusRecord {
  course_lms_id: string
  body_html?: string
  body_text?: string
  fetched_at: string
}

export interface ResourceRecord {
  resource_id: string
  course_lms_id?: string
  module_lms_id?: string
  title: string
  url?: string
  resource_type: 'pdf' | 'video' | 'file' | 'link' | 'page'
  filename?: string
}

export interface TraceEntry {
  node: string
  at: number
  note: string
}

export interface ErrorEntry {
  node: string
  course_lms_id?: string
  code: string
  message: string
}

export interface Outcome {
  kind: 'ok' | 'partial' | 'session_expired' | 'failed'
  completedAt: number
  summary: {
    courses: number
    modules: number
    assignments: number
    resources: number
    announcements: number
    discussions: number
    grades: number
    syllabi: number
    quizzes: number
    calendarEvents: number
    errors: number
  }
}

export const CourseStateAnnotation = Annotation.Root({
  // Input
  studentEmail:      Annotation<string>(),
  universityDomain:  Annotation<string>(),
  portalBaseUrl:     Annotation<string>(),
  platform:          Annotation<LmsPlatform>(),
  invocationId:      Annotation<string>(),

  // Optional course-scope filter — when set, list_courses still fetches the
  // whole course list (cheap, one request) but dispatchPerCourseFetcher only
  // fans out fetchers for the matching lms_id.  Lets a single course
  // re-sync run in O(F) Sends instead of O(N×F).
  courseIdFilter:    Annotation<string | undefined>({
    reducer: (_p, n) => n,
    default: () => undefined,
  }),

  // Discovery
  courses:           Annotation<CourseRecord[]>({ reducer: (_p, n) => n, default: () => [] }),

  // Per-course outputs (append-reducer)
  modules:           Annotation<ModuleRecord[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),
  assignments:       Annotation<AssignmentRecord[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),
  resources:         Annotation<ResourceRecord[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),
  announcements:     Annotation<AnnouncementRecord[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),
  discussions:       Annotation<DiscussionRecord[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),
  grades:            Annotation<GradeRecord[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),
  syllabi:           Annotation<SyllabusRecord[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),
  quizzes:           Annotation<QuizRecord[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),
  calendarEvents:    Annotation<CalendarEventRecord[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),

  // Persistence tracking
  persistedCourseIds: Annotation<string[]>({
    reducer: (prev, next) => [...new Set([...(prev ?? []), ...next])],
    default: () => [],
  }),

  // Terminal
  outcome:           Annotation<Outcome | undefined>(),
  trace:             Annotation<TraceEntry[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),
  errors:            Annotation<ErrorEntry[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),
})

export type CourseState = typeof CourseStateAnnotation.State
export type CourseStateUpdate = Partial<CourseState>
