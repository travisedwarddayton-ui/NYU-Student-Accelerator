/**
 * Page snapshots for LoginGraph classifier + integration tests.
 *
 * Each fixture mirrors a real page we've seen in production. NYU snapshots
 * are from the actual agent logs captured during the Duo-MFA bug
 * investigation. Microsoft / Okta snapshots are the canonical pages those
 * IdPs render — selectors and body strings cribbed from server.ts which has
 * been driving these for months.
 */
import type { PageSnapshot } from './mock-page.js'

// ─── Microsoft Entra ID ────────────────────────────────────────────────

export const msUsernameForm: PageSnapshot = {
  url: 'https://login.microsoftonline.com/665be5ef-3fc6-401b-b6c4-401a9d9c7b72/saml2?SAMLRequest=abc',
  title: 'Sign in to your account',
  bodyText: 'Sign in Use your email, phone, or Skype.',
  presentSelectors: ['input[name="loginfmt"]', '#i0116'],
}

export const msPasswordForm: PageSnapshot = {
  url: 'https://login.microsoftonline.com/665be5ef-3fc6-401b-b6c4-401a9d9c7b72/login',
  title: 'Sign in to your account',
  bodyText: 'Enter password',
  presentSelectors: ['input[name="passwd"]', '#i0118'],
}

// ── The bug we just shipped a fix for: Microsoft's SPA mounts BOTH inputs ─
// Real Microsoft tenants (NYU is the documented case) keep both `loginfmt`
// and `passwd` inputs in the DOM with visibility toggled between them.
// Selector presence ALONE can't distinguish the steps; the classifier MUST
// use body text. These fixtures model that overlap so a regression in the
// disambiguation logic fails a test instead of locking a real account.

export const msUsernameFormWithGhostPasswd: PageSnapshot = {
  // URL of the SAML2 entry — same one NYU served in the real failure log.
  url: 'https://login.microsoftonline.com/665be5ef-3fc6-401b-b6c4-401a9d9c7b72/saml2?SAMLRequest=abc&RelayState=e2s1',
  title: 'Sign in to your account',
  // This is verbatim the body text Microsoft showed during the live NYU
  // failure — extracted from the agents log "password_rejected body snippet"
  // diagnostic. The visible step is the USERNAME step (Microsoft is asking
  // for the email), but the passwd input is also mounted in the DOM.
  bodyText: 'Sign in Enter a valid email address, phone number, or Skype name. ' +
            'Forgotten or expired password? ATTENTION: Do not use your personal email. ' +
            'Sign in with your NetID followed by @nyu.edu (NetID@nyu.edu), then your NYU password. ' +
            'Need Help? Review troubleshooting tips. Use your email, phone, or Skype.',
  presentSelectors: ['input[name="loginfmt"]', '#i0116', 'input[name="passwd"]', '#i0118'],
}

export const msPasswordFormWithGhostLoginfmt: PageSnapshot = {
  url: 'https://login.microsoftonline.com/665be5ef-3fc6-401b-b6c4-401a9d9c7b72/login',
  title: 'Sign in to your account',
  // Verbatim shape Microsoft shows once the username step has succeeded —
  // greets the user back and asks for password. loginfmt is still mounted.
  bodyText: 'ksm6079@nyu.edu Welcome back. Enter password. Forgotten my password ' +
            'Sign in with another account',
  presentSelectors: ['input[name="loginfmt"]', '#i0116', 'input[name="passwd"]', '#i0118'],
}

export const msKmsiPage: PageSnapshot = {
  url: 'https://login.microsoftonline.com/common/login',
  title: 'Stay signed in?',
  bodyText: 'Stay signed in? Do this to reduce the number of times you are asked to sign in. Don\'t show this again',
  presentSelectors: ['#KmsiCheckboxField'],
}

/** NYU's actual Duo Push page — taken verbatim from the failing login log. */
export const nyuDuoMfaPage: PageSnapshot = {
  url: 'https://login.microsoftonline.com/665be5ef-3fc6-401b-b6c4-401a9d9c7b72/login',
  title: 'Sign in to your account',
  bodyText: 'ksm6079@nyu.edu Verify your identity Approve with MFA (Duo) You will be ' +
            'redirected to complete sign-in More information Are your verification ' +
            'methods current? Check at https://aka.ms/mfasetup ATTENTION: Do not use ' +
            'your personal email. Sign in with your NetID followed by @nyu.edu',
  presentSelectors: [],
}

