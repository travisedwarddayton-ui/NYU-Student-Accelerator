/**
 * Agent orchestrator — tool registry + agent factory.
 *
 * All custom tools are registered here. Agents are created fresh per invocation
 * with access to the full tool set (agent config's tools[] array filters which
 * tools each agent can see).
 */

import { Agent, ToolRegistry, ToolExecutor, registerBuiltInTools } from 'open-multi-agent'
import type { AgentConfig } from 'open-multi-agent'
import { config } from './config.js'
import { loadStudentContext, contextToPrompt } from './context.js'
import { assistantConfig } from './agents/assistant.js'
import { emailAgentConfig } from './agents/email.js'
import { brightspaceAgentConfig } from './agents/brightspace.js'
import { campusAgentConfig } from './agents/campus.js'
import { calendarAgentConfig } from './agents/calendar.js'
import { studyCoachConfig } from './agents/study-coach.js'
import { notificationAgentConfig } from './agents/notification.js'
import { syllabusAgentConfig } from './agents/syllabus.js'

// Tools
import { neo4jQueryTool, neo4jSemanticSearchTool, graphQueryTool, graphSemanticSearchTool } from './tools/neo4j.js'
import { fastapiCallTool } from './tools/fastapi.js'
import { mongoReadTool, mongoWriteTool } from './tools/mongo.js'
import {
  emailStoreTool,
  emailSearchTool,
  emailDraftTool,
  attachmentStoreTool,
} from './tools/email-actions.js'
import {
  browserNavigateTool,
  browserSnapshotTool,
  browserExtractTool,
  browserFillTool,
  browserClickTool,
  browserDownloadTool,
  browserScreenshotTool,
  browserGetCookiesTool,
  browserSetCookiesTool,
  browserGetEmailBodyTool,
  outlookScrapeInboxTool,
  skillSaveTool,
  skillLoadTool,
  skillListTool,
} from './tools/openclaw.js'
import { chartCreateTool } from './tools/charts.js'
import { calendarAddTool } from './tools/calendar-add.js'
import { calendarEnrichTool } from './tools/calendar-enrich.js'
import { lmsGraphWriteTool, lmsCrawlCheckpointTool } from './tools/brightspace-store.js'
import { lmsApiFetchTool, lmsDetectTool } from './tools/lms-api.js'
import { boardManageTool } from './tools/board.js'
import { formAutofillTool, profileUpdateTool } from './tools/forms.js'
import {
  sessionCaptureTool,
  sessionLoadTool,
  sessionValidateTool,
  sessionInvalidateTool,
  sessionRefreshTool,
} from './tools/session.js'

// ---------------------------------------------------------------------------
// Global tool registry
// ---------------------------------------------------------------------------

const toolRegistry = new ToolRegistry()
registerBuiltInTools(toolRegistry)

// Data tools
toolRegistry.register(neo4jQueryTool)
toolRegistry.register(neo4jSemanticSearchTool)
toolRegistry.register(graphQueryTool)
toolRegistry.register(graphSemanticSearchTool)
toolRegistry.register(fastapiCallTool)
toolRegistry.register(mongoReadTool)
toolRegistry.register(mongoWriteTool)

// Email tools
toolRegistry.register(emailStoreTool)
toolRegistry.register(emailSearchTool)
toolRegistry.register(emailDraftTool)
toolRegistry.register(attachmentStoreTool)

// Browser automation (OpenClaw — wired to Brave via CDP)
toolRegistry.register(browserNavigateTool)
toolRegistry.register(browserSnapshotTool)
toolRegistry.register(browserExtractTool)
toolRegistry.register(browserFillTool)
toolRegistry.register(browserClickTool)
toolRegistry.register(browserDownloadTool)
toolRegistry.register(browserScreenshotTool)
toolRegistry.register(browserGetCookiesTool)
toolRegistry.register(browserSetCookiesTool)
toolRegistry.register(browserGetEmailBodyTool)
toolRegistry.register(outlookScrapeInboxTool)

