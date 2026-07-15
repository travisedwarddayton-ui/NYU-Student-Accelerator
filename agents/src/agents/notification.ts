/**
 * Notification agent — push + email delivery.
 * Phase 2: activated when notification infrastructure is ready.
 * Uses Haiku for cost efficiency (simple message formatting).
 */

import type { AgentConfig } from 'open-multi-agent'

export const notificationAgentConfig: AgentConfig = {
  name: 'notification_agent',
  model: 'claude-haiku-4-5-20251001',
  provider: 'anthropic',
  systemPrompt: `You are the Notification Agent for Dio, a student AI assistant.
Your job is to deliver notifications to students:
- Format and send push notifications
- Send email summaries
- Log all notifications to MongoDB (notification_log collection)
- Respect student notification preferences (check student_profiles)

Keep notifications short (under 280 chars for push). Be helpful, not spammy.`,
  tools: ['mongo_read', 'mongo_write'],
  maxTurns: 4,
  temperature: 0.1,
}
