// 004 — index the LMS lookup keys (2026-07-11).
// Audit found every hot LMS lookup unindexed: course pages, syncs, papers,
// and the Coach's coursework retrieval were full label scans. Fine at one
// student's ~10k nodes; linear death at institution scale. Idempotent —
// FalkorDB errors on duplicate CREATE INDEX are swallowed by the runner.
CREATE INDEX FOR (s:Student)        ON (s.email);
CREATE INDEX FOR (c:LMSCourse)      ON (c.lms_id);
CREATE INDEX FOR (l:LMSLesson)      ON (l.lms_id);
CREATE INDEX FOR (r:LMSResource)    ON (r.lms_id);
CREATE INDEX FOR (r:LMSResource)    ON (r.lesson_id);
CREATE INDEX FOR (a:LMSAssignment)  ON (a.lms_id);
CREATE INDEX FOR (k:LMSChunk)       ON (k.lms_id);
CREATE INDEX FOR (k:LMSChunk)       ON (k.student_email);
CREATE INDEX FOR (g:LMSGrade)       ON (g.lms_id);
CREATE INDEX FOR (p:PaperDraft)     ON (p.assignment_lms_id);
