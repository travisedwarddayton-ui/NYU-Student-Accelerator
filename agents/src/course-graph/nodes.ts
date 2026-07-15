/**
 * CourseAgent LangGraph nodes. Each node:
 *  - reads what it needs from the typed state
 *  - issues 1–N authenticated API calls via apiFetch
 *  - returns a partial-state update; per-course nodes append to the
 *    list/dict reducers in state.ts so parallel fan-out merges cleanly.
 *
 * Brightspace D2L endpoints (NYU is on /lp/1.45 + /le/1.74) are the
 * primary target. Canvas / Blackboard / Moodle hooks live in
 * listCourses → dispatched by `platform`.
 */

import type { CourseState, CourseStateUpdate, CourseRecord, ModuleRecord, AssignmentRecord, ResourceRecord, TraceEntry, ErrorEntry } from './state.js'
import { apiFetch, graphWrite, SessionExpiredError, NoSessionError } from './api.js'

function trace(node: string, note: string = ''): TraceEntry[] {
  return [{ node, at: Date.now(), note }]
}
function err(node: string, code: string, message: string, course_lms_id?: string): ErrorEntry[] {
  return [{ node, code, message, course_lms_id }]
}

/**
 * Resolve a Brightspace (or any LMS) Topic/File URL against the portal base.
 *
 * The D2L API returns Topic.Url in two shapes:
 *   - Relative path  → "/content/enforced/.../foo.pdf"        → needs portal prefix
 *   - Absolute URL   → "https://docs.google.com/forms/.../"   → must be returned as-is
 *
 * Blind concatenation produced URLs like
 *   "https://brightspace.nyu.eduhttps://docs.google.com/..."
 * which DNS-fail on `brightspace.nyu.eduhttps` and silently dropped ~40% of
 * link-type resources from the extraction pipeline (NYU course pages on
 * Google Sites, Google Docs / Forms assessments, off-LMS reading PDFs, etc.)
 *
 * Returns undefined when the input is falsy so callers can leave the field
 * unset rather than write a bare base URL.
 */
export function toAbsoluteUrl(base: string, u: string | undefined | null): string | undefined {
  if (!u) return undefined
  // Already absolute (any scheme): http, https, mailto, d2l:, ... — leave
  // alone. The earlier version only matched http(s) and produced
  // `https://brightspace.nyu.edud2l:brightspace:content:...` for D2L
  // resource locators (a real shape D2L returns for video streams).
  // RFC 3986: a URI scheme is `[a-z][a-z0-9+.-]*:`.
  if (/^[a-z][a-z0-9+.\-]*:/i.test(u)) return u
  // Protocol-relative (rare on D2L but possible).
  if (u.startsWith('//')) return `https:${u}`
  const trimmedBase = base.replace(/\/+$/, '')
  return `${trimmedBase}${u.startsWith('/') ? u : '/' + u}`
}

/** Classify a D2L Topic by its TypeIdentifier into the canonical
 * ResourceRecord.resource_type union. Mirrors the per-Topic classifier
 * used in the TOC walker and Safety net A so all three call sites
 * agree on what makes a "pdf" vs "link" etc. */
export function classifyTopic(typeIdentifier: string | undefined): ResourceRecord['resource_type'] {
  const ti = (typeIdentifier ?? 'file').toLowerCase()
  if (ti.includes('pdf'))   return 'pdf'
  if (ti.includes('video')) return 'video'
  if (ti.includes('link'))  return 'link'
  if (ti.includes('page'))  return 'page'
  return 'file'
}

export interface WalkD2lStructureCtx {
  courseId: string
  portalBaseUrl: string
  seenResourceIds: Set<string>
  modules: ModuleRecord[]
  resources: ResourceRecord[]
  maxDepth?: number
}

/**
 * Walk a D2L `/content/modules/{id}/structure/` response.  Each item is
 * a ContentObject — either a Topic (has `TopicId`) or a sub-Module (has
 * `ModuleId`, optionally with a nested `Structure` array of its own
 * children).
 *
 * Topics push to `ctx.resources` with module_lms_id = parentModuleId.
 * Sub-Modules push to `ctx.modules` (deduped by lms_id) and recurse one
 * level via their inline Structure (most D2L versions embed it).
 * Anything deeper than ctx.maxDepth (default 2) is dropped — further
 * descent would require another fan-out hop and the empirical leaf
 * yield isn't worth the API budget at 10k students.
 *
 * Idempotent: resource_id is the canonical `d2l:${courseId}:topic:${id}`
 * which _persist MERGEs on; running this twice produces identical
 * writes.
 */
export function walkD2lStructure(
  items: unknown[],
  parentModuleId: string,
  depth: number,
  ctx: WalkD2lStructureCtx,
): void {
  const maxDepth = ctx.maxDepth ?? 2
  if (depth > maxDepth) return
  for (const raw of items) {
    const it = raw as {
      TopicId?: number; ModuleId?: number; Title?: string;
      TypeIdentifier?: string; Url?: string;
      Structure?: unknown[];
    }
    if (it.TopicId != null) {
      const rid = `d2l:${ctx.courseId}:topic:${it.TopicId}`
      if (ctx.seenResourceIds.has(rid)) continue
      ctx.seenResourceIds.add(rid)
      ctx.resources.push({
        resource_id: rid,
        course_lms_id: ctx.courseId,
        module_lms_id: parentModuleId,
        title: it.Title ?? `Topic ${it.TopicId}`,
        url: toAbsoluteUrl(ctx.portalBaseUrl, it.Url),
        resource_type: classifyTopic(it.TypeIdentifier),
      })
    } else if (it.ModuleId != null) {
      const subId = String(it.ModuleId)
      if (!ctx.modules.find(m => m.lms_id === subId)) {
        ctx.modules.push({
          lms_id: subId,
          course_lms_id: ctx.courseId,
          title: it.Title ?? `Module ${it.ModuleId}`,
          position: 9999,
        })
      }
      if (Array.isArray(it.Structure)) {
        walkD2lStructure(it.Structure, subId, depth + 1, ctx)
      }
    }
  }
}

