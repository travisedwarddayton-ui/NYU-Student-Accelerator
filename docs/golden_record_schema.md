# Golden Record Schema — Email Intelligence Layer

## Design Principles

### 1. Source-linked provenance
Every enriched entity traces back to the EmailThread(s) it was extracted from via `[:EXTRACTED]`. This means any insight the agent surfaces can be verified: *"I found this deadline in your email from mariah.tester@wgu.edu on March 12."* Without provenance, the student has no reason to trust the agent.

### 2. Immutable history, mutable state
Entities are never updated in place. When a deadline moves, a new `Deadline` node is created and linked to the old one via `[:SUPERSEDES]`. The old node stays with `status: "superseded"`. This gives the agent change-detection for free — just traverse `[:SUPERSEDES]` chains. Deleting history would make the agent unable to say *"this changed from X to Y"*.

### 3. Enrich on top of raw — don't replace it
The existing spaCy-extracted nodes (Person, Organization, Date, Money, etc.) stay as-is. They're mechanical NER — fast, cheap, good for search. The golden record layer sits above them: LLM-powered, expensive, runs on a schedule. The raw layer is the foundation; the golden layer is the interpretation.

### 4. Why Neo4j and not MongoDB for the golden record
The golden record is relational by nature: a Deadline belongs to a Course, was sent by a Contact, was mentioned in an EmailThread, and supersedes a prior Deadline. These are graph traversals. MongoDB would require joins or denormalization. Neo4j lets the agent ask *"show me everything about C950"* and get deadlines, grades, schedule changes, and the emails they came from — in one query.

### 5. Mining state is separate from data
`MiningRun` and `mined_at` on EmailThread track pipeline execution — not business data. This separation means we can re-mine the entire inbox when the pipeline improves (bump `mining_version`) without touching the golden record. It also makes debugging easy: *"run #47 processed 12 emails in 8 seconds and extracted 3 deadlines."*

### 6. Embeddings and graph algorithms are first-class citizens
Vector embeddings (384-dim, sentence-transformers) and Neo4j GDS algorithms are not bolted on — they are primary mechanisms for discovery, clustering, anomaly detection, and entity resolution. The schema is designed so that GDS projections can operate directly on the existing graph without reshaping.

---

## Current Graph State

```
Nodes:  EmailThread (5,741), Organization (2,161), Date (1,679), Person (1,287),
        Topic (298), Contact (280), Location (247), Money (238), Product (92),
        Event (53), Course (24), University (1), Student (1)

Edges:  MENTIONS (27,470), HAS_EMAIL (5,741), SENT (5,741), ATTENDS (1)

Embeddings: 384-dim vectors on every EmailThread (all-MiniLM-L6-v2)
```

---

## Node Schema

### Existing Nodes (unchanged)

```
(:Student {email, name, access_token, refresh_token, token_expires_at, sync_status, last_sync_at})
(:University {domain, provider})
(:EmailThread {subject, from_addr, snippet, date, category, embedding, student_email, mined_at?, mining_version?})
(:Contact {email, domain})
(:CalendarEvent {title, start, end, location, recurring, embedding, student_email})
(:Course {code, name})
```

**New fields on EmailThread:**
- `mined_at: datetime` — null means unmined. Set after LLM enrichment.
- `mining_version: integer` — version of the enrichment pipeline. Allows re-mining when pipeline improves.
- `cluster_id: integer` — assigned by GDS community detection. Emails in the same cluster form a topic group.
- `anomaly_score: float` — distance from nearest cluster centroid. High = unusual email.
- `importance_score: float` — computed by GDS, combines graph centrality + category + sender importance.

**Decision:** Adding fields to existing nodes (not creating wrapper nodes) because mining state and computed scores are metadata about the email, not separate entities. Storing GDS results as properties avoids re-running expensive algorithms at query time.

---

### New Nodes — Golden Record

#### Deadline
```
(:Deadline {
  id: string,            -- deterministic hash of (student_email + course + title + due_date)
  title: string,         -- "D191 Performance Assessment"
  due_date: string,      -- ISO date, extracted by LLM
  course_code: string?,  -- "C950", "D191" — if identifiable
  type: string,          -- "assessment" | "enrollment" | "payment" | "registration" | "form" | "other"
  status: string,        -- "active" | "superseded" | "completed" | "expired"
  confidence: float,     -- 0.0–1.0, LLM's confidence in the extraction
  student_email: string, -- data isolation
  created_at: datetime,
})
```

