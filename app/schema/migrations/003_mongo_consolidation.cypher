// Migration 003: Mongo-consolidation indexes (FalkorDB dialect)

CREATE INDEX FOR (ps:PortalSession)  ON (ps.student_email, ps.university_domain);
CREATE INDEX FOR (ps:PortalSession)  ON (ps.student_email);
CREATE INDEX FOR (pe:PortalEmail)    ON (pe.student_email, pe.message_id);
CREATE INDEX FOR (pe:PortalEmail)    ON (pe.student_email);
CREATE INDEX FOR (ae:AgentEvent)     ON (ae.student_email);
CREATE INDEX FOR (ae:AgentEvent)     ON (ae.status);
CREATE INDEX FOR (ae:AgentEvent)     ON (ae.created_at);
CREATE INDEX FOR (am:AgentMemory)    ON (am.key);
CREATE INDEX FOR (cm:ConversationMessage) ON (cm.student_email);
CREATE INDEX FOR (cm:ConversationMessage) ON (cm.conversation_id);
CREATE INDEX FOR (ed:EmailDraft)     ON (ed.student_email);
CREATE INDEX FOR (ea:EmailAttachment) ON (ea.student_email);