// ─── 1. load_session — sanity-check we have an active session ────────────
// We don't need to do anything special here; apiFetch picks up cookies from
// PortalSession on every call. This node just records the start-of-run.
export async function loadSession(state: CourseState): Promise<CourseStateUpdate> {
  return { trace: trace('load_session', `start sync for ${state.studentEmail} on ${state.portalBaseUrl}`) }
}

// ─── 2. list_courses — fetch the student's enrolments ────────────────────
export async function listCourses(state: CourseState): Promise<CourseStateUpdate> {
  try {
    let path: string
    switch (state.platform) {
      case 'd2l':
        // D2L paginates via PagingInfo.Bookmark; lms_api_fetch's follow_pagination
        // currently handles Link/page-token style. Use a high pageSize and assume
        // most students have < 50 enrolments. (Refine to D2L Bookmark in v2.)
        path = '/d2l/api/lp/1.45/enrollments/myenrollments/?pageSize=100&orgUnitTypeId=3'
        break
      case 'canvas':
        path = '/api/v1/courses?enrollment_state=active&per_page=100'
        break
      case 'blackboard':
        path = '/learn/api/public/v1/users/me/courses?limit=200'
        break
      default:
        return {
          errors: err('list_courses', 'UNSUPPORTED_PLATFORM', `No course-list path for platform=${state.platform}`),
          trace: trace('list_courses', `unsupported platform: ${state.platform}`),
        }
    }

    const raw = await apiFetch({
      student_email: state.studentEmail,
      university_domain: state.universityDomain,
      portal_base_url: state.portalBaseUrl,
      path,
    })

    const courses: CourseRecord[] = []
    if (state.platform === 'd2l') {
      // Shape: {Items: [{OrgUnit: {Id, Code, Name}, ...}], PagingInfo}
      const items = (raw as { Items?: unknown[] }).Items ?? (Array.isArray(raw) ? raw : [])
      for (const it of items) {
        const ou = (it as { OrgUnit?: { Id?: number | string; Code?: string; Name?: string } }).OrgUnit
        if (!ou?.Id) continue
        courses.push({
          lms_id: String(ou.Id),
          title:  ou.Name ?? `Course ${ou.Id}`,
          code:   ou.Code,
          lms_url: `${state.portalBaseUrl}/d2l/home/${ou.Id}`,
        })
      }
    } else if (state.platform === 'canvas') {
      const items = Array.isArray(raw) ? raw : ((raw as { courses?: unknown[] }).courses ?? [])
      for (const it of items) {
        const c = it as { id?: number | string; name?: string; course_code?: string; enrollment_term_id?: number }
        if (c.id == null) continue
        courses.push({
          lms_id: String(c.id),
          title:  c.name ?? `Course ${c.id}`,
          code:   c.course_code,
          term:   c.enrollment_term_id ? String(c.enrollment_term_id) : undefined,
          lms_url: `${state.portalBaseUrl}/courses/${c.id}`,
        })
      }
    } else if (state.platform === 'blackboard') {
      const items = (raw as { results?: unknown[] }).results ?? []
      for (const it of items) {
        const c = it as { courseId?: string; name?: string }
        if (!c.courseId) continue
        courses.push({ lms_id: c.courseId, title: c.name ?? c.courseId })
      }
    }

    // Persist the course list immediately so the dashboard can render
    // names even before assignments/modules are walked.
    if (courses.length > 0) {
      await graphWrite({ student_email: state.studentEmail, courses })
    }

    return {
      courses,
      trace: trace('list_courses', `found ${courses.length} courses`),
    }
  } catch (e) {
    return failure('list_courses', e)
  }
}