**Decision:** `id` is a deterministic hash so the same deadline mentioned in multiple emails doesn't create duplicates. `course_code` is denormalized (also linked via relationship) because most queries filter by it. `confidence` lets the agent hedge: *"I think your D191 is due April 15 (I'm 70% sure — the email was ambiguous)."*

#### ScheduleChange
```
(:ScheduleChange {
  id: string,
  description: string,   -- "C950 class moved from Tuesday 2pm to Wednesday 3pm"
  change_type: string,   -- "time" | "location" | "cancellation" | "addition" | "instructor"
  old_value: string?,    -- "Tuesday 2:00 PM"
  new_value: string?,    -- "Wednesday 3:00 PM"
  effective_date: string?,
  course_code: string?,
  status: string,        -- "active" | "superseded"
  confidence: float,
  student_email: string,
  created_at: datetime,
})
```

**Decision:** `old_value`/`new_value` as strings (not structured time objects) because changes are heterogeneous — could be a time, room number, instructor name, or URL. The LLM extracts human-readable text; the agent presents it as-is.

#### FinancialEvent
```
(:FinancialEvent {
  id: string,
  title: string,         -- "Spring 2026 Tuition Payment"
  type: string,          -- "tuition" | "scholarship" | "refund" | "fee" | "financial_aid" | "payment_confirmation"
  amount: float?,        -- 3847.50
  currency: string?,     -- "USD"
  due_date: string?,     -- if payment has a deadline
  status: string,        -- "active" | "superseded" | "resolved"
  action_required: boolean,
  confidence: float,
  student_email: string,
  created_at: datetime,
})
```

**Decision:** Separate from Deadline because financial events have amount/currency and different lifecycle (resolved vs completed). `action_required` is a boolean flag — the alert engine uses it to determine urgency. We don't parse every dollar amount into a FinancialEvent — only ones where the email's intent is financial (spaCy already extracts raw Money entities for search).

#### GradeUpdate
```
(:GradeUpdate {
  id: string,
  course_code: string?,
  assessment: string?,   -- "OA" | "PA" | "Final" | etc.
  result: string,        -- "Passed" | "Not Passed" | "Exemplary" | "B+" | etc.
  score: float?,         -- numeric score if available
  date: string,
  status: string,        -- "active" | "superseded"
  confidence: float,
  student_email: string,
  created_at: datetime,
})
```

**Decision:** `result` is a string, not an enum, because grading systems vary wildly across universities. WGU uses Pass/Not Pass, others use letter grades, percentages, or custom rubrics. The agent formats it contextually.

#### ActionItem
```
(:ActionItem {
  id: string,
  description: string,   -- "Complete and submit Intent to Graduate form"
  type: string,          -- "form" | "survey" | "document_upload" | "reply_needed" | "appointment" | "registration" | "other"
  priority: string,      -- "critical" | "high" | "normal" | "low"
  due_date: string?,
  completed: boolean,    -- default false
  status: string,        -- "active" | "superseded" | "completed" | "dismissed"
  confidence: float,
  student_email: string,
  created_at: datetime,
})
```

**Decision:** This is the catch-all for "things the student needs to do" that aren't deadlines, payments, or grades. `priority` is set by the LLM based on context (e.g., "Intent to Graduate" = critical, "satisfaction survey" = low). `completed` is a user-facing flag the student can toggle via the UI.

#### ContactProfile (enrichment of existing Contact)
```
(:ContactProfile {
  email: string,         -- same as Contact.email — linked via [:PROFILE_OF]
  name: string?,         -- "Mariah Tester"
  role: string?,         -- "Program Mentor" | "Financial Aid Counselor" | "Course Instructor"
  department: string?,   -- "College of IT"
  relationship: string,  -- "mentor" | "advisor" | "instructor" | "admin" | "peer" | "external"
  last_contact: string,  -- date of most recent email
  email_count: integer,  -- total emails from this contact
  importance: float,     -- GDS PageRank score
  student_email: string,
  updated_at: datetime,
})
```

