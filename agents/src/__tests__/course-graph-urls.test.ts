/**
 * Regression test for the eduhttps:// URL-concatenation bug.
 *
 * Before the fix, fetchModules in course-graph/nodes.ts unconditionally
 * prepended state.portalBaseUrl to t.Url for every D2L Topic. Brightspace
 * returns external Topic Links as already-absolute URLs (Google Sites,
 * Google Docs, off-LMS PDFs), so the prepend produced unfetchable garbage
 * like "https://brightspace.nyu.eduhttps://docs.google.com/...".
 *
 * Net effect on the data: ~40% of LMSResource nodes never got chunked and
 * 87 of 91 link-type resources for one real student were missing chunks.
 *
 * These tests pin toAbsoluteUrl to the contract every caller depends on.
 */

import { describe, expect, it } from 'vitest'
import { toAbsoluteUrl } from '../course-graph/nodes.js'

describe('toAbsoluteUrl', () => {
  const base = 'https://brightspace.nyu.edu'

  it('passes absolute https URLs through unchanged', () => {
    expect(toAbsoluteUrl(base, 'https://docs.google.com/forms/d/e/abc/viewform'))
      .toBe('https://docs.google.com/forms/d/e/abc/viewform')
    expect(toAbsoluteUrl(base, 'https://sites.google.com/nyu.edu/musicfundamentals/unit-3'))
      .toBe('https://sites.google.com/nyu.edu/musicfundamentals/unit-3')
  })

  it('passes absolute http URLs through unchanged', () => {
    expect(toAbsoluteUrl(base, 'http://example.org/foo'))
      .toBe('http://example.org/foo')
  })

  it('resolves D2L relative paths (with leading slash) against the portal base', () => {
    expect(toAbsoluteUrl(base, '/content/enforced/123-COURSE/file.pdf'))
      .toBe('https://brightspace.nyu.edu/content/enforced/123-COURSE/file.pdf')
  })

  it('resolves D2L relative paths without leading slash', () => {
    expect(toAbsoluteUrl(base, 'content/enforced/123/foo.pdf'))
      .toBe('https://brightspace.nyu.edu/content/enforced/123/foo.pdf')
  })

  it('strips trailing slash on the base before joining', () => {
    expect(toAbsoluteUrl('https://brightspace.nyu.edu/', '/foo'))
      .toBe('https://brightspace.nyu.edu/foo')
    expect(toAbsoluteUrl('https://brightspace.nyu.edu///', '/foo'))
      .toBe('https://brightspace.nyu.edu/foo')
  })

  it('handles protocol-relative URLs', () => {
    expect(toAbsoluteUrl(base, '//cdn.example.com/x.js'))
      .toBe('https://cdn.example.com/x.js')
  })

  it('returns undefined for falsy input', () => {
    expect(toAbsoluteUrl(base, undefined)).toBeUndefined()
    expect(toAbsoluteUrl(base, null)).toBeUndefined()
    expect(toAbsoluteUrl(base, '')).toBeUndefined()
  })

  it('REGRESSION: never produces an "eduhttps://" double-prefix', () => {
    const cases = [
      'https://docs.google.com/forms/d/e/abc/viewform?usp=drivesdk',
      'https://sites.google.com/nyu.edu/musicfundamentals/course-content/unit-3-major-keys/major-scale-degrees',
      'https://guides.nyu.edu/chatgpt',
    ]
    for (const u of cases) {
      const out = toAbsoluteUrl(base, u)
      expect(out, `input was ${u}`).not.toMatch(/eduhttps:\/\//)
      expect(out, `input was ${u}`).toBe(u)
    }
  })

  it('case-insensitive on the scheme', () => {
    expect(toAbsoluteUrl(base, 'HTTPS://example.com/x')).toBe('HTTPS://example.com/x')
    expect(toAbsoluteUrl(base, 'Http://example.com/x')).toBe('Http://example.com/x')
  })

  it('REGRESSION: leaves d2l: scheme URLs alone (no double-prefix)', () => {
    // D2L returns its own resource locator scheme for video streams etc.
    // The old code prepended https://brightspace.nyu.edu → produced
    // "https://brightspace.nyu.edud2l:brightspace:content:..." which is
    // unfetchable. Should pass through unchanged.
    const d2l = 'd2l:brightspace:content:us-east-1:4c829df9-d432-4ae3-bf08-363f82e8793c:video:22d38f72'
    expect(toAbsoluteUrl(base, d2l)).toBe(d2l)
  })

  it('leaves any RFC-3986 scheme alone (mailto, file, custom)', () => {
    expect(toAbsoluteUrl(base, 'mailto:prof@nyu.edu')).toBe('mailto:prof@nyu.edu')
    expect(toAbsoluteUrl(base, 'file:///etc/hosts')).toBe('file:///etc/hosts')
    expect(toAbsoluteUrl(base, 'ms-teams://chat')).toBe('ms-teams://chat')
  })
})