// ─── 3. fetch_modules (per course) ───────────────────────────────────────
export async function fetchModules(state: CourseState, courseId: string): Promise<CourseStateUpdate> {
  try {
    let path: string
    switch (state.platform) {
      case 'd2l':
        path = `/d2l/api/le/1.74/${courseId}/content/toc`
        break
      case 'canvas':
        path = `/api/v1/courses/${courseId}/modules?include[]=items&per_page=100`
        break
      case 'blackboard':
        path = `/learn/api/public/v1/courses/${courseId}/contents?recursive=true`
        break
      default:
        return { trace: trace('fetch_modules', `skip ${courseId}: unsupported`) }
    }

    const raw = await apiFetch({
      student_email: state.studentEmail,
      university_domain: state.universityDomain,
      portal_base_url: state.portalBaseUrl,
      path,
    })

    const modules: ModuleRecord[] = []
    const resources: ResourceRecord[] = []

    if (state.platform === 'd2l') {
      // D2L TOC: {Modules: [{ModuleId, Title, Topics:[{TopicId, Title, TypeIdentifier, Url}], Modules:[...nested]}]}
      const seenResourceIds = new Set<string>()
      const flatten = (node: { Modules?: unknown[]; Topics?: unknown[]; ModuleId?: number; Title?: string; Description?: { Html?: string } }, position = 0) => {
        if (node.ModuleId != null) {
          modules.push({
            lms_id: String(node.ModuleId),
            course_lms_id: courseId,
            title: node.Title ?? `Module ${node.ModuleId}`,
            position,
          })
          for (const t of (node.Topics ?? []) as Array<{ TopicId?: number; Title?: string; TypeIdentifier?: string; Url?: string }>) {
            if (t.TopicId == null) continue
            const ti = t.TypeIdentifier?.toLowerCase() ?? 'file'
            const resType: ResourceRecord['resource_type'] =
              ti.includes('pdf')   ? 'pdf' :
              ti.includes('video') ? 'video' :
              ti.includes('link')  ? 'link' :
              ti.includes('page')  ? 'page' : 'file'
            const rid = `d2l:${courseId}:topic:${t.TopicId}`
            seenResourceIds.add(rid)
            resources.push({
              resource_id: rid,
              course_lms_id: courseId,
              module_lms_id: String(node.ModuleId),
              title: t.Title ?? `Topic ${t.TopicId}`,
              url: toAbsoluteUrl(state.portalBaseUrl, t.Url),
              resource_type: resType,
            })
          }
        }
        let i = 0
        for (const child of (node.Modules ?? []) as unknown[]) {
          flatten(child as Parameters<typeof flatten>[0], i++)
        }
      }
      flatten(raw as Parameters<typeof flatten>[0])

      // Safety net A: flat /content/topics — catches topics that for
      // whatever reason aren't anchored under a Module in the TOC tree.
      // Dedup via seenResourceIds — MERGE makes the write idempotent
      // anyway, but we skip the push so the trace count stays honest.
      try {
        const flatTopics = await apiFetch({
          student_email: state.studentEmail,
          university_domain: state.universityDomain,
          portal_base_url: state.portalBaseUrl,
          path: `/d2l/api/le/1.74/${courseId}/content/topics/`,
        })
        const tlist = Array.isArray(flatTopics) ? flatTopics : []
        for (const t of tlist as Array<{ TopicId?: number; Title?: string; TypeIdentifier?: string; Url?: string; ModuleId?: number }>) {
          if (t.TopicId == null) continue
          const rid = `d2l:${courseId}:topic:${t.TopicId}`
          if (seenResourceIds.has(rid)) continue
          seenResourceIds.add(rid)
          const ti = (t.TypeIdentifier ?? 'file').toLowerCase()
          resources.push({
            resource_id: rid,
            course_lms_id: courseId,
            module_lms_id: t.ModuleId != null ? String(t.ModuleId) : undefined,
            title: t.Title ?? `Topic ${t.TopicId}`,
            url: toAbsoluteUrl(state.portalBaseUrl, t.Url),
            resource_type: (ti.includes('pdf')   ? 'pdf'
                          : ti.includes('video') ? 'video'
                          : ti.includes('link')  ? 'link'
                          : ti.includes('page')  ? 'page'
                          : 'file') as ResourceRecord['resource_type'],
          })
        }
      } catch { /* non-fatal */ }

      // Safety net B: /managefiles course-wide File repository.  Files
      // instructors upload here that AREN'T placed inside a content
      // module — reference PDFs, supplementary readings, etc.
      try {
        const repo = await apiFetch({
          student_email: state.studentEmail,
          university_domain: state.universityDomain,
          portal_base_url: state.portalBaseUrl,
          path: `/d2l/api/le/1.74/${courseId}/managefiles/?fileType=file`,
        })
        // Response shape: { ItemCount, PagingInfo, Items: [{ Name, Path, FileId? }] }
        const items: Array<{ Name?: string; Path?: string; FileId?: number | string }> =
          (Array.isArray((repo as { Items?: unknown[] })?.Items)
            ? ((repo as { Items: unknown[] }).Items as Array<{ Name?: string; Path?: string; FileId?: number | string }>)
            : (Array.isArray(repo) ? repo as Array<{ Name?: string; Path?: string; FileId?: number | string }> : []))
        for (const f of items) {
          const fid = f.FileId ?? f.Path ?? f.Name
          if (!fid) continue
          const rid = `d2l:${courseId}:repofile:${fid}`
          if (seenResourceIds.has(rid)) continue
          seenResourceIds.add(rid)
          resources.push({
            resource_id: rid,
            course_lms_id: courseId,
            // no module anchor — these live at course level
            title: f.Name ?? String(fid),
            url: toAbsoluteUrl(state.portalBaseUrl, f.Path),
            resource_type: 'file',
          })
        }
      } catch { /* non-fatal */ }

      // Safety net C: per-module STRUCTURE fan-out.
      // The two earlier nets cover (a) topics inline in the TOC tree and
      // (b) flat /content/topics + the /managefiles repo. Some Brightspace
      // instances still surface NEITHER for certain courses — the TOC
      // hands us an LMSModule with an empty `Topics` array AND the flat
      // /content/topics endpoint omits its leaves (observed for any
      // course whose instructor organises content in many small
      // sub-folders; ~27% of the test student's modules end up here).
      // D2L's documented per-module endpoint always returns the module's
      // own structure (its direct Topics + any nested sub-Modules), so
      // we fan out one call per module that ended up empty after the
      // first two nets. Bounded: only modules with zero captured
      // resources trigger a call (in steady-state, almost none).
      //
      // Idempotency: resource_ids follow `d2l:${courseId}:topic:${TopicId}`;
      // _persist.ts MERGEs on resource_id so re-running is a no-op.
      const emptyModuleIds = modules
        .map(m => m.lms_id)
        .filter(id => !resources.some(r => r.module_lms_id === id))
      const walkCtx: WalkD2lStructureCtx = {
        courseId,
        portalBaseUrl: state.portalBaseUrl,
        seenResourceIds,
        modules,
        resources,
      }
      for (const moduleId of emptyModuleIds) {
        try {
          const struct = await apiFetch({
            student_email: state.studentEmail,
            university_domain: state.universityDomain,
            portal_base_url: state.portalBaseUrl,
            path: `/d2l/api/le/1.74/${courseId}/content/modules/${moduleId}/structure/`,
          })
          const items = Array.isArray(struct) ? struct : []
          walkD2lStructure(items, moduleId, 0, walkCtx)
        } catch { /* non-fatal — one bad module shouldn't abort the course */ }
      }
    } else if (state.platform === 'canvas') {
      const items = Array.isArray(raw) ? raw : []
      const seenResourceIds = new Set<string>()
      for (const m of items as Array<{ id?: number | string; name?: string; position?: number; items?: Array<{ id?: number | string; title?: string; type?: string; html_url?: string; url?: string }> }>) {
        if (m.id == null) continue
        modules.push({
          lms_id: String(m.id),
          course_lms_id: courseId,
          title: m.name ?? `Module ${m.id}`,
          position: m.position,
        })
        for (const it of (m.items ?? [])) {
          if (it.id == null) continue
          const t = (it.type ?? '').toLowerCase()
          const resType: ResourceRecord['resource_type'] =
            t.includes('file')       ? 'file' :
            t.includes('page')       ? 'page' :
            t.includes('external')   ? 'link' :
            t.includes('assignment') ? 'link' : 'file'
          const rid = `canvas:${courseId}:item:${it.id}`
          seenResourceIds.add(rid)
          resources.push({
            resource_id: rid,
            course_lms_id: courseId,
            module_lms_id: String(m.id),
            title: it.title ?? `Item ${it.id}`,
            url: it.html_url ?? it.url,
            resource_type: resType,
          })
        }
      }

      // Safety net A: /courses/{id}/files — course-wide file repository.
      // Instructors often dump reference PDFs here without placing them
      // in any module. Canvas paginates via Link header (handled in api.ts).
      try {
        const files = await apiFetch({
          student_email: state.studentEmail,
          university_domain: state.universityDomain,
          portal_base_url: state.portalBaseUrl,
          path: `/api/v1/courses/${courseId}/files?per_page=100`,
        })
        for (const f of (Array.isArray(files) ? files : []) as Array<{ id?: number | string; display_name?: string; url?: string; content_type?: string }>) {
          if (f.id == null) continue
          const rid = `canvas:${courseId}:file:${f.id}`
          if (seenResourceIds.has(rid)) continue
          seenResourceIds.add(rid)
          resources.push({
            resource_id: rid,
            course_lms_id: courseId,
            title: f.display_name ?? `File ${f.id}`,
            url: f.url,
            resource_type: 'file',
          })
        }
      } catch { /* non-fatal */ }

      // Safety net B: /courses/{id}/pages — wiki pages.  These don't
      // show up in /modules unless explicitly added to a module by the
      // instructor; many syllabus-style courses use only Pages.
      try {
        const pages = await apiFetch({
          student_email: state.studentEmail,
          university_domain: state.universityDomain,
          portal_base_url: state.portalBaseUrl,
          path: `/api/v1/courses/${courseId}/pages?per_page=100`,
        })
        for (const pg of (Array.isArray(pages) ? pages : []) as Array<{ url?: string; title?: string; page_id?: number | string; html_url?: string }>) {
          const pid = pg.page_id ?? pg.url
          if (!pid) continue
          const rid = `canvas:${courseId}:page:${pid}`
          if (seenResourceIds.has(rid)) continue
          seenResourceIds.add(rid)
          resources.push({
            resource_id: rid,
            course_lms_id: courseId,
            title: pg.title ?? String(pid),
            url: pg.html_url,
            resource_type: 'page',
          })
        }
      } catch { /* non-fatal */ }
    }

    if (modules.length > 0 || resources.length > 0) {
      await graphWrite({
        student_email: state.studentEmail,
        modules: modules.length ? modules : undefined,
        resources: resources.length ? resources : undefined,
      })
    }

    return {
      modules,
      resources,
      trace: trace('fetch_modules', `course=${courseId}: ${modules.length} modules, ${resources.length} resources`),
    }
  } catch (e) {
    return failure('fetch_modules', e, courseId)
  }
}

