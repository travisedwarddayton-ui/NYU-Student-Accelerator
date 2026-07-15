/**
 * LoginGraph state — typed per docs/engineering/login_graph_design.md §3.
 *
 * Browser Page handles are NOT in this state (not serialisable across
 * checkpoints). They live in the session registry, keyed by sessionId.
 */
import { Annotation } from '@langchain/langgraph'

export type IdpKind =
  | 'microsoft_entra' | 'okta' | 'shibboleth' | 'generic' | 'unknown'

export type PageStateKind =
  | 'ms_username_form'   | 'ms_password_form'  | 'ms_kmsi'
  | 'okta_username_form' | 'okta_password_form' | 'okta_widget'
  | 'shib_login_form'
  | 'generic_login_form'
  | 'duo_selection_required'  // factor-picker page — must click "Approve with MFA (Duo)"
  | 'duo_send_passcode_required'  // Duo prompt with "Send a passcode" button — must click to fire SMS
  | 'duo_sms_code_entry'      // Duo SMS-OTP code-input form (after passcode sent)
  | 'mfa_in_progress'
  | 'login_error'
  | 'redirect_settle'   // intermediate, retry classify after a tick
  | 'portal_landed'
  | 'unknown'

export type MfaKind =
  | 'duo_push' | 'duo_sms' | 'duo_totp'
  | 'okta_push' | 'okta_sms' | 'okta_totp' | 'okta_email'
  | 'authenticator_app'
  | 'unknown'

export type ErrorCode =
  | 'PORTAL_UNREACHABLE'
  | 'INVALID_CREDENTIALS'
  | 'NO_LOGIN_FORM'
  | 'MFA_TIMED_OUT'
  | 'MFA_DENIED'
  | 'REDIRECT_LOOP'
  | 'BROWSER_CRASH'
  | 'UNEXPECTED'

export interface SerializedCookie {
  name: string
  value: string
  domain: string
  path: string
  expires?: number
  httpOnly?: boolean
  secure?: boolean
  sameSite?: string
}

export interface TraceEntry {
  node: string
  at: number
  url: string
  pageState: PageStateKind | undefined
  mfaKind?: MfaKind
  note?: string
}

export type Outcome =
  | { kind: 'authenticated'; cookies: SerializedCookie[] }
  | { kind: 'mfa_pending'; mfaKind: MfaKind; pollKey: string; message: string }
  | { kind: 'error'; code: ErrorCode; message: string; recoverableHint?: string }

/**
 * LangGraph state annotation. Each field declares its reducer (default
 * "replace last write"); arrays use the "append" reducer where appropriate.
 */
export const LoginStateAnnotation = Annotation.Root({
  // ─── input ──────────────────────────────────────────────────────────────
  studentEmail: Annotation<string>(),
  password: Annotation<string>(),         // redacted in checkpoints (see graph.ts)
  portalUrl: Annotation<string>(),
  universityDomain: Annotation<string>(),
  sessionId: Annotation<string>(),
  resumeFromCheckpoint: Annotation<string | undefined>(),

  // ─── classification outputs ─────────────────────────────────────────────
  detectedIdp: Annotation<IdpKind | undefined>(),
  currentPageState: Annotation<PageStateKind | undefined>(),
  currentUrl: Annotation<string | undefined>(),
  currentTitle: Annotation<string | undefined>(),
  classifyAttempts: Annotation<number>({
    reducer: (prev, next) => next,
    default: () => 0,
  }),

  // ─── progress tracking ──────────────────────────────────────────────────
  usernameTyped: Annotation<boolean>({ reducer: (_p, n) => n, default: () => false }),
  passwordTyped: Annotation<boolean>({ reducer: (_p, n) => n, default: () => false }),
  kmsiClicked:   Annotation<boolean>({ reducer: (_p, n) => n, default: () => false }),
  detectedMfaKind: Annotation<MfaKind | undefined>(),
  mfaStartedAt:    Annotation<number | undefined>(),
  mfaPollCount:    Annotation<number>({ reducer: (_p, n) => n, default: () => 0 }),

  // ─── outcome ────────────────────────────────────────────────────────────
  outcome: Annotation<Outcome | undefined>(),

  // ─── observability — append-reducer ─────────────────────────────────────
  trace: Annotation<TraceEntry[]>({
    reducer: (prev, next) => [...(prev ?? []), ...next],
    default: () => [],
  }),
})

export type LoginState = typeof LoginStateAnnotation.State
export type LoginStateUpdate = typeof LoginStateAnnotation.Update

/** Budget constants — single source per design §7. */
export const BUDGETS = {
  CLASSIFY_RETRY_CAP:        12,
  MFA_PUSH_WAIT_MS:          90_000,
  MFA_PUSH_POLL_INTERVAL_MS: 2_000,
  TOTAL_WALL_CLOCK_CAP_MS:   180_000,
  PAGE_HANDLE_TTL_MS:        600_000,
  PAGE_HANDLE_GC_INTERVAL_MS: 60_000,
} as const

/** Redact the password from a state object before logging/persisting. */
export function redactPassword(state: Partial<LoginState>): Partial<LoginState> {
  if (!state.password) return state
  return { ...state, password: '[REDACTED]' }
}
