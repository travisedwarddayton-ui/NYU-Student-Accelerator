/**
 * Unit tests for walkD2lStructure — the Safety Net C content walker.
 *
 * Pins the discovery + idempotency contract:
 *   1. Topics with TopicId become LMSResource records anchored to their parent module
 *   2. Sub-modules with ModuleId become LMSModule records and (if inline Structure
 *      is present) their leaves are captured in the same pass
 *   3. Duplicate Topics are dropped via seenResourceIds — re-running the same
 *      input produces no additional writes
 *   4. Depth is capped so a runaway nested structure can't fan out unboundedly
 *   5. Unknown TypeIdentifier values fall through to 'file' (forward-compat)
 *   6. URLs are passed through toAbsoluteUrl (no double-prefix regression)
 *   7. ContentObjects missing both TopicId and ModuleId are ignored, not crashed
 */

import { describe, expect, it } from 'vitest'
import { walkD2lStructure, classifyTopic, type WalkD2lStructureCtx } from '../course-graph/nodes.js'
import type { ModuleRecord, ResourceRecord } from '../course-graph/state.js'

function newCtx(overrides: Partial<WalkD2lStructureCtx> = {}): WalkD2lStructureCtx {
  return {
    courseId: '503010',
    portalBaseUrl: 'https://brightspace.nyu.edu',
    seenResourceIds: new Set<string>(),
    modules: [] as ModuleRecord[],
    resources: [] as ResourceRecord[],
    ...overrides,
  }
}