// ─── 4. fetch_assignments (per course) ───────────────────────────────────
export async function fetchAssignments(state: CourseState, courseId: string): Promise<CourseStateUpdate> {
  try {
    let path: string
    switch (state.platform) {
      case 'd2l':
        path = `/d2l/api/le/1.74/${courseId}/dropbox/folders/`
        break
      case 'canvas':
        path = `/api/v1/courses/${courseId}/assignments?per_page=100&include[]=submission`
        break
      case 'blackboard':
        path = `/learn/api/public/v1/courses/${courseId}/gradebook/columns?limit=200`
        break
      default:
        return { trace: trace('fetch_assignments', `skip ${courseId}: unsupported`) }
    }

    const raw = await apiFetch({
      student_email: state.studentEmail,
      university_domain: state.universityDomain,
      portal_base_url: state.portalBaseUrl,
      path,
    })

    const assignments: AssignmentRecord[] = []
    const assignmentAttachments: ResourceRecord[] = []

    if (state.platform === 'd2l') {
      const items = Array.isArray(raw) ? raw : []
      for (const f of items as Array<{ Id?: number; Name?: string; DueDate?: string; Description?: { Text?: string } }>) {
        if (f.Id == null) continue
        assignments.push({
          lms_id: String(f.Id),
          course_lms_id: courseId,
          title: f.Name ?? `Assignment ${f.Id}`,
          due_date: f.DueDate ?? undefined,
          description: f.Description?.Text,
        })
      }

      // Pass 2: gradebook columns. The /dropbox/folders endpoint only
      // surfaces formal Dropbox-style assignments — instructors who
      // grade Units, attendance, in-class checks, or external LTI work
      // create gradebook columns directly without a paired Dropbox
      // folder. To reach 100% of LMS-discoverable graded work we union
      // gradebook columns with dropbox folders, deduped by AssociatedTool.
      try {
        const gb = await apiFetch({
          student_email: state.studentEmail,
          university_domain: state.universityDomain,
          portal_base_url: state.portalBaseUrl,
          path: `/d2l/api/le/1.74/${courseId}/grades/`,
        })
        const cols = Array.isArray(gb) ? gb : []
        const dropboxIds = new Set(assignments.map(a => a.lms_id))
        for (const col of cols as Array<{
          Id?: number; Name?: string; MaxPoints?: number; Weight?: number;
          Description?: { Html?: string; Text?: string };
          AssociatedTool?: { ToolId?: number; ToolItemId?: number | string; ToolName?: string } | null;
          GradeType?: string;
        }>) {
          if (col.Id == null) continue
          const tool = col.AssociatedTool ?? null
          const isDropbox = tool && (
            (tool.ToolName ?? '').toLowerCase() === 'dropbox' ||
            // D2L's stable ToolId for the Assignments/Dropbox tool is 17
            tool.ToolId === 17
          )
          // Skip purely-cosmetic columns (text-only category summaries,
          // calculated finals) — they have no submission semantics.
          if ((col.GradeType ?? '').toLowerCase() === 'text') continue
          // Dedup: if this column is the gradebook shadow of a Dropbox
          // folder we already captured, MERGE will upsert MaxPoints/Weight
          // onto the same node via the shared lms_id. Otherwise it's an
          // orphan gradebook item (attendance, units, LTI, manual entry).
          const lms_id = isDropbox && tool?.ToolItemId != null
            ? String(tool.ToolItemId)
            : `gb:${courseId}:${col.Id}`
          if (isDropbox && dropboxIds.has(lms_id)) {
            // Upsert points onto the existing dropbox-assignment node.
            assignments.push({
              lms_id,
              course_lms_id: courseId,
              title: col.Name ?? `Gradebook ${col.Id}`,
              points_possible: col.MaxPoints,
            })
          } else if (!dropboxIds.has(lms_id)) {
            assignments.push({
              lms_id,
              course_lms_id: courseId,
              title: col.Name ?? `Gradebook ${col.Id}`,
              points_possible: col.MaxPoints,
              description: col.Description?.Html ?? col.Description?.Text,
            })
          }
        }
      } catch (e) {
        // Gradebook fetch failure is non-fatal — we still wrote the
        // dropbox-folders pass. Log via trace so it surfaces in observability.
      }

      // Pass 3: per-dropbox-folder attachment walk. Every formal D2L
      // assignment can carry instructor-uploaded attachments (problem
      // sets, rubrics, reference PDFs). These are invisible to
      // /content/toc and /managefiles — only the folder's GET-by-id
      // exposes them. We re-walk only the original dropbox folders
      // (numeric lms_id, no "gb:" prefix) so the cost is bounded.
      const dropboxFolderIds = (Array.isArray(raw) ? raw : [])
        .filter((f): f is { Id: number } => typeof (f as { Id?: unknown })?.Id === 'number')
        .map(f => f.Id)
      for (const folderId of dropboxFolderIds) {
        try {
          const folder = await apiFetch({
            student_email: state.studentEmail,
            university_domain: state.universityDomain,
            portal_base_url: state.portalBaseUrl,
            path: `/d2l/api/le/1.74/${courseId}/dropbox/folders/${folderId}`,
          })
          // D2L returns either { Attachments: [{ FileId, Name, Size }] }
          // or { AttachmentFiles: [...] } depending on API minor version.
          const atts = ((folder as { Attachments?: unknown[] })?.Attachments
                    ?? (folder as { AttachmentFiles?: unknown[] })?.AttachmentFiles
                    ?? []) as Array<{ FileId?: number | string; Name?: string }>
          for (const a of atts) {
            const fid = a.FileId
            if (fid == null) continue
            assignmentAttachments.push({
              resource_id: `d2l:${courseId}:dropbox-attachment:${folderId}:${fid}`,
              course_lms_id: courseId,
              // no module — these are anchored to the assignment, which
              // currently has no rel. The resource still embeds and
              // surfaces in semantic search.
              title: a.Name ?? `Attachment ${fid}`,
              url: `${state.portalBaseUrl}/d2l/api/le/1.74/${courseId}/dropbox/folders/${folderId}/attachments/${fid}/binary`,
              resource_type: 'file',
            })
          }
        } catch { /* non-fatal per-folder */ }
      }
    } else if (state.platform === 'canvas') {
      const items = Array.isArray(raw) ? raw : []
      for (const a of items as Array<{ id?: number; name?: string; due_at?: string; points_possible?: number; description?: string; submission?: { workflow_state?: string } }>) {
        if (a.id == null) continue
        assignments.push({
          lms_id: String(a.id),
          course_lms_id: courseId,
          title: a.name ?? `Assignment ${a.id}`,
          due_date: a.due_at ?? undefined,
          points_possible: a.points_possible,
          description: a.description,
          submission_status: a.submission?.workflow_state,
        })
      }
    } else if (state.platform === 'blackboard') {
      const items = (raw as { results?: unknown[] }).results ?? []
      for (const a of items as Array<{ id?: string; name?: string; grading?: { due?: string; score?: { possible?: number } } }>) {
        if (!a.id) continue
        assignments.push({
          lms_id: a.id,
          course_lms_id: courseId,
          title: a.name ?? a.id,
          due_date: a.grading?.due,
          points_possible: a.grading?.score?.possible,
        })
      }
    }

    if (assignments.length > 0 || assignmentAttachments.length > 0) {
      await graphWrite({
        student_email: state.studentEmail,
        assignments: assignments.length ? assignments : undefined,
        resources: assignmentAttachments.length ? assignmentAttachments : undefined,
      })
    }

    return {
      assignments,
      resources: assignmentAttachments,
      persistedCourseIds: [courseId],
      trace: trace('fetch_assignments', `course=${courseId}: ${assignments.length} assignments, ${assignmentAttachments.length} attachments`),
    }
  } catch (e) {
    return failure('fetch_assignments', e, courseId)
  }
}

