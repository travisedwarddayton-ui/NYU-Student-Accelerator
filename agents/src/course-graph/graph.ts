/**
 * CourseAgent LangGraph — scale topology.
 *
 * Each fetcher is its own top-level node. list_courses fans out N×F Sends
 * (N courses × F fetchers per course). Every fetcher invocation is visible
 * in the graph trace, independently checkpointable, and independently
 * retryable. LangGraph reducers aggregate per-fetcher partial state into
 * the global lists.
 *
 *  START → load_session → list_courses ─┐
 *                                        │
 *      Send per (course, fetcher) ───────┴───┬─ fetch_modules ────────────┐
 *                                            ├─ fetch_assignments ─────────┤
 *                                            ├─ fetch_announcements ───────┤
 *                                            ├─ fetch_discussions ─────────┤
 *                                            ├─ fetch_grades ──────────────┤
 *                                            ├─ fetch_syllabus ────────────┤
 *                                            ├─ fetch_quizzes ─────────────┤
 *                                            └─ fetch_calendar ────────────┤
 *                                                                          ↓
 *                                                                  emit_complete → END
 */

import { StateGraph, START, END, Send } from '@langchain/langgraph'
import { MemorySaver } from '@langchain/langgraph'

import { CourseStateAnnotation, type CourseState } from './state.js'
import {
  loadSession, listCourses, emitComplete,
  fetchModules, fetchAssignments, fetchAnnouncements,
  fetchDiscussions, fetchGrades, fetchSyllabus,
  fetchQuizzes, fetchCalendarEvents,
} from './nodes.js'

type CourseStateWithSend = CourseState & { __courseId?: string }

// Wrap each fetcher so it can read __courseId from the Send-injected state.
function wrap(fn: (state: CourseState, courseId: string) => Promise<Partial<CourseState>>) {
  return async (state: CourseStateWithSend) => {
    const courseId = state.__courseId
    if (!courseId) return { trace: [{ node: 'wrap', at: Date.now(), note: 'no __courseId in Send payload' }] }
    return fn(state, courseId)
  }
}

const FETCHER_NODES = [
  'fetch_modules', 'fetch_assignments', 'fetch_announcements',
  'fetch_discussions', 'fetch_grades', 'fetch_syllabus',
  'fetch_quizzes', 'fetch_calendar',
] as const

// list_courses fans out N × F Sends — one per (course, fetcher) pair.
// When courseIdFilter is set, only the matching course's fetchers dispatch.
function dispatchPerCourseFetcher(state: CourseState) {
  if (!state.courses || state.courses.length === 0) {
    return 'emit_complete'
  }
  const filter = state.courseIdFilter
  const targets = filter
    ? state.courses.filter((c) => c.lms_id === filter)
    : state.courses
  if (targets.length === 0) {
    return 'emit_complete'
  }
  const sends: Send[] = []
  for (const c of targets) {
    for (const fetcher of FETCHER_NODES) {
      sends.push(new Send(fetcher, { ...state, __courseId: c.lms_id }))
    }
  }
  return sends
}

export function buildCourseGraph(checkpointer?: MemorySaver) {
  const g = new StateGraph(CourseStateAnnotation)
    .addNode('load_session',        loadSession)
    .addNode('list_courses',        listCourses)
    .addNode('fetch_modules',       wrap(fetchModules))
    .addNode('fetch_assignments',   wrap(fetchAssignments))
    .addNode('fetch_announcements', wrap(fetchAnnouncements))
    .addNode('fetch_discussions',   wrap(fetchDiscussions))
    .addNode('fetch_grades',        wrap(fetchGrades))
    .addNode('fetch_syllabus',      wrap(fetchSyllabus))
    .addNode('fetch_quizzes',       wrap(fetchQuizzes))
    .addNode('fetch_calendar',      wrap(fetchCalendarEvents))
    .addNode('emit_complete',       emitComplete)
    .addEdge(START, 'load_session')
    .addEdge('load_session', 'list_courses')
    .addConditionalEdges('list_courses', dispatchPerCourseFetcher, [
      ...FETCHER_NODES, 'emit_complete',
    ])
    .addEdge('fetch_modules',       'emit_complete')
    .addEdge('fetch_assignments',   'emit_complete')
    .addEdge('fetch_announcements', 'emit_complete')
    .addEdge('fetch_discussions',   'emit_complete')
    .addEdge('fetch_grades',        'emit_complete')
    .addEdge('fetch_syllabus',      'emit_complete')
    .addEdge('fetch_quizzes',       'emit_complete')
    .addEdge('fetch_calendar',      'emit_complete')
    .addEdge('emit_complete',       END)

  return checkpointer ? g.compile({ checkpointer }) : g.compile()
}

export async function runCourseGraph(args: {
  studentEmail: string
  universityDomain: string
  portalBaseUrl: string
  platform: 'd2l' | 'canvas' | 'blackboard' | 'moodle' | 'schoology' | 'populi' | 'unknown'
  courseIdFilter?: string
}) {
  const graph = buildCourseGraph()
  const invocationId = `${Date.now()}`
  const config = { configurable: { thread_id: `course-${args.studentEmail}-${invocationId}` } }
  const result = await graph.invoke({
    studentEmail:     args.studentEmail,
    universityDomain: args.universityDomain,
    portalBaseUrl:    args.portalBaseUrl,
    platform:         args.platform,
    invocationId,
    courseIdFilter:   args.courseIdFilter,
    courses:          [],
    modules:          [],
    assignments:      [],
    resources:        [],
    announcements:    [],
    discussions:      [],
    grades:           [],
    syllabi:          [],
    quizzes:          [],
    calendarEvents:   [],
    persistedCourseIds: [],
    trace:            [],
    errors:           [],
  }, config)
  console.log(`[course-graph] FINAL outcome=${JSON.stringify(result.outcome)} trace_len=${(result.trace ?? []).length} filter=${args.courseIdFilter ?? 'none'}`)
  return result
}
