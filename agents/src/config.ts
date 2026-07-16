export const config = {
  port: parseInt(process.env.AGENT_PORT || '3100', 10),
  anthropicApiKey: process.env.ANTHROPIC_API_KEY || '',
  neo4jUri: process.env.NEO4J_URI || 'bolt://neo4j:7687',
  neo4jUser: process.env.NEO4J_USER || 'neo4j',
  neo4jPassword: process.env.NEO4J_PASSWORD || 'dio_dev_2026',
  fastapiUrl: process.env.FASTAPI_URL || 'http://web:8000',
  defaultModel: process.env.DEFAULT_MODEL || 'claude-sonnet-4-6',
  coordinatorModel: process.env.COORDINATOR_MODEL || 'claude-sonnet-4-6',
  falkorHost: process.env.FALKOR_HOST || 'falkordb',
  falkorPort: parseInt(process.env.FALKOR_PORT || '6379', 10),
  falkorPassword: process.env.FALKOR_PASSWORD || '',
  falkorDbPrefix: process.env.FALKOR_DB_PREFIX || 'nyu_student_',
  // Post-FalkorDB-migration: identity + OAuth tokens live in the central Mongo
  // `students` collection; per-student knowledge graphs (including
  // PortalSession + ConversationMessage) live in FalkorDB `nyu_student_<sanitized>`.
  mongoUri: process.env.MONGO_URI || 'mongodb://mongodb:27017',
  mongoDb: process.env.MONGO_DB || 'nyu_accelerator',
  mongoStudentsCollection: process.env.MONGO_STUDENTS_COLLECTION || 'students',
} as const