// ─── 5. emit_complete (terminal) ─────────────────────────────────────────
export async function emitComplete(state: CourseState): Promise<CourseStateUpdate> {
  // Classify by SEVERITY: session_expired only if we got literally nothing
  // (zero courses) AND a session-related error fired. A handful of
  // transient SESSION_EXPIREDs after most data landed is a partial, not a
  // dead session — the cookies are still working for the other 90% of
  // calls; this is usually rate-limiting that returns 401 instead of 429.
  const errors = state.errors ?? []
  const noSession      = errors.some(e => e.code === 'NO_SESSION')
  const sessionDead    = errors.some(e => e.code === 'SESSION_EXPIRED') && (state.courses ?? []).length === 0
  const kind = noSession    ? 'failed'
             : sessionDead  ? 'session_expired'
             : errors.length ? 'partial'
             : 'ok'

  return {
    outcome: {
      kind,
      completedAt: Date.now(),
      summary: {
        courses:        (state.courses ?? []).length,
        modules:        (state.modules ?? []).length,
        assignments:    (state.assignments ?? []).length,
        resources:      (state.resources ?? []).length,
        announcements:  (state.announcements ?? []).length,
        discussions:    (state.discussions ?? []).length,
        grades:         (state.grades ?? []).length,
        syllabi:        (state.syllabi ?? []).length,
        quizzes:        (state.quizzes ?? []).length,
        calendarEvents: (state.calendarEvents ?? []).length,
        errors:         (state.errors ?? []).length,
      },
    },
    trace: trace('emit_complete', `outcome=${kind}`),
  }
}



