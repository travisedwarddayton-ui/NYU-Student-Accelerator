// Migration 001: Golden record indexes (FalkorDB dialect)
// Uniqueness constraints are applied via GRAPH.CONSTRAINT in apply_constraints;
// see app/schema/migrate.py.
// Re-runs raise "already indexed" — caller is expected to swallow that.

// id indexes — required as the supporting exact-match index for GRAPH.CONSTRAINT UNIQUE below.
CREATE INDEX FOR (d:Deadline)        ON (d.id);
CREATE INDEX FOR (s:ScheduleChange)  ON (s.id);
CREATE INDEX FOR (f:FinancialEvent)  ON (f.id);
CREATE INDEX FOR (g:GradeUpdate)     ON (g.id);
CREATE INDEX FOR (a:ActionItem)      ON (a.id);
CREATE INDEX FOR (a:StudentAlert)    ON (a.id);

CREATE INDEX FOR (d:Deadline)        ON (d.student_email);
CREATE INDEX FOR (s:ScheduleChange)  ON (s.student_email);
CREATE INDEX FOR (f:FinancialEvent)  ON (f.student_email);
CREATE INDEX FOR (g:GradeUpdate)     ON (g.student_email);
CREATE INDEX FOR (a:ActionItem)      ON (a.student_email);
CREATE INDEX FOR (a:StudentAlert)    ON (a.student_email);

CREATE INDEX FOR (e:EmailThread)     ON (e.mined_at);
CREATE INDEX FOR (d:Deadline)        ON (d.due_date);
CREATE INDEX FOR (a:StudentAlert)    ON (a.created_at);
CREATE INDEX FOR (f:FinancialEvent)  ON (f.due_date);
CREATE INDEX FOR (a:StudentAlert)    ON (a.status);
