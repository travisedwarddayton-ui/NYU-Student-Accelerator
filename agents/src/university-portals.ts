/**
 * University domain → portals to capture after SSO login.
 *
 * The first portal in each array is the primary login target.
 * Subsequent portals are visited post-login to capture cookies via SSO auto-auth.
 */

export interface PortalDef {
  domain: string   // e.g. "brightspace.nyu.edu" — used as Neo4j university_domain key
  url: string      // entry URL for this portal
  name: string     // human-readable label
}

export const UNIVERSITY_PORTALS: Record<string, PortalDef[]> = {
  'nyu.edu': [
    { domain: 'brightspace.nyu.edu', url: 'https://brightspace.nyu.edu', name: 'Brightspace' },
    { domain: 'albert.nyu.edu', url: 'https://albert.nyu.edu/albert_index.html', name: 'Albert' },
  ],
  'asu.edu': [
    { domain: 'canvas.asu.edu', url: 'https://canvas.asu.edu', name: 'Canvas' },
    { domain: 'my.asu.edu', url: 'https://my.asu.edu', name: 'MyASU' },
  ],
  'uw.edu': [
    { domain: 'canvas.uw.edu', url: 'https://canvas.uw.edu', name: 'Canvas' },
    { domain: 'myuw.uw.edu', url: 'https://my.uw.edu', name: 'MyUW' },
  ],
  'fiu.edu': [
    { domain: 'canvas.fiu.edu', url: 'https://canvas.fiu.edu', name: 'Canvas' },
    { domain: 'my.fiu.edu', url: 'https://my.fiu.edu', name: 'MyFIU' },
  ],
  'ucf.edu': [
    { domain: 'webcourses.ucf.edu', url: 'https://webcourses.ucf.edu', name: 'Webcourses' },
    { domain: 'my.ucf.edu', url: 'https://my.ucf.edu', name: 'MyUCF' },
  ],
  'tamu.edu': [
    { domain: 'canvas.tamu.edu', url: 'https://canvas.tamu.edu', name: 'Canvas' },
    { domain: 'howdy.tamu.edu', url: 'https://howdy.tamu.edu', name: 'Howdy' },
  ],
  'osu.edu': [
    { domain: 'osu.instructure.com', url: 'https://osu.instructure.com', name: 'Carmen Canvas' },
    { domain: 'my.osu.edu', url: 'https://my.osu.edu', name: 'BuckeyeLink' },
  ],
  'psu.edu': [
    { domain: 'canvas.psu.edu', url: 'https://canvas.psu.edu', name: 'Canvas' },
    { domain: 'lionpath.psu.edu', url: 'https://lionpath.psu.edu', name: 'LionPATH' },
  ],
  'wgu.edu': [
    { domain: 'my.wgu.edu', url: 'https://my.wgu.edu', name: 'WGU Portal' },
  ],
  'heritage.edu': [
    { domain: 'portal.heritage.edu', url: 'https://portal.heritage.edu', name: 'Heritage Portal' },
  ],
  'ut.edu': [
    { domain: 'utampa.instructure.com', url: 'https://utampa.instructure.com', name: 'SpartanLearn (Canvas)' },
    { domain: 'utampa.okta.com', url: 'https://utampa.okta.com', name: 'MyUTampa (Okta SSO)' },
    { domain: 'outlook.office.com', url: 'https://outlook.office.com/mail', name: 'Outlook (UT email)' },
    { domain: 'wd1-student.myworkdaysite.com', url: 'https://wd1-student.myworkdaysite.com/utampa', name: 'Workday Student' },
  ],
}

/**
 * Returns the portal list for a university, or a single-entry fallback for unknown schools.
 */
export function getUniversityPortals(universityDomain: string): PortalDef[] {
  return UNIVERSITY_PORTALS[universityDomain] ?? [
    { domain: universityDomain, url: `https://portal.${universityDomain}`, name: 'Portal' },
  ]
}

/**
 * Schools where the student email domain differs from the OAuth/marketing domain.
 * E.g. UT students sign in as `<user>@spartans.ut.edu` even though the school is `ut.edu`.
 * If a school isn't listed here, the OAuth domain is used directly.
 */
const STUDENT_EMAIL_DOMAIN_OVERRIDES: Record<string, string> = {
  'ut.edu': 'spartans.ut.edu',
}

export function getStudentEmailDomain(universityDomain: string): string {
  return STUDENT_EMAIL_DOMAIN_OVERRIDES[universityDomain] ?? universityDomain
}