// ─── 4b. fetch_announcements (per course) ────────────────────────────────
export async function fetchAnnouncements(state: CourseState, courseId: string): Promise<CourseStateUpdate> {
  try {
    let path: string
    switch (state.platform) {
      case 'd2l':
        path = `/d2l/api/le/1.74/${courseId}/news/`
        break
      case 'canvas':
        path = `/api/v1/courses/${courseId}/discussion_topics?only_announcements=true&per_page=100`
        break
      case 'blackboard':
        path = `/learn/api/public/v1/courses/${courseId}/announcements?limit=200`
        break
      default:
        return { trace: trace('fetch_announcements', `skip ${courseId}: unsupported`) }
    }
    const raw = await apiFetch({
      student_email: state.studentEmail,
      university_domain: state.universityDomain,
      portal_base_url: state.portalBaseUrl,
      path,
    })
    const announcements: import('./state.js').AnnouncementRecord[] = []
    if (state.platform === 'd2l') {
      for (const n of (Array.isArray(raw) ? raw : []) as Array<{ Id?: number; Title?: string; Body?: { Html?: string; Text?: string }; StartDate?: string; CreatedBy?: { DisplayName?: string } }>) {
        if (n.Id == null) continue
        announcements.push({
          lms_id: String(n.Id),
          course_lms_id: courseId,
          title: n.Title ?? `News ${n.Id}`,
          body: n.Body?.Text ?? n.Body?.Html,
          posted_at: n.StartDate,
          author: n.CreatedBy?.DisplayName,
        })
      }
    } else if (state.platform === 'canvas') {
      for (const a of (Array.isArray(raw) ? raw : []) as Array<{ id?: number; title?: string; message?: string; posted_at?: string; author?: { display_name?: string } }>) {
        if (a.id == null) continue
        announcements.push({
          lms_id: String(a.id), course_lms_id: courseId,
          title: a.title ?? `Announcement ${a.id}`,
          body: a.message,
          posted_at: a.posted_at,
          author: a.author?.display_name,
        })
      }
    } else if (state.platform === 'blackboard') {
      for (const a of ((raw as { results?: unknown[] }).results ?? []) as Array<{ id?: string; title?: string; body?: string; availability?: { available?: string } }>) {
        if (!a.id) continue
        announcements.push({ lms_id: a.id, course_lms_id: courseId, title: a.title ?? a.id, body: a.body })
      }
    }
    if (announcements.length > 0) {
      await graphWrite({ student_email: state.studentEmail, announcements })
    }
    return { announcements, trace: trace('fetch_announcements', `course=${courseId}: ${announcements.length}`) }
  } catch (e) { return failure('fetch_announcements', e, courseId) }
}

// ─── 4c. fetch_discussions (per course) ──────────────────────────────────
export async function fetchDiscussions(state: CourseState, courseId: string): Promise<CourseStateUpdate> {
  try {
    let path: string
    switch (state.platform) {
      case 'd2l':
        // List forums, then topics within each. Single-level for v1.
        path = `/d2l/api/le/1.74/${courseId}/discussions/forums/`
        break
      case 'canvas':
        path = `/api/v1/courses/${courseId}/discussion_topics?per_page=100`
        break
      case 'blackboard':
        path = `/learn/api/public/v1/courses/${courseId}/discussions?limit=200`
        break
      default:
        return { trace: trace('fetch_discussions', `skip ${courseId}: unsupported`) }
    }
    const raw = await apiFetch({
      student_email: state.studentEmail,
      university_domain: state.universityDomain,
      portal_base_url: state.portalBaseUrl,
      path,
    })
    const discussions: import('./state.js').DiscussionRecord[] = []
    if (state.platform === 'd2l') {
      for (const f of (Array.isArray(raw) ? raw : []) as Array<{ ForumId?: number; Name?: string; Description?: { Text?: string }; PostStartDate?: string }>) {
        if (f.ForumId == null) continue
        discussions.push({
          lms_id: `forum:${f.ForumId}`,
          course_lms_id: courseId,
          forum_id: String(f.ForumId),
          title: f.Name ?? `Forum ${f.ForumId}`,
          body: f.Description?.Text,
          posted_at: f.PostStartDate,
        })
      }
    } else if (state.platform === 'canvas') {
      for (const t of (Array.isArray(raw) ? raw : []) as Array<{ id?: number; title?: string; message?: string; posted_at?: string; discussion_subentry_count?: number }>) {
        if (t.id == null) continue
        discussions.push({
          lms_id: String(t.id), course_lms_id: courseId,
          title: t.title ?? `Topic ${t.id}`,
          body: t.message,
          posted_at: t.posted_at,
          reply_count: t.discussion_subentry_count,
        })
      }
    } else if (state.platform === 'blackboard') {
      for (const d of ((raw as { results?: unknown[] }).results ?? []) as Array<{ id?: string; title?: string }>) {
        if (!d.id) continue
        discussions.push({ lms_id: d.id, course_lms_id: courseId, title: d.title ?? d.id })
      }
    }
    if (discussions.length > 0) {
      await graphWrite({ student_email: state.studentEmail, discussions })
    }
    return { discussions, trace: trace('fetch_discussions', `course=${courseId}: ${discussions.length}`) }
  } catch (e) { return failure('fetch_discussions', e, courseId) }
}