export const msAuthenticatorMfaPage: PageSnapshot = {
  url: 'https://login.microsoftonline.com/common/login',
  title: 'Approve sign in request',
  bodyText: 'Approve sign-in request We sent a notification to your Microsoft Authenticator app. ' +
            'Open the app and approve the request to sign in. Check your phone.',
  presentSelectors: [],
}

export const msInvalidCreds: PageSnapshot = {
  url: 'https://login.microsoftonline.com/common/login',
  title: 'Sign in to your account',
  bodyText: 'Your account or password is incorrect. If you don\'t remember your password, reset it now.',
  presentSelectors: ['input[name="loginfmt"]', '#i0116'],
}

// ─── Okta ───────────────────────────────────────────────────────────────

export const oktaUsernameForm: PageSnapshot = {
  url: 'https://utampa.okta.com/login/login.htm',
  title: 'Okta — Sign In',
  bodyText: 'Sign In Username Password',
  presentSelectors: ['input[name="identifier"]'],
}

export const oktaPasswordForm: PageSnapshot = {
  url: 'https://utampa.okta.com/signin/verify/okta/password',
  title: 'Okta — Verify with your password',
  bodyText: 'Verify with your password',
  presentSelectors: ['input[name="credentials.passcode"]'],
}

export const oktaPushMfaPage: PageSnapshot = {
  url: 'https://utampa.okta.com/signin/verify/okta/push',
  title: 'Okta — Verify it\'s you',
  bodyText: 'Open the Okta Verify app on your mobile device and tap Yes to confirm. ' +
            'Get a push notification.',
  presentSelectors: [],
}

export const oktaSmsCodeEntry: PageSnapshot = {
  url: 'https://utampa.okta.com/signin/verify/okta/sms',
  title: 'Okta — Verify with SMS',
  bodyText: 'Enter the code we sent to your phone Check your text messages',
  presentSelectors: ['input[name="credentials.passcode"]'],
}

export const oktaSmsFactorSelect: PageSnapshot = {
  url: 'https://utampa.okta.com/signin/verify',
  title: 'Okta — Verify it\'s you',
  bodyText: 'Send a code via SMS Verify with your phone',
  presentSelectors: [],
}

export const oktaInvalidCreds: PageSnapshot = {
  url: 'https://utampa.okta.com/signin/verify/okta/password',
  title: 'Okta — Verify with your password',
  bodyText: 'Unable to sign in — password is incorrect',
  presentSelectors: ['input[name="credentials.passcode"]'],
}

// ─── Generic / Shibboleth / portal-landed / unknown ────────────────────

export const shibLoginForm: PageSnapshot = {
  url: 'https://shibboleth.example.edu/idp/profile/SAML2/Redirect/SSO',
  title: 'Shibboleth IdP — Login',
  bodyText: 'Sign in to access your account',
  presentSelectors: ['input[type="text"][name*="user" i]', 'input[type="password"]', 'input[name="username"]'],
}

export const genericLoginForm: PageSnapshot = {
  url: 'https://portal.example.edu/login',
  title: 'Portal Login',
  bodyText: 'Username Password Sign In',
  presentSelectors: ['input[type="email"]', 'input[type="password"]'],
}

export const portalLandedPage: PageSnapshot = {
  url: 'https://brightspace.nyu.edu/d2l/home',
  title: 'NYU Brightspace — Home',
  bodyText: 'Welcome to Brightspace My Courses Announcements Calendar',
  presentSelectors: [],
}

/**
 * "Truly unknown" — has a password input but doesn't match any known IdP
 * pattern (no Microsoft loginfmt, no Okta identifier, no generic username
 * field). The classifier should NOT call this portal_landed (a password
 * field is present) nor any of the known forms. It should be 'unknown' so
 * the retry budget eventually fires.
 */
export const unknownPage: PageSnapshot = {
  url: 'https://something.weird/page',
  title: 'Untitled',
  bodyText: 'Login required',
  presentSelectors: ['input[type="password"]'],   // pwd field but no matching user field
}

export const redirectInFlight: PageSnapshot = {
  url: 'https://login.microsoftonline.com/.../redirect',
  title: '',
  bodyText: '',
  presentSelectors: [],
  readyState: 'loading',
}