// Skill learning
toolRegistry.register(skillSaveTool)
toolRegistry.register(skillLoadTool)
toolRegistry.register(skillListTool)

// Charts (Plotly via Python)
toolRegistry.register(chartCreateTool)

// Calendar writes (additive only)
toolRegistry.register(calendarAddTool)
toolRegistry.register(calendarEnrichTool)

// Brightspace LMS graph writes + API access
toolRegistry.register(lmsGraphWriteTool)
toolRegistry.register(lmsCrawlCheckpointTool)
toolRegistry.register(lmsApiFetchTool)
toolRegistry.register(lmsDetectTool)

// Board management (kanban)
toolRegistry.register(boardManageTool)

// Form auto-fill (uses student profile)
toolRegistry.register(formAutofillTool)
toolRegistry.register(profileUpdateTool)

// Session management
toolRegistry.register(sessionCaptureTool)
toolRegistry.register(sessionLoadTool)
toolRegistry.register(sessionValidateTool)
toolRegistry.register(sessionInvalidateTool)
toolRegistry.register(sessionRefreshTool)

const toolExecutor = new ToolExecutor(toolRegistry)

// ---------------------------------------------------------------------------
// Agent registry — maps agent name to config
// ---------------------------------------------------------------------------

const agentConfigs: Record<string, AgentConfig> = {
  assistant: assistantConfig,
  email_agent: emailAgentConfig,
  brightspace_agent: brightspaceAgentConfig,
  campus_agent: campusAgentConfig,
  calendar_agent: calendarAgentConfig,
  study_coach: studyCoachConfig,
  notification_agent: notificationAgentConfig,
  syllabus_agent: syllabusAgentConfig,
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

/**
 * Create a fresh Agent instance for the given config name.
 * Each agent gets the full tool registry; config.tools filters visibility.
 */
function createAgent(agentName: string): Agent {
  const agentConfig = agentConfigs[agentName]
  if (!agentConfig) {
    throw new Error(`Unknown agent: ${agentName}. Available: ${Object.keys(agentConfigs).join(', ')}`)
  }
  return new Agent(agentConfig, toolRegistry, toolExecutor)
}

/**
 * Invoke an agent with a student message.
 * Loads StudentContext from Neo4j + MongoDB and injects it into the prompt.
 * The agent is stateless — personalization comes from the context, not memory.
 */
export async function invoke(params: {
  message: string
  student_email: string
  conversation_id?: string
  agent?: string
}): Promise<{ response: string; agent: string; tokens?: number }> {
  const agentName = params.agent || 'assistant'

  // Load student context (single Neo4j query + MongoDB read, ~10ms)
  const studentContext = await loadStudentContext(params.student_email)
  const contextBlock = contextToPrompt(studentContext)

  const contextPrompt = `${contextBlock}

[Conversation: ${params.conversation_id || 'new'}]

${params.message}`

  const agent = createAgent(agentName)
  let result: { output?: string; tokenUsage?: { input_tokens: number; output_tokens: number } }
  try {
    result = await agent.run(contextPrompt)
  } catch (err: unknown) {
    const stack = err instanceof Error ? (err.stack ?? err.message) : String(err)
    console.error(`[orchestrator] agent.run threw for ${agentName}:`, stack)
    return {
      response: `Agent error: ${err instanceof Error ? err.message : String(err)}`,
      agent: agentName,
      tokens: 0,
    }
  }

  if (!result || !result.output) {
    console.warn(`[orchestrator] agent.run returned empty output for ${agentName}. Raw result:`, JSON.stringify(result).slice(0, 1000))
  }

  return {
    response: result.output || 'I could not generate a response.',
    agent: agentName,
    tokens: result.tokenUsage
      ? result.tokenUsage.input_tokens + result.tokenUsage.output_tokens
      : undefined,
  }
}

export { toolRegistry, toolExecutor, agentConfigs }