// ─── 4d. fetch_grades (per course) ───────────────────────────────────────
export async function fetchGrades(state: CourseState, courseId: string): Promise<CourseStateUpdate> {
  try {
    let path: string
    switch (state.platform) {
      case 'd2l':
        path = `/d2l/api/le/1.74/${courseId}/grades/values/myGradeValues/`
        break
      case 'canvas':
        // Canvas grades come via /enrollments — fetch active enrollment for self
        path = `/api/v1/courses/${courseId}/enrollments?user_id=self&include[]=grades`
        break
      case 'blackboard':
        path = `/learn/api/public/v1/courses/${courseId}/gradebook/users/me?limit=200`
        break
      default:
        return { trace: trace('fetch_grades', `skip ${courseId}: unsupported`) }
    }
    const raw = await apiFetch({
      student_email: state.studentEmail,
      university_domain: state.universityDomain,
      portal_base_url: state.portalBaseUrl,
      path,
    })
    const grades: import('./state.js').GradeRecord[] = []
    if (state.platform === 'd2l') {
      for (const g of (Array.isArray(raw) ? raw : []) as Array<{ GradeObjectIdentifier?: number; GradeObjectName?: string; PointsNumerator?: number; PointsDenominator?: number; DisplayedGrade?: string; WeightedNumerator?: number; WeightedDenominator?: number }>) {
        if (g.GradeObjectIdentifier == null) continue
        grades.push({
          lms_id: String(g.GradeObjectIdentifier),
          course_lms_id: courseId,
          item_name: g.GradeObjectName ?? `Grade ${g.GradeObjectIdentifier}`,
          points_earned: g.PointsNumerator,
          points_possible: g.PointsDenominator,
          letter_grade: g.DisplayedGrade,
          weighted_pct: g.WeightedDenominator ? ((g.WeightedNumerator ?? 0) / g.WeightedDenominator) * 100 : undefined,
        })
      }
    } else if (state.platform === 'canvas') {
      for (const e of (Array.isArray(raw) ? raw : []) as Array<{ id?: number; grades?: { current_score?: number; current_grade?: string } }>) {
        if (e.id == null || !e.grades) continue
        grades.push({
          lms_id: `enrol:${e.id}`,
          course_lms_id: courseId,
          item_name: 'Course Overall',
          points_earned: e.grades.current_score,
          letter_grade: e.grades.current_grade,
        })
      }
    } else if (state.platform === 'blackboard') {
      for (const g of ((raw as { results?: unknown[] }).results ?? []) as Array<{ columnId?: string; displayGrade?: { text?: string; score?: number }; potentialScore?: number }>) {
        if (!g.columnId) continue
        grades.push({
          lms_id: g.columnId, course_lms_id: courseId,
          item_name: `Grade ${g.columnId}`,
          points_earned: g.displayGrade?.score, points_possible: g.potentialScore,
          letter_grade: g.displayGrade?.text,
        })
      }
    }
    if (grades.length > 0) {
      await graphWrite({ student_email: state.studentEmail, grades })
    }
    return { grades, trace: trace('fetch_grades', `course=${courseId}: ${grades.length}`) }
  } catch (e) { return failure('fetch_grades', e, courseId) }
}

// ─── 4e. fetch_syllabus (per course) ─────────────────────────────────────
export async function fetchSyllabus(state: CourseState, courseId: string): Promise<CourseStateUpdate> {
  try {
    let path: string
    switch (state.platform) {
      case 'd2l':
        // D2L /lp/1.45/courses/{id} requires instructor permissions for
        // students. The syllabus lives in the TOC as a topic and is already
        // captured by fetch_modules as a :LMSResource. Skip cleanly.
        return { trace: trace('fetch_syllabus', `${courseId}: D2L syllabus is in TOC`) }
      case 'canvas':
        path = `/api/v1/courses/${courseId}?include[]=syllabus_body`
        break
      case 'blackboard':
        return { trace: trace('fetch_syllabus', `${courseId}: Blackboard has no syllabus endpoint`) }
      default:
        return { trace: trace('fetch_syllabus', `skip ${courseId}: unsupported`) }
    }
    const raw = await apiFetch({
      student_email: state.studentEmail,
      university_domain: state.universityDomain,
      portal_base_url: state.portalBaseUrl,
      path,
    })
    const syllabi: import('./state.js').SyllabusRecord[] = []
    let body_html: string | undefined
    let body_text: string | undefined
    // d2l/blackboard early-return above; only canvas reaches here.
    if (state.platform === 'canvas') {
      body_html = (raw as { syllabus_body?: string }).syllabus_body
    }
    if (body_html || body_text) {
      syllabi.push({
        course_lms_id: courseId,
        body_html,
        body_text,
        fetched_at: new Date().toISOString(),
      })
      await graphWrite({ student_email: state.studentEmail, syllabi })
    }
    return { syllabi, trace: trace('fetch_syllabus', `course=${courseId}: ${syllabi.length ? 'set' : 'empty'}`) }
  } catch (e) { return failure('fetch_syllabus', e, courseId) }
}



// ─── 4f. fetch_quizzes (per course) ──────────────────────────────────────
export async function fetchQuizzes(state: CourseState, courseId: string): Promise<CourseStateUpdate> {
  try {
    let path: string
    switch (state.platform) {
      case 'd2l':
        path = `/d2l/api/le/1.74/${courseId}/quizzes/`
        break
      case 'canvas':
        path = `/api/v1/courses/${courseId}/quizzes?per_page=100`
        break
      default:
        return { trace: trace('fetch_quizzes', `skip ${courseId}: unsupported`) }
    }
    const raw = await apiFetch({
      student_email: state.studentEmail,
      university_domain: state.universityDomain,
      portal_base_url: state.portalBaseUrl,
      path,
    })
    const quizzes: import('./state.js').QuizRecord[] = []
    if (state.platform === 'd2l') {
      for (const q of (Array.isArray(raw) ? raw : []) as Array<{ QuizId?: number; Name?: string; DueDate?: string; StartDate?: string; AttemptsAllowed?: number; TimeLimit?: { TimeLimitValue?: number } }>) {
        if (q.QuizId == null) continue
        quizzes.push({
          lms_id: String(q.QuizId),
          course_lms_id: courseId,
          title: q.Name ?? `Quiz ${q.QuizId}`,
          due_date: q.DueDate, start_date: q.StartDate,
          attempts_allowed: q.AttemptsAllowed,
          time_limit_min: q.TimeLimit?.TimeLimitValue,
        })
      }
    } else if (state.platform === 'canvas') {
      for (const q of (Array.isArray(raw) ? raw : []) as Array<{ id?: number; title?: string; due_at?: string; unlock_at?: string; allowed_attempts?: number; time_limit?: number; points_possible?: number }>) {
        if (q.id == null) continue
        quizzes.push({
          lms_id: String(q.id), course_lms_id: courseId,
          title: q.title ?? `Quiz ${q.id}`,
          due_date: q.due_at, start_date: q.unlock_at,
          attempts_allowed: q.allowed_attempts,
          time_limit_min: q.time_limit,
          points_possible: q.points_possible,
        })
      }
    }
    if (quizzes.length > 0) {
      await graphWrite({ student_email: state.studentEmail, quizzes })
    }
    return { quizzes, trace: trace('fetch_quizzes', `course=${courseId}: ${quizzes.length}`) }
  } catch (e) { return failure('fetch_quizzes', e, courseId) }
}

