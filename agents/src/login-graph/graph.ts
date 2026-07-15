/**
 * LoginGraph composition — design §2 + §5.
 *
 *   START → navigate_to_portal → classify_page_state → (router)
 *
 * The router fans out to per-IdP nodes; every per-IdP node loops back to
 * classify_page_state rather than asserting what comes next. MFA paths
 * branch via mfa_classify → push_wait / capture_pending.
 *
 * Exit edges set `state.outcome` and route to END.
 */
import { StateGraph, START, END } from '@langchain/langgraph'
import { MemorySaver } from '@langchain/langgraph'
import {
  LoginStateAnnotation,
  type LoginState,
  redactPassword,
} from './state.js'
import {
  navigateToPortal,
  classify,
  msUsername, msPassword, msKmsi,
  oktaUsername, oktaPassword,
  genericLogin,
  mfaClassify, pushWait, mfaCapturePending, duoChooseFactor, duoSendPasscode,
  harvestSession,
  usernameRejected, passwordRejected,
} from './nodes.js'

// ─── Router functions ──────────────────────────────────────────────────

function afterClassify(state: LoginState): string {
  if (state.outcome) return END

  switch (state.currentPageState) {
    case 'ms_username_form':
      // If we already typed a username and the page is STILL asking for one,
      // the IdP rejected it. Route to the credential-rejected terminal node.
      return state.usernameTyped ? 'username_rejected' : 'ms_username'
    case 'ms_password_form':
      return state.passwordTyped ? 'password_rejected' : 'ms_password'
    case 'ms_kmsi':
      return state.kmsiClicked ? 'classify' : 'ms_kmsi'
    case 'okta_username_form':
      return state.usernameTyped ? 'username_rejected' : 'okta_username'
    case 'okta_password_form':
      return state.passwordTyped ? 'password_rejected' : 'okta_password'
    case 'shib_login_form':
    case 'generic_login_form':
      return (state.usernameTyped && state.passwordTyped) ? 'password_rejected' : 'generic_login'
    case 'duo_selection_required':
      return 'duo_choose_factor'
    case 'duo_send_passcode_required':
      return 'duo_send_passcode'
    case 'duo_sms_code_entry':
      return 'mfa_capture_pending'
    case 'mfa_in_progress':
      return 'mfa_classify'
    case 'redirect_settle':
      return 'classify'
    case 'portal_landed':
      return 'harvest_session'
    case 'login_error':
      return END
    case 'unknown':
    default:
      return 'classify'  // retry budget enforced inside classify node
  }
}

function afterMfaClassify(state: LoginState): string {
  if (state.outcome) return END
  switch (state.detectedMfaKind) {
    case 'duo_push':
    case 'okta_push':
    case 'authenticator_app':
      return 'push_wait'
    case 'duo_sms':
    case 'okta_sms':
    case 'duo_totp':
    case 'okta_totp':
    case 'okta_email':
      return 'mfa_capture_pending'
    case 'unknown':
    default:
      return 'classify'  // re-classify; sometimes the MFA page rerenders
  }
}

function afterPushWait(state: LoginState): string {
  if (state.outcome) return END
  return 'classify'  // push_wait advanced the page; re-classify
}

function afterNodeBase(state: LoginState): string {
  return state.outcome ? END : 'classify'
}

// ─── Build the graph ───────────────────────────────────────────────────

export function buildLoginGraph() {
  const workflow = new StateGraph(LoginStateAnnotation)
    .addNode('navigate_to_portal',  navigateToPortal)
    .addNode('classify',            classify)
    .addNode('ms_username',         msUsername)
    .addNode('ms_password',         msPassword)
    .addNode('ms_kmsi',             msKmsi)
    .addNode('okta_username',       oktaUsername)
    .addNode('okta_password',       oktaPassword)
    .addNode('generic_login',       genericLogin)
    .addNode("mfa_classify",        mfaClassify)
    .addNode("duo_choose_factor", duoChooseFactor)
    .addNode('duo_send_passcode', duoSendPasscode)
    .addNode('push_wait',           pushWait)
    .addNode('mfa_capture_pending', mfaCapturePending)
    .addNode('harvest_session',     harvestSession)
    .addNode('username_rejected',   usernameRejected)
    .addNode('password_rejected',   passwordRejected)
    .addEdge(START, 'navigate_to_portal')
    .addConditionalEdges('navigate_to_portal', afterNodeBase, {
      classify: 'classify',
      [END]: END,
    })
    .addConditionalEdges('classify', afterClassify, {
      ms_username:         'ms_username',
      ms_password:         'ms_password',
      ms_kmsi:             'ms_kmsi',
      okta_username:       'okta_username',
      okta_password:       'okta_password',
      generic_login:       'generic_login',
      mfa_classify:        'mfa_classify',
      mfa_capture_pending: 'mfa_capture_pending',
      duo_choose_factor:   'duo_choose_factor',
      duo_send_passcode:   'duo_send_passcode',
      classify:            'classify',
      harvest_session:     'harvest_session',
      username_rejected:   'username_rejected',
      password_rejected:   'password_rejected',
      [END]:               END,
    })
    .addEdge('username_rejected', END)
    .addEdge('password_rejected', END)
    .addConditionalEdges('ms_username',   afterNodeBase, { classify: 'classify', [END]: END })
    .addConditionalEdges('ms_password',   afterNodeBase, { classify: 'classify', [END]: END })
    .addConditionalEdges('ms_kmsi',       afterNodeBase, { classify: 'classify', [END]: END })
    .addConditionalEdges('okta_username', afterNodeBase, { classify: 'classify', [END]: END })
    .addConditionalEdges('okta_password', afterNodeBase, { classify: 'classify', [END]: END })
    .addConditionalEdges('generic_login', afterNodeBase, { classify: 'classify', [END]: END })
    .addConditionalEdges('mfa_classify',  afterMfaClassify, {
      push_wait:           'push_wait',
      mfa_capture_pending: 'mfa_capture_pending',
      classify:            'classify',
      [END]:               END,
    })
    .addConditionalEdges('push_wait', afterPushWait, { classify: 'classify', [END]: END })
    .addConditionalEdges('duo_choose_factor', afterNodeBase, { classify: 'classify', [END]: END })
    .addConditionalEdges('duo_send_passcode', afterNodeBase, { classify: 'classify', [END]: END })
    .addEdge('mfa_capture_pending', END)
    .addEdge('harvest_session', END)

  return workflow.compile({ checkpointer: new MemorySaver() })
}

/**
 * Run the login graph and return the final outcome. Caller is responsible
 * for creating the browser Page and registering it via registry.adoptPage()
 * BEFORE calling run().
 */
export async function runLoginGraph(initialState: {
  studentEmail: string
  password: string
  portalUrl: string
  universityDomain: string
  sessionId: string
}): Promise<LoginState> {
  const graph = buildLoginGraph()
  const config = { configurable: { thread_id: `login-${initialState.sessionId}` } }
  const result = await graph.invoke(initialState, config)

  // Log final trace with password redacted.
  const safeFinal = redactPassword(result as Partial<LoginState>)
  console.log(`[login-graph] FINAL outcome=${JSON.stringify(safeFinal.outcome)} trace_len=${(safeFinal.trace ?? []).length}`)

  return result as LoginState
}