**Decision:** Separate from `Contact` (which is just `{email, domain}`) because profile enrichment is expensive (LLM-inferred) and changes over time. `Contact` is shared across students at the same university; `ContactProfile` is per-student (my mentor vs your mentor). `importance` is written back from GDS PageRank — not LLM-inferred, graph-computed.

#### TopicCluster (GDS-generated)
```
(:TopicCluster {
  id: integer,           -- community ID from GDS Leiden/Louvain
  label: string,         -- LLM-generated name after inspecting cluster members: "Financial Aid", "D191 Assessment", etc.
  email_count: integer,
  centroid: list<float>, -- average embedding of all emails in this cluster (384-dim)
  top_keywords: list<string>, -- from TF-IDF or LLM summary of cluster
  student_email: string,
  created_at: datetime,
  updated_at: datetime,
})
```

**Decision:** This node doesn't exist in the raw data — it's entirely computed by GDS community detection + LLM labeling. It bridges the gap between raw emails and structured understanding. The `centroid` vector enables drift detection: if new emails are far from all cluster centroids, a new topic is emerging. `top_keywords` gives the agent vocabulary to describe the cluster without re-reading every email in it.

---

### Pipeline Tracking

#### MiningRun
```
(:MiningRun {
  id: string,            -- UUID
  student_email: string,
  started_at: datetime,
  completed_at: datetime?,
  status: string,        -- "running" | "completed" | "failed"
  emails_processed: integer,
  entities_extracted: integer,
  alerts_generated: integer,
  clusters_updated: boolean,
  drift_detected: boolean,
  drift_score: float?,   -- cosine distance between this batch centroid and historical centroid
  errors: string?,       -- error message if failed
  mining_version: integer,
  llm_tokens_used: integer?,
  duration_seconds: float?,
})
```