describe('walkD2lStructure', () => {
  it('captures a flat list of Topics under their parent module', () => {
    const ctx = newCtx()
    walkD2lStructure(
      [
        { TopicId: 111, Title: 'Syllabus.pdf', TypeIdentifier: 'File', Url: '/content/enforced/503010-X/syllabus.pdf' },
        { TopicId: 112, Title: 'Reading link',  TypeIdentifier: 'Link', Url: 'https://example.org/reading' },
      ],
      'mod42', 0, ctx,
    )
    expect(ctx.resources).toHaveLength(2)
    expect(ctx.resources[0]).toMatchObject({
      resource_id: 'd2l:503010:topic:111',
      module_lms_id: 'mod42',
      title: 'Syllabus.pdf',
      url: 'https://brightspace.nyu.edu/content/enforced/503010-X/syllabus.pdf',
      resource_type: 'file', // "File" doesn't contain "pdf", so classifier returns 'file'
    })
    expect(ctx.resources[1]).toMatchObject({
      resource_id: 'd2l:503010:topic:112',
      url: 'https://example.org/reading',  // absolute URL passes through
      resource_type: 'link',
    })
  })

  it('recurses one level into an inline Structure (sub-module → topics)', () => {
    const ctx = newCtx()
    walkD2lStructure(
      [
        {
          ModuleId: 555, Title: 'Week 5 — Quantifiers',
          Structure: [
            { TopicId: 5501, Title: 'lecture5.pdf', TypeIdentifier: 'File', Url: '/x.pdf' },
            { TopicId: 5502, Title: 'practice', TypeIdentifier: 'Link', Url: 'https://drill.example.org/' },
          ],
        },
      ],
      'parentMod', 0, ctx,
    )
    expect(ctx.modules).toHaveLength(1)
    expect(ctx.modules[0]).toMatchObject({
      lms_id: '555',
      title: 'Week 5 — Quantifiers',
    })
    expect(ctx.resources).toHaveLength(2)
    // Sub-module's topics anchor to the sub-module, NOT the original parent
    expect(ctx.resources.map(r => r.module_lms_id)).toEqual(['555', '555'])
  })

  it('drops duplicate TopicIds within a single walk', () => {
    const ctx = newCtx()
    walkD2lStructure(
      [
        { TopicId: 1, Title: 'A.pdf', TypeIdentifier: 'File', Url: '/a.pdf' },
        { TopicId: 1, Title: 'duplicate', TypeIdentifier: 'File', Url: '/a.pdf' },
      ],
      'mod1', 0, ctx,
    )
    expect(ctx.resources).toHaveLength(1)
  })

  it('drops a TopicId already seen by an earlier safety net (idempotency)', () => {
    const seen = new Set<string>(['d2l:503010:topic:999'])
    const ctx = newCtx({ seenResourceIds: seen })
    walkD2lStructure(
      [{ TopicId: 999, Title: 'already-captured', TypeIdentifier: 'File', Url: '/a.pdf' }],
      'mod1', 0, ctx,
    )
    expect(ctx.resources).toHaveLength(0)
  })

  it('does not duplicate a sub-Module already in the modules list', () => {
    const ctx = newCtx({
      modules: [{ lms_id: '777', course_lms_id: '503010', title: 'existing', position: 1 }],
    })
    walkD2lStructure(
      [{ ModuleId: 777, Title: 'rediscovered', Structure: [] }],
      'parent', 0, ctx,
    )
    expect(ctx.modules).toHaveLength(1)
    expect(ctx.modules[0].title).toBe('existing') // we don't overwrite
  })

  it('respects maxDepth — runaway nesting cannot fan out unboundedly', () => {
    // Build a 5-level deep nested structure. With default maxDepth=2,
    // levels 0,1,2 walk; level 3+ ignored.
    const deepStruct = (id: number, depth: number): unknown =>
      depth === 0
        ? { TopicId: id, Title: `leaf${id}`, TypeIdentifier: 'File', Url: `/leaf${id}.pdf` }
        : { ModuleId: id, Title: `mod${id}`, Structure: [deepStruct(id * 10, depth - 1)] }

    const ctx = newCtx()
    walkD2lStructure([deepStruct(1, 5)], 'root', 0, ctx)
    // Depth 0: root mod 1.  Depth 1: mod 10.  Depth 2: mod 100. Depth 3: STOP.
    // Modules captured: 1, 10, 100  (3).  Topics captured: 0 (the leaf is at depth 5).
    expect(ctx.modules).toHaveLength(3)
    expect(ctx.resources).toHaveLength(0)
  })

  it('walks deeper when ctx.maxDepth is raised — supports per-instance tuning', () => {
    const deepStruct = (id: number, depth: number): unknown =>
      depth === 0
        ? { TopicId: id, Title: `leaf${id}`, TypeIdentifier: 'File', Url: `/leaf${id}.pdf` }
        : { ModuleId: id, Title: `mod${id}`, Structure: [deepStruct(id * 10, depth - 1)] }

    const ctx = newCtx({ maxDepth: 5 })
    walkD2lStructure([deepStruct(1, 5)], 'root', 0, ctx)
    expect(ctx.resources).toHaveLength(1) // the leaf at depth 5
  })

  it('classifies unknown TypeIdentifier as "file" (forward-compat)', () => {
    const ctx = newCtx()
    walkD2lStructure(
      [{ TopicId: 1, Title: 'Mystery', TypeIdentifier: 'BrandNewD2LType', Url: '/x' }],
      'm', 0, ctx,
    )
    expect(ctx.resources[0].resource_type).toBe('file')
  })

  it('ignores ContentObjects with neither TopicId nor ModuleId', () => {
    const ctx = newCtx()
    walkD2lStructure(
      [
        {} as unknown,
        { Title: 'garbage' } as unknown,
        { TopicId: 1, Title: 'real', TypeIdentifier: 'File', Url: '/x.pdf' },
      ],
      'm', 0, ctx,
    )
    expect(ctx.resources).toHaveLength(1)
    expect(ctx.modules).toHaveLength(0)
  })

  it('does NOT regress the eduhttps:// URL bug for inline structure entries', () => {
    const ctx = newCtx()
    walkD2lStructure(
      [{ TopicId: 1, Title: 'gdoc',  TypeIdentifier: 'Link', Url: 'https://docs.google.com/document/d/X' }],
      'm', 0, ctx,
    )
    expect(ctx.resources[0].url).toBe('https://docs.google.com/document/d/X')
    expect(ctx.resources[0].url).not.toMatch(/eduhttps:\/\//)
  })

  it('REGRESSION: empty Structure on a sub-module captures the module but no leaves', () => {
    const ctx = newCtx()
    walkD2lStructure(
      [{ ModuleId: 1, Title: 'empty folder', Structure: [] }],
      'm', 0, ctx,
    )
    expect(ctx.modules).toHaveLength(1)
    expect(ctx.resources).toHaveLength(0)
  })
})

describe('classifyTopic', () => {
  it('matches D2L TypeIdentifier substrings, case-insensitive', () => {
    expect(classifyTopic('PDF')).toBe('pdf')
    expect(classifyTopic('AdobePDF')).toBe('pdf')
    expect(classifyTopic('VideoStream')).toBe('video')
    expect(classifyTopic('SelfAssessmentLink')).toBe('link')
    expect(classifyTopic('Page')).toBe('page')
    expect(classifyTopic('File')).toBe('file')
    expect(classifyTopic(undefined)).toBe('file')
    expect(classifyTopic('')).toBe('file')
    expect(classifyTopic('SomeNewType2030')).toBe('file')
  })
})