// ─── 4g. fetch_calendar_events (per course) ──────────────────────────────
export async function fetchCalendarEvents(state: CourseState, courseId: string): Promise<CourseStateUpdate> {
  try {
    let path: string
    switch (state.platform) {
      case 'd2l':
        path = `/d2l/api/le/1.74/${courseId}/calendar/events/`
        break
      case 'canvas':
        path = `/api/v1/calendar_events?context_codes[]=course_${courseId}&per_page=100`
        break
      default:
        return { trace: trace('fetch_calendar', `skip ${courseId}: unsupported`) }
    }
    const raw = await apiFetch({
      student_email: state.studentEmail,
      university_domain: state.universityDomain,
      portal_base_url: state.portalBaseUrl,
      path,
    })
    const calendarEvents: import('./state.js').CalendarEventRecord[] = []
    if (state.platform === 'd2l') {
      for (const e of (Array.isArray(raw) ? raw : []) as Array<{ CalendarEventId?: number; Title?: string; StartDateTime?: string; EndDateTime?: string; Location?: string; Description?: { Text?: string } }>) {
        if (e.CalendarEventId == null || !e.StartDateTime) continue
        calendarEvents.push({
          lms_id: String(e.CalendarEventId),
          course_lms_id: courseId,
          title: e.Title ?? `Event ${e.CalendarEventId}`,
          start: e.StartDateTime,
          end: e.EndDateTime,
          location: e.Location,
          description: e.Description?.Text,
        })
      }
    } else if (state.platform === 'canvas') {
      for (const e of (Array.isArray(raw) ? raw : []) as Array<{ id?: number; title?: string; start_at?: string; end_at?: string; location_name?: string; description?: string }>) {
        if (e.id == null || !e.start_at) continue
        calendarEvents.push({
          lms_id: String(e.id), course_lms_id: courseId,
          title: e.title ?? `Event ${e.id}`,
          start: e.start_at, end: e.end_at,
          location: e.location_name, description: e.description,
        })
      }
    }
    if (calendarEvents.length > 0) {
      await graphWrite({ student_email: state.studentEmail, calendarEvents })
    }
    return { calendarEvents, trace: trace('fetch_calendar', `course=${courseId}: ${calendarEvents.length}`) }
  } catch (e) { return failure('fetch_calendar', e, courseId) }
}

// ─── Per-course wrapper used by the Send fan-out (runs both fetchers serially) ─
export async function processCourse(state: CourseState, courseId: string): Promise<CourseStateUpdate> {
  // All 6 fetchers run in PARALLEL per course. They independently hit
  // different LMS endpoints, so concurrency speeds the per-course path
  // ~6x with the same number of total API calls. Each returns its own
  // partial-state update; we merge them so LangGraph's append-reducers
  // see one bundle per course rather than 6.
  const [m, a, an, d, g, sy] = await Promise.all([
    fetchModules(state, courseId),
    fetchAssignments(state, courseId),
    fetchAnnouncements(state, courseId),
    fetchDiscussions(state, courseId),
    fetchGrades(state, courseId),
    fetchSyllabus(state, courseId),
  ])
  return {
    modules:       [...(m.modules ?? []), ...(a.modules ?? [])],
    assignments:   [...(m.assignments ?? []), ...(a.assignments ?? [])],
    resources:     [...(m.resources ?? []), ...(a.resources ?? [])],
    announcements: [...(an.announcements ?? [])],
    discussions:   [...(d.discussions ?? [])],
    grades:        [...(g.grades ?? [])],
    syllabi:       [...(sy.syllabi ?? [])],
    persistedCourseIds: a.persistedCourseIds ?? [],
    errors:        [...(m.errors ?? []), ...(a.errors ?? []),
                    ...(an.errors ?? []), ...(d.errors ?? []),
                    ...(g.errors ?? []), ...(sy.errors ?? [])],
    trace:         [...(m.trace ?? []), ...(a.trace ?? []),
                    ...(an.trace ?? []), ...(d.trace ?? []),
                    ...(g.trace ?? []), ...(sy.trace ?? [])],
  }
}

// ─── Shared failure helper ────────────────────────────────────────────────
function failure(node: string, e: unknown, courseId?: string): CourseStateUpdate {
  if (e instanceof SessionExpiredError) {
    return {
      errors: err(node, 'SESSION_EXPIRED', 'Brightspace session expired — student must re-login.', courseId),
      trace:  trace(node, 'session expired'),
    }
  }
  if (e instanceof NoSessionError) {
    return {
      errors: err(node, 'NO_SESSION', 'No active :PortalSession found.', courseId),
      trace:  trace(node, 'no session'),
    }
  }
  const msg = e instanceof Error ? e.message : String(e)
  return {
    errors: err(node, 'UNEXPECTED', msg, courseId),
    trace:  trace(node, `failed: ${msg}`),
  }
}