**Decision:** One node per pipeline execution, not per email. Added `drift_detected` and `drift_score` — the pipeline computes batch centroid vs historical centroid every run. When drift exceeds threshold, it triggers a cluster re-computation and generates "new topic" alerts. `clusters_updated` tracks whether GDS algorithms ran this cycle (they don't need to run every 15 min — every 6h or on drift is sufficient).

#### StudentAlert
```
(:StudentAlert {
  id: string,
  type: string,          -- "new_deadline" | "changed_deadline" | "approaching_deadline" | "financial" | "grade" | "action_required" | "pattern" | "missing_response" | "new_topic" | "anomaly" | "contact_spike"
  title: string,         -- "D191 deadline moved to April 22"
  body: string,          -- longer explanation
  priority: string,      -- "critical" | "high" | "normal" | "low"
  status: string,        -- "new" | "seen" | "dismissed" | "actioned"
  entity_type: string,   -- which golden record type triggered this
  student_email: string,
  created_at: datetime,
  seen_at: datetime?,
  dismissed_at: datetime?,
})
```

**Decision:** Added alert types `new_topic` (drift detection found a new cluster), `anomaly` (email far from all centroids), `contact_spike` (PageRank/frequency shift for a contact). These are GDS-powered alerts that the LLM extraction pipeline wouldn't catch.

---

## Relationships

### Provenance (how we know)
```
(e:EmailThread)-[:EXTRACTED]->(d:Deadline)
(e:EmailThread)-[:EXTRACTED]->(s:ScheduleChange)
(e:EmailThread)-[:EXTRACTED]->(f:FinancialEvent)
(e:EmailThread)-[:EXTRACTED]->(g:GradeUpdate)
(e:EmailThread)-[:EXTRACTED]->(a:ActionItem)
```
**Decision:** Single relationship type `EXTRACTED` for all entity types. The target node's label distinguishes the type. This simplifies queries: `MATCH (e:EmailThread)-[:EXTRACTED]->(thing) WHERE e.subject CONTAINS 'D191'` returns everything extracted from D191 emails regardless of type.

### Versioning (what changed)
```
(new:Deadline)-[:SUPERSEDES {changed_fields: ["due_date"], detected_at: datetime}]->(old:Deadline)
(new:ScheduleChange)-[:SUPERSEDES]->(old:ScheduleChange)
(new:FinancialEvent)-[:SUPERSEDES]->(old:FinancialEvent)
```
**Decision:** `changed_fields` on the relationship tells the agent exactly what changed without diffing all properties. `detected_at` records when we noticed the change (which may differ from when it actually changed).

### Context (what it's about)
```
(d:Deadline)-[:FOR_COURSE]->(c:Course)
(g:GradeUpdate)-[:FOR_COURSE]->(c:Course)
(s:ScheduleChange)-[:FOR_COURSE]->(c:Course)
(cp:ContactProfile)-[:PROFILE_OF]->(c:Contact)
```

### Clustering (GDS-computed)
```
(e:EmailThread)-[:IN_CLUSTER]->(tc:TopicCluster)
```
**Decision:** Explicit relationship instead of just `cluster_id` property on EmailThread. This lets the agent traverse: *"Show me all emails in the Financial Aid cluster"* → `MATCH (tc:TopicCluster {label: 'Financial Aid'})<-[:IN_CLUSTER]-(e:EmailThread)`. The `cluster_id` property stays on EmailThread for fast filtering without traversal.

### Similarity (GDS-computed)
```
(e1:EmailThread)-[:SIMILAR {score: float}]->(e2:EmailThread)
```
**Decision:** Materialized KNN relationships from GDS node similarity. Only store the top-K (K=5) most similar emails per node. This is expensive to compute (~5741 * 5 = 28K relationships) but enables powerful queries: *"What other emails are like this one?"* and thread reconstruction for emails with different subject lines but same topic. Recomputed on the 6h GDS cycle, not every 15 min.

### Ownership
```
(s:Student)-[:HAS_ALERT]->(a:StudentAlert)
(a:StudentAlert)-[:ABOUT]->(entity)  -- points to whatever triggered the alert
```

### Pipeline
```
(m:MiningRun)-[:PROCESSED]->(e:EmailThread)
```
**Decision:** This relationship exists but should be used sparingly in queries — it's for debugging pipeline issues, not for the agent. If run #47 had bad extractions, we can find all emails it processed and re-mine them.

---

## GDS Projection Strategy

### Why GDS, not just Cypher
Cypher operates on the stored graph. GDS operates on an in-memory projection — optimized for iterative algorithms that would be prohibitively slow in Cypher. Community detection, PageRank, and KNN similarity all require multiple passes over the graph. GDS does this in seconds; Cypher would take minutes.

### Projection: `email-graph`
```python
# Named graph projection — created once, refreshed on the 6h GDS cycle
gds.graph.project(
    "email-graph",
    # Nodes to include
    {
        "EmailThread": {
            "properties": {
                "embedding": {"property": "embedding", "defaultValue": []},
                "category":  {"property": "category"},
            }
        },
        "Contact": {},
        "Person": {},
        "Organization": {},
        "Course": {},
        "Topic": {},
    },
    # Relationships to include
    {
        "SENT":     {"orientation": "UNDIRECTED"},
        "MENTIONS": {"orientation": "UNDIRECTED"},
        "HAS_EMAIL":{"orientation": "UNDIRECTED"},
    }
)
```

**Decision:** Undirected relationships for community detection — direction doesn't matter for "these nodes are related". The projection includes raw NER entities (Person, Organization, Topic) because they create bridges between emails that share entities. Two emails from different senders about the same Organization end up in the same community. Without NER entities in the projection, community detection would only cluster by shared sender — much less useful.

### Algorithm 1: Community Detection (Leiden)
```python
# Run: every 6 hours OR when drift_score > 0.15
gds.leiden.write(
    G,  # email-graph projection
    writeProperty="cluster_id",
    maxLevels=3,
    gamma=1.0,
    theta=0.01,
    includeIntermediateCommunities=False,
)
```

**What it does:** Groups emails into topic clusters based on shared entities and connections. Emails about "financial aid" that share mentions of Money entities, Financial Aid Office (Organization), and similar Contacts end up in one cluster — even if their subject lines are completely different.

**Why Leiden, not Louvain:** Leiden guarantees connected communities (Louvain can produce disconnected ones). For student email, a disconnected "Financial Aid" cluster would confuse the agent.

**When to re-run:** Not every 15 min — community structure doesn't change that fast. Run every 6 hours, OR immediately when drift detection flags a shift (new topic emerging). The `gamma` parameter controls granularity — 1.0 gives medium-sized clusters. Too fine (gamma=2.0) would split "Financial Aid" into "Tuition" and "Scholarships" — not useful for a student with 294 finance emails.

**Post-processing:** After Leiden runs, the pipeline:
1. Computes centroid of each cluster (average of member embeddings)
2. Sends the top-10 subjects from each cluster to Claude with prompt: *"Name this email topic cluster in 2-3 words"*
3. Writes `TopicCluster` nodes with label, centroid, top_keywords
4. Creates `[:IN_CLUSTER]` relationships

### Algorithm 2: PageRank on Contact Importance
```python
# Run: every 6 hours
# Projection: Contact-centric subgraph
gds.graph.project(
    "contact-graph",
    {"Contact": {}, "EmailThread": {}},
    {
        "SENT": {"orientation": "NATURAL"},  # Contact -> EmailThread
        "HAS_EMAIL": {"orientation": "REVERSE"},  # EmailThread -> Student (reversed to Student -> EmailThread)
    }
)

gds.pageRank.write(
    G,  # contact-graph
    writeProperty="pagerank",
    dampingFactor=0.85,
    maxIterations=20,
    nodeLabels=["Contact"],  # only score contacts, not emails
)
```

**What it does:** Ranks contacts by graph importance, not just email count. A mentor who sends 10 emails that each trigger 5 replies and mention 3 courses scores higher than a newsletter sending 500 identical marketing emails. PageRank propagates importance through the graph — a contact who connects to many important entities (courses, deadlines) inherits their importance.

**Why PageRank, not degree centrality:** Degree centrality = count of relationships (just email volume). PageRank = weighted by what you're connected to. The mentor's 10 emails touch courses, deadlines, and grade nodes — high PageRank. The newsletter touches nothing else — low PageRank despite high volume.

**How the agent uses it:** When the student asks "who should I reply to first?", the agent sorts unreplied contacts by PageRank, not by chronological order or email count. The mentor with PageRank 0.45 gets surfaced before the newsletter with PageRank 0.002.

### Algorithm 3: KNN Similarity (Vector-based)
```python
# Run: every 6 hours
gds.knn.write(
    G,  # email-graph (uses embedding property)
    writeRelationshipType="SIMILAR",
    writeProperty="score",
    nodeProperties=["embedding"],
    topK=5,
    sampleRate=0.5,
    deltaThreshold=0.001,
    randomSeed=42,
    concurrency=4,
)
```

**What it does:** For each email, finds the 5 most semantically similar emails and creates `[:SIMILAR]` relationships with a score. This is KNN over the 384-dim embedding space, not text matching — "Your tuition is due" and "Payment reminder: Spring 2026" get linked even though they share zero keywords.

**Why GDS KNN, not brute-force cosine in Cypher:** GDS KNN is approximate (LSH-based) but runs in ~2 seconds for 5,741 nodes. Brute-force cosine in Cypher would be O(n^2) = 33M comparisons — minutes, not seconds.

**Why K=5:** Empirical sweet spot. K=3 misses relevant connections. K=10 creates too many edges (57K) and dilutes signal. K=5 = 28K relationships — manageable and meaningful.

**How the agent uses it:**
- **Thread reconstruction:** Group emails by traversing `[:SIMILAR]` chains — finds conversation threads even when subject lines differ (Re:, Fwd:, completely different wording)
- **"More like this":** Student clicks an important email → agent traverses `[:SIMILAR]` to surface related emails the student may have missed
- **Deduplication assist:** Very high similarity score (>0.95) between emails from same sender = likely duplicate/update → feed to change detection

### Algorithm 4: Anomaly Detection (via embeddings)
```python
# Run: every mining cycle (15 min) — lightweight, no GDS needed
# Python implementation, not a GDS algorithm

def detect_anomalies(new_emails, cluster_centroids, threshold=0.35):
    """
    For each new email, compute min cosine distance to any cluster centroid.
    If distance > threshold, flag as anomaly.
    """
    anomalies = []
    for email in new_emails:
        distances = [cosine_distance(email.embedding, c) for c in cluster_centroids]
        min_dist = min(distances)
        email.anomaly_score = min_dist
        if min_dist > threshold:
            anomalies.append(email)
    return anomalies
```

**What it does:** New emails that don't fit any existing cluster are anomalies. An email about "campus safety alert" when you've never received one before has high anomaly score. An email about "tuition payment" when you have a large Financial Aid cluster has low anomaly score.

**Why not GDS for this:** Anomaly detection runs every 15 minutes on just the new batch (5-20 emails). GDS overhead (project graph → run algorithm → write back) is overkill for a simple centroid distance calculation. Python numpy does this in milliseconds.

**How the agent uses it:** High anomaly emails get an `anomaly` alert. The agent surfaces them proactively: *"You received an unusual email about [topic] from [sender] — this doesn't match your normal inbox patterns."*

### Algorithm 5: Drift Detection (batch-level)
```python
# Run: every mining cycle (15 min) — lightweight
# Compare batch centroid to rolling historical centroid

def detect_drift(batch_embeddings, historical_centroid, threshold=0.15):
    """
    Compute centroid of new batch. Compare to historical centroid (exponential moving average).
    If cosine distance > threshold, flag drift.
    """
    batch_centroid = np.mean(batch_embeddings, axis=0)
    drift_score = cosine_distance(batch_centroid, historical_centroid)
    
    # Update historical centroid (EMA with alpha=0.1)
    new_historical = 0.9 * historical_centroid + 0.1 * batch_centroid
    
    return drift_score, drift_score > threshold, new_historical
```

**What it does:** Detects when the *nature* of incoming emails shifts. If the student suddenly starts receiving many emails about "graduation" when their historical centroid is dominated by "coursework" — that's drift. The pipeline triggers a cluster re-computation and generates a "new topic emerging" alert.

**Why EMA, not a window:** Exponential moving average weighs recent history more heavily but never forgets. A 30-day window would lose early-semester context. EMA with alpha=0.1 means the centroid slowly follows the student's evolving email patterns — but a sudden shift still triggers because the batch centroid jumps while the EMA hasn't caught up yet.

**How the agent uses it:** *"I'm noticing a shift in your email patterns — you've started receiving more emails about graduation and commencement. Want me to summarize what's coming up?"*

### Algorithm 6: Entity Resolution (via embeddings + graph neighborhood)
```python
# Run: every 6 hours, during GDS cycle
# Merges duplicate entities: "Prof. Smith" = "Dr. John Smith" = "jsmith@wgu.edu"

# Step 1: Find candidate pairs via embedding similarity
gds.knn.stream(
    G,
    nodeLabels=["Contact", "Person"],
    nodeProperties=["embedding"],  # need to add embeddings to Contact/Person nodes
    topK=3,
    similarityCutoff=0.8,
)

# Step 2: Verify via graph neighborhood overlap
# Two entities that share many EmailThread connections are likely the same person
# Jaccard similarity on shared EmailThread neighborhoods

# Step 3: LLM confirmation for ambiguous cases
# "Are 'Prof. Smith' and 'Dr. John Smith' the same person? Context: both connected to C950 emails"
```

**What it does:** Merges Contact and Person nodes that refer to the same real-world entity. The raw NER extracts "Prof. Smith", "Dr. Smith", "John Smith", "jsmith@wgu.edu" as separate nodes. Entity resolution connects them via `[:SAME_AS]` relationships.

**Why `[:SAME_AS]` instead of merging nodes:** Merging is destructive and loses provenance. If the resolution is wrong, we can't undo it. `[:SAME_AS]` is additive — the agent traverses it when needed, but the original nodes remain intact. If confidence is high (>0.9), we can merge later.

**Why three steps:** Embedding similarity alone produces false positives ("John Smith" the professor vs "John Smith" the student). Graph neighborhood overlap catches this — the professor connects to C950 emails, the student connects to social emails. The LLM step is expensive but only runs on ambiguous pairs (similarity 0.8-0.9, moderate neighborhood overlap).

---

## Indexes

```cypher
-- Lookup by student (data isolation on every query)
CREATE INDEX deadline_student IF NOT EXISTS FOR (d:Deadline) ON (d.student_email);
CREATE INDEX schedule_student IF NOT EXISTS FOR (s:ScheduleChange) ON (s.student_email);
CREATE INDEX financial_student IF NOT EXISTS FOR (f:FinancialEvent) ON (f.student_email);
CREATE INDEX grade_student IF NOT EXISTS FOR (g:GradeUpdate) ON (g.student_email);
CREATE INDEX action_student IF NOT EXISTS FOR (a:ActionItem) ON (a.student_email);
CREATE INDEX alert_student IF NOT EXISTS FOR (a:StudentAlert) ON (a.student_email);
CREATE INDEX cluster_student IF NOT EXISTS FOR (tc:TopicCluster) ON (tc.student_email);

-- Deduplication
CREATE CONSTRAINT deadline_id IF NOT EXISTS FOR (d:Deadline) REQUIRE d.id IS UNIQUE;
CREATE CONSTRAINT schedule_id IF NOT EXISTS FOR (s:ScheduleChange) REQUIRE s.id IS UNIQUE;
CREATE CONSTRAINT financial_id IF NOT EXISTS FOR (f:FinancialEvent) REQUIRE f.id IS UNIQUE;
CREATE CONSTRAINT grade_id IF NOT EXISTS FOR (g:GradeUpdate) REQUIRE g.id IS UNIQUE;
CREATE CONSTRAINT action_id IF NOT EXISTS FOR (a:ActionItem) REQUIRE a.id IS UNIQUE;
CREATE CONSTRAINT alert_id IF NOT EXISTS FOR (a:StudentAlert) REQUIRE a.id IS UNIQUE;

-- Mining state
CREATE INDEX email_mined IF NOT EXISTS FOR (e:EmailThread) ON (e.mined_at);
CREATE INDEX email_mining_version IF NOT EXISTS FOR (e:EmailThread) ON (e.mining_version);

-- GDS-computed properties (used in queries)
CREATE INDEX email_cluster IF NOT EXISTS FOR (e:EmailThread) ON (e.cluster_id);
CREATE INDEX email_anomaly IF NOT EXISTS FOR (e:EmailThread) ON (e.anomaly_score);
CREATE INDEX email_importance IF NOT EXISTS FOR (e:EmailThread) ON (e.importance_score);
CREATE INDEX contact_pagerank IF NOT EXISTS FOR (c:Contact) ON (c.pagerank);

-- Time-based queries (approaching deadlines, recent alerts)
CREATE INDEX deadline_due IF NOT EXISTS FOR (d:Deadline) ON (d.due_date);
CREATE INDEX alert_created IF NOT EXISTS FOR (a:StudentAlert) ON (a.created_at);
CREATE INDEX financial_due IF NOT EXISTS FOR (f:FinancialEvent) ON (f.due_date);

-- Vector indexes (already exist for EmailThread, add for CalendarEvent)
-- CREATE VECTOR INDEX email_embeddings ... (already exists)
-- CREATE VECTOR INDEX event_embeddings ... (already exists)
```

---

## Pipeline Execution Schedule

| Cycle | Frequency | What Runs | Cost |
|-------|-----------|-----------|------|
| **Email sync** | 15 min | Gmail API fetch → Neo4j graph builder | Free (API) |
| **LLM enrichment** | 15 min | New emails → Claude extraction → Golden record entities | ~$0.01/email |
| **Anomaly detection** | 15 min | Batch centroid vs cluster centroids (numpy) | Free (local) |
| **Drift detection** | 15 min | Batch centroid vs EMA historical (numpy) | Free (local) |
| **Alert generation** | 15 min | Diff new entities vs existing → StudentAlert nodes | Free (local) |
| **GDS full cycle** | 6 hours | Leiden → PageRank → KNN → entity resolution | Free (local) |
| **Cluster labeling** | 6 hours (after GDS) | Top subjects per cluster → Claude naming | ~$0.001/cluster |

**Decision:** Split into fast cycle (15 min, handles new emails) and slow cycle (6h, handles graph-wide computation). The fast cycle must be cheap — anomaly/drift detection use numpy, not GDS or LLM. The slow cycle is expensive (GDS projections + KNN) but runs infrequently. Total estimated cost: ~$0.50/day for a student with 50 emails/day.

---

## What This Schema Does NOT Include (and why)

### No "email body" storage in golden record
The full body stays in the Gmail API / raw sync layer. The golden record only stores extracted structured data + snippets for context. Storing full bodies would double storage for no query benefit — the agent can always fetch the original via `email_search`.

### No attachment content extraction (yet)
PDFs, DOCX, and images in attachments are not mined. This is a Phase 2 feature — requires OCR/parsing pipeline. The schema supports it: an attachment's extracted content would create the same entity types (Deadline, ActionItem, etc.) linked via `[:EXTRACTED]` to an `Attachment` node.

### No cross-student intelligence
ContactProfile is per-student. We don't aggregate "mariah.tester@wgu.edu is a Program Mentor" across students. This is a privacy decision — Student A's relationship with a contact may differ from Student B's. Cross-student enrichment is a future feature requiring explicit consent.

### No real-time streaming
The pipeline runs on a 15-minute cron, not on email arrival. Real-time would require a Gmail push notification webhook (pub/sub), which adds infrastructure complexity. 15 minutes is sufficient for a student use case — nothing in academia is urgent to the second.

### No GDS on the full graph every cycle
GDS algorithms (Leiden, PageRank, KNN) don't run every 15 min. They run every 6 hours or on drift. Reason: GDS requires projecting the graph into memory (~50MB for 5K emails), running iterative algorithms, and writing results back. Doing this every 15 min wastes compute and produces nearly identical results — community structure doesn't change in 15 minutes.

---

## Example Agent Queries Against Golden Record

```cypher
-- "What deadlines do I have coming up?"
MATCH (s:Student {email: $email})-[:HAS_EMAIL]->(e:EmailThread)-[:EXTRACTED]->(d:Deadline)
WHERE d.status = 'active' AND d.due_date >= date()
RETURN d.title, d.due_date, d.course_code, d.type
ORDER BY d.due_date

-- "What changed since yesterday?"
MATCH (a:StudentAlert {student_email: $email})
WHERE a.created_at > datetime() - duration('P1D')
RETURN a.type, a.title, a.priority
ORDER BY a.priority DESC, a.created_at DESC

-- "Tell me everything about C950"
MATCH (c:Course {code: 'C950'})
OPTIONAL MATCH (d:Deadline)-[:FOR_COURSE]->(c) WHERE d.status = 'active'
OPTIONAL MATCH (g:GradeUpdate)-[:FOR_COURSE]->(c)
OPTIONAL MATCH (s:ScheduleChange)-[:FOR_COURSE]->(c) WHERE s.status = 'active'
RETURN c, collect(DISTINCT d) AS deadlines, collect(DISTINCT g) AS grades, collect(DISTINCT s) AS changes

-- "How did this deadline change over time?"
MATCH chain = (current:Deadline {id: $id})-[:SUPERSEDES*]->(original:Deadline)
RETURN [n IN nodes(chain) | {title: n.title, due_date: n.due_date, created_at: n.created_at}]

-- "Who should I reply to first?" (PageRank-powered)
MATCH (c:Contact)-[:SENT]->(e:EmailThread)<-[:HAS_EMAIL]-(s:Student {email: $email})
WHERE NOT exists { (s)-[:HAS_EMAIL]->(:EmailThread)-[:MENTIONS]->(:ActionItem {type: 'reply_needed', completed: true}) }
RETURN c.email, c.pagerank, count(e) AS emails
ORDER BY c.pagerank DESC LIMIT 5

-- "Show me emails I might have missed" (anomaly-powered)
MATCH (s:Student {email: $email})-[:HAS_EMAIL]->(e:EmailThread)
WHERE e.anomaly_score > 0.35
RETURN e.subject, e.from_addr, e.date, e.anomaly_score
ORDER BY e.anomaly_score DESC LIMIT 10

-- "What topics are in my inbox?" (cluster-powered)
MATCH (tc:TopicCluster {student_email: $email})<-[:IN_CLUSTER]-(e:EmailThread)
RETURN tc.label, tc.email_count, tc.top_keywords
ORDER BY tc.email_count DESC

-- "Find emails similar to this one" (KNN-powered)
MATCH (e:EmailThread {subject: $subject, student_email: $email})-[s:SIMILAR]->(related:EmailThread)
RETURN related.subject, related.from_addr, related.date, s.score
ORDER BY s.score DESC

-- "Is anything new happening in my inbox?" (drift-powered)
MATCH (m:MiningRun {student_email: $email})
WHERE m.drift_detected = true
RETURN m.started_at, m.drift_score
ORDER BY m.started_at DESC LIMIT 5
```
