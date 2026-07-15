// Migration 002: Student-rooted tree structure
// Creates structural relationships so every node is reachable from Student.
// Idempotent — uses MERGE for all relationships.

// Per-student Contact nodes: Student-[:HAS_CONTACT]->Contact
// Contact was shared across students — now each student owns their contacts
MATCH (s:Student)-[:HAS_EMAIL]->(e:EmailThread)<-[:SENT]-(c:Contact)
WHERE s.email = e.student_email
MERGE (s)-[:HAS_CONTACT]->(c);

// Golden record: Student-[:HAS_DEADLINE]->Deadline
MATCH (s:Student), (d:Deadline)
WHERE s.email = d.student_email
MERGE (s)-[:HAS_DEADLINE]->(d);

// Golden record: Student-[:HAS_ACTION]->ActionItem
MATCH (s:Student), (a:ActionItem)
WHERE s.email = a.student_email
MERGE (s)-[:HAS_ACTION]->(a);

// Golden record: Student-[:HAS_FINANCIAL]->FinancialEvent
MATCH (s:Student), (f:FinancialEvent)
WHERE s.email = f.student_email
MERGE (s)-[:HAS_FINANCIAL]->(f);

// Golden record: Student-[:HAS_GRADE]->GradeUpdate
MATCH (s:Student), (g:GradeUpdate)
WHERE s.email = g.student_email
MERGE (s)-[:HAS_GRADE]->(g);

// Golden record: Student-[:HAS_SCHEDULE_CHANGE]->ScheduleChange
MATCH (s:Student), (sc:ScheduleChange)
WHERE s.email = sc.student_email
MERGE (s)-[:HAS_SCHEDULE_CHANGE]->(sc);

// Alerts: Student-[:HAS_ALERT]->StudentAlert
MATCH (s:Student), (a:StudentAlert)
WHERE s.email = a.student_email
MERGE (s)-[:HAS_ALERT]->(a);

// Topic clusters: Student-[:HAS_CLUSTER]->TopicCluster
MATCH (s:Student), (tc:TopicCluster)
WHERE s.email = tc.student_email
MERGE (s)-[:HAS_CLUSTER]->(tc);
