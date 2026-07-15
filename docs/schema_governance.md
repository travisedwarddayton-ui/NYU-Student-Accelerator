# Schema Governance & Multi-Tenant Data Isolation

## Part 1: Schema Immutability

### Problem
The golden record schema must not drift. A developer adds a field to Deadline, another renames a relationship, a third changes an enum value — and suddenly the mining pipeline writes data the agent can't read, or worse, the agent hallucinates based on stale schema assumptions.

### Solution: Three enforcement layers

#### Layer 1: Neo4j Constraints (database-level)
Hard enforcement. Neo4j rejects writes that violate these. No code can bypass them.

```cypher
-- Required properties: if code tries to create a Deadline without id, Neo4j rejects
CREATE CONSTRAINT deadline_id IF NOT EXISTS FOR (d:Deadline) REQUIRE d.id IS UNIQUE;
CREATE CONSTRAINT deadline_required IF NOT EXISTS FOR (d:Deadline) REQUIRE (d.id, d.student_email, d.status, d.confidence, d.created_at) IS NOT NULL;

CREATE CONSTRAINT schedule_id IF NOT EXISTS FOR (s:ScheduleChange) REQUIRE s.id IS UNIQUE;
CREATE CONSTRAINT schedule_required IF NOT EXISTS FOR (s:ScheduleChange) REQUIRE (s.id, s.student_email, s.status, s.confidence, s.created_at) IS NOT NULL;

CREATE CONSTRAINT financial_id IF NOT EXISTS FOR (f:FinancialEvent) REQUIRE f.id IS UNIQUE;
CREATE CONSTRAINT financial_required IF NOT EXISTS FOR (f:FinancialEvent) REQUIRE (f.id, f.student_email, f.status, f.confidence, f.created_at) IS NOT NULL;

CREATE CONSTRAINT grade_id IF NOT EXISTS FOR (g:GradeUpdate) REQUIRE g.id IS UNIQUE;
CREATE CONSTRAINT grade_required IF NOT EXISTS FOR (g:GradeUpdate) REQUIRE (g.id, g.student_email, g.status, g.confidence, g.created_at) IS NOT NULL;

CREATE CONSTRAINT action_id IF NOT EXISTS FOR (a:ActionItem) REQUIRE a.id IS UNIQUE;
CREATE CONSTRAINT action_required IF NOT EXISTS FOR (a:ActionItem) REQUIRE (a.id, a.student_email, a.status, a.confidence, a.created_at) IS NOT NULL;

CREATE CONSTRAINT alert_id IF NOT EXISTS FOR (a:StudentAlert) REQUIRE a.id IS UNIQUE;
CREATE CONSTRAINT alert_required IF NOT EXISTS FOR (a:StudentAlert) REQUIRE (a.id, a.student_email, a.type, a.priority, a.status, a.created_at) IS NOT NULL;

CREATE CONSTRAINT cluster_required IF NOT EXISTS FOR (tc:TopicCluster) REQUIRE (tc.id, tc.student_email, tc.created_at) IS NOT NULL;
```

**Decision:** Community edition supports uniqueness constraints and property existence constraints (Neo4j 5.x). Property type constraints (e.g., `REQUIRE d.confidence IS :: FLOAT`) are Enterprise-only, so type enforcement happens in the Python validation layer.

#### Layer 2: Migration System (version-controlled)
Every schema change is a numbered migration file. No ad-hoc Cypher against production.

```
app/schema/
├── migrations/
│   ├── 001_initial_schema.cypher       # Base EmailThread, Contact, Student, etc.
│   ├── 002_golden_record_entities.cypher  # Deadline, ScheduleChange, etc.
│   ├── 003_gds_computed_fields.cypher     # cluster_id, anomaly_score, importance_score
│   ├── 004_topic_clusters.cypher          # TopicCluster nodes + IN_CLUSTER relationships
│   └── ...
├── schema_version.py                    # Reads/writes current version from Neo4j
└── migrate.py                          # Runs pending migrations on startup
```

Each migration:
1. Is idempotent (`IF NOT EXISTS` on every constraint/index)
2. Is forward-only (no rollbacks — rollbacks are new migrations that undo)
3. Is tracked in Neo4j: `(:SchemaMigration {version: 4, applied_at: datetime(), checksum: "sha256..."})`
4. Runs automatically on container startup, before any reads/writes

**Decision:** No rollback support. Rolling back a schema migration in a graph database is dangerous — you might delete constraints that existing data depends on. Instead, if migration 004 was wrong, migration 005 fixes it. Every migration is appended, never modified after deployment.

#### Layer 3: Pydantic Models (application-level)
The single source of truth for what a Deadline looks like. Every write to Neo4j goes through these models.

```python
# app/schema/models.py

from pydantic import BaseModel, Field
from datetime import datetime
from enum import Enum
from typing import Optional

class EntityStatus(str, Enum):
    ACTIVE = "active"
    SUPERSEDED = "superseded"
    COMPLETED = "completed"
    EXPIRED = "expired"
    DISMISSED = "dismissed"

class Priority(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    NORMAL = "normal"
    LOW = "low"

class DeadlineType(str, Enum):
    ASSESSMENT = "assessment"
    ENROLLMENT = "enrollment"
    PAYMENT = "payment"
    REGISTRATION = "registration"
    FORM = "form"
    OTHER = "other"

class Deadline(BaseModel):
    id: str
    title: str
    due_date: str
    course_code: Optional[str] = None
    type: DeadlineType
    status: EntityStatus = EntityStatus.ACTIVE
    confidence: float = Field(ge=0.0, le=1.0)
    student_email: str
    created_at: datetime

class ScheduleChangeType(str, Enum):
    TIME = "time"
    LOCATION = "location"
    CANCELLATION = "cancellation"
    ADDITION = "addition"
    INSTRUCTOR = "instructor"

class ScheduleChange(BaseModel):
    id: str
    description: str
    change_type: ScheduleChangeType
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    effective_date: Optional[str] = None
    course_code: Optional[str] = None
    status: EntityStatus = EntityStatus.ACTIVE
    confidence: float = Field(ge=0.0, le=1.0)
    student_email: str
    created_at: datetime

class FinancialEventType(str, Enum):
    TUITION = "tuition"
    SCHOLARSHIP = "scholarship"
    REFUND = "refund"
    FEE = "fee"
    FINANCIAL_AID = "financial_aid"
    PAYMENT_CONFIRMATION = "payment_confirmation"

class FinancialEvent(BaseModel):
    id: str
    title: str
    type: FinancialEventType
    amount: Optional[float] = None
    currency: Optional[str] = "USD"
    due_date: Optional[str] = None
    status: EntityStatus = EntityStatus.ACTIVE
    action_required: bool = False
    confidence: float = Field(ge=0.0, le=1.0)
    student_email: str
    created_at: datetime

class GradeUpdate(BaseModel):
    id: str
    course_code: Optional[str] = None
    assessment: Optional[str] = None
    result: str
    score: Optional[float] = None
    date: str
    status: EntityStatus = EntityStatus.ACTIVE
    confidence: float = Field(ge=0.0, le=1.0)
    student_email: str
    created_at: datetime

class ActionItemType(str, Enum):
    FORM = "form"
    SURVEY = "survey"
    DOCUMENT_UPLOAD = "document_upload"
    REPLY_NEEDED = "reply_needed"
    APPOINTMENT = "appointment"
    REGISTRATION = "registration"
    OTHER = "other"

class ActionItem(BaseModel):
    id: str
    description: str
    type: ActionItemType
    priority: Priority = Priority.NORMAL
    due_date: Optional[str] = None
    completed: bool = False
    status: EntityStatus = EntityStatus.ACTIVE
    confidence: float = Field(ge=0.0, le=1.0)
    student_email: str
    created_at: datetime

class AlertType(str, Enum):
    NEW_DEADLINE = "new_deadline"
    CHANGED_DEADLINE = "changed_deadline"
    APPROACHING_DEADLINE = "approaching_deadline"
    FINANCIAL = "financial"
    GRADE = "grade"
    ACTION_REQUIRED = "action_required"
    PATTERN = "pattern"
    MISSING_RESPONSE = "missing_response"
    NEW_TOPIC = "new_topic"
    ANOMALY = "anomaly"
    CONTACT_SPIKE = "contact_spike"

class AlertStatus(str, Enum):
    NEW = "new"
    SEEN = "seen"
    DISMISSED = "dismissed"
    ACTIONED = "actioned"

class StudentAlert(BaseModel):
    id: str
    type: AlertType
    title: str
    body: str
    priority: Priority
    status: AlertStatus = AlertStatus.NEW
    entity_type: str
    student_email: str
    created_at: datetime
    seen_at: Optional[datetime] = None
    dismissed_at: Optional[datetime] = None
```

**Decision:** Pydantic validates before Neo4j sees the data. This catches type errors (confidence = "high" instead of 0.8), enum violations (status = "done" instead of "completed"), and missing fields — all of which Neo4j Community can't enforce at the type level. The models are also the contract between the LLM enrichment output and the graph writer — Claude returns JSON, Pydantic validates it, Neo4j stores it.

#### How the three layers interact
```
LLM returns JSON → Pydantic validates (rejects bad types/enums)
    → Cypher writes to Neo4j (rejects missing required fields)
    → Migration system ensures schema exists (runs on startup)
```

If any layer fails, the write is rejected and the email is marked for retry. No partial writes, no silent corruption.

---

## Part 2: Multi-Tenant Data Isolation

### Problem
Thousands of students, one Neo4j database (Community edition). Every query must be scoped to a single student. A bug in a Cypher query that forgets `WHERE student_email = $email` leaks data across students.

### Approach: Tenant Prefix + Query Guard + Future Sharding Path

#### Option A (rejected): Separate database per student
Neo4j Enterprise supports multi-database. One database per student = perfect isolation. But:
- Enterprise license is ~$36K/year
- 1000 students = 1000 databases = operational nightmare
- GDS can't project across databases (no cross-student analytics if we ever want them)

**Rejected** for cost and operational complexity.

#### Option B (rejected): Node label per student (`:Student_abc123`)
Dynamic labels like `:EmailThread_abc123` give Neo4j-level isolation per label. But:
- Breaks every Cypher query (can't write generic `MATCH (e:EmailThread)`)
- GDS projections need explicit label lists (can't project dynamically)
- Index explosion: every label needs its own indexes
- Neo4j's query planner struggles with >100 unique labels

**Rejected** for query complexity and GDS incompatibility.

#### Option C (selected): Composite tenant key on every node

Every node that contains student data has a `tenant_id` property:

```
tenant_id = hash(student_email + university_domain)[:12]
```

Example: `tenant_id = "a3f8b2c1d4e5"` for `tseal3@wgu.edu`

**Why hash, not raw email:**
- Fixed length (12 chars) — consistent index behavior
- No PII in the property — if someone dumps node properties, they see a hash, not an email
- Deterministic — same input always produces same hash
- Short enough for index efficiency, long enough to avoid collisions at 10K students

**`student_email` stays as a separate property** — the agent needs it for display ("Hi Travis"). `tenant_id` is for isolation; `student_email` is for presentation. They're redundant intentionally — defense in depth.

#### Query Guard: Every Neo4j query MUST include tenant_id

```python
# app/schema/tenant.py

import hashlib

def tenant_id(student_email: str, university_domain: str) -> str:
    """Deterministic tenant ID from student identity."""
    raw = f"{student_email.lower().strip()}:{university_domain.lower().strip()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:12]

class TenantQueryGuard:
    """
    Wraps Neo4j session to enforce tenant_id on every query.
    Raises TenantViolation if a write query doesn't include tenant_id parameter.
    """
    
    def __init__(self, session, tenant_id: str):
        self._session = session
        self._tenant_id = tenant_id
    
    def run(self, cypher: str, **params):
        # Inject tenant_id into every query
        params["tenant_id"] = self._tenant_id
        
        # Verify query references tenant_id (write queries only)
        upper = cypher.upper()
        is_write = any(kw in upper for kw in ["CREATE", "MERGE", "SET", "DELETE"])
        if is_write and "$tenant_id" not in cypher and "tenant_id" not in cypher:
            raise TenantViolation(
                f"Write query must include tenant_id. Query: {cypher[:100]}"
            )
        
        return self._session.run(cypher, params)

class TenantViolation(Exception):
    pass
```

**Decision:** The guard is a wrapper, not a Neo4j plugin. It runs in Python, not in the database. This means:
- A developer writing raw Cypher in a debug console can bypass it (acceptable — that's an admin)
- All application code goes through the guard (enforced via code review + the wrapper being the only exported session factory)
- Read queries get `tenant_id` injected but don't fail if they don't filter by it (some reads are cross-tenant by design, like `SHOW DATABASES`)

#### Index Strategy for Tenant Isolation

```cypher
-- Composite indexes: tenant_id + commonly filtered property
-- These make tenant-scoped queries fast even at 10K students

CREATE INDEX email_tenant IF NOT EXISTS FOR (e:EmailThread) ON (e.tenant_id, e.date);
CREATE INDEX deadline_tenant IF NOT EXISTS FOR (d:Deadline) ON (d.tenant_id, d.status);
CREATE INDEX alert_tenant IF NOT EXISTS FOR (a:StudentAlert) ON (a.tenant_id, a.status);
CREATE INDEX cluster_tenant IF NOT EXISTS FOR (tc:TopicCluster) ON (tc.tenant_id);
CREATE INDEX contact_profile_tenant IF NOT EXISTS FOR (cp:ContactProfile) ON (cp.tenant_id);
CREATE INDEX action_tenant IF NOT EXISTS FOR (a:ActionItem) ON (a.tenant_id, a.status);
CREATE INDEX financial_tenant IF NOT EXISTS FOR (f:FinancialEvent) ON (f.tenant_id, f.status);
CREATE INDEX grade_tenant IF NOT EXISTS FOR (g:GradeUpdate) ON (g.tenant_id);
CREATE INDEX mining_tenant IF NOT EXISTS FOR (m:MiningRun) ON (m.tenant_id);
```

**Decision:** Composite indexes (tenant_id + another field) instead of just tenant_id alone. Reason: every query already filters by tenant_id — the second field in the composite lets Neo4j use a single index scan for `WHERE tenant_id = $tid AND status = 'active'` instead of index scan + filter.

#### GDS Projections in Multi-Tenant

GDS projections are **per-tenant**. When the 6h GDS cycle runs for student A, it projects only their subgraph:

```python
# Project only this student's data
gds.graph.project.cypher(
    f"email-graph-{tenant_id}",
    # Node query — filtered by tenant
    """
    MATCH (n)
    WHERE n.tenant_id = $tenant_id OR n:University OR n:Course
    RETURN id(n) AS id, labels(n) AS labels,
           n.embedding AS embedding
    """,
    # Relationship query — only edges between tenant's nodes
    """
    MATCH (a)-[r]->(b)
    WHERE a.tenant_id = $tenant_id OR b.tenant_id = $tenant_id
    RETURN id(a) AS source, id(b) AS target, type(r) AS type
    """,
    parameters={"tenant_id": tenant_id}
)
```

**Decision:** Cypher-based projection (not native) because native projection can't filter by property — it projects all nodes of a label. With 10K students and 50M emails, projecting the entire graph into memory to run one student's PageRank is wasteful. Cypher projection filters first, projects second.

**Tradeoff:** Cypher projection is ~3x slower than native for the same data volume. But it projects 5K nodes (one student) instead of 50M (all students) — net result is much faster.

#### Future Sharding Path (when to move off single-instance)

| Scale | Architecture | Trigger |
|-------|-------------|---------|
| **1-100 students** | Single Neo4j Community, tenant_id isolation | Current |
| **100-1,000 students** | Single Neo4j Enterprise, multi-database (one DB per university) | When query latency > 500ms at p95 |
| **1,000-10,000 students** | Neo4j Aura (managed), one DB per university, read replicas | When ops burden exceeds 10h/month |
| **10,000+ students** | Neo4j Fabric (federated), one DB per university, central catalog | When single-instance memory > 64GB |

**Decision:** Design for the current scale (1-100 students) but make the migration path clear. The `tenant_id` pattern works at every scale — it's additive. At 100 students, we add database-per-university on Enterprise (tenant_id still exists within each DB for student isolation). At 10K, we federate across instances. The code never changes — only the connection routing.

#### What tenant_id goes on (and what it doesn't)

**Gets tenant_id:**
Every node that contains student-specific data:
- EmailThread, Deadline, ScheduleChange, FinancialEvent, GradeUpdate, ActionItem
- ContactProfile, StudentAlert, TopicCluster, MiningRun
- Student (tenant_id = their own hash — for consistency)

**Does NOT get tenant_id:**
Shared reference data:
- University (shared across all students at that university)
- Course (shared — "C950" is the same course for every WGU student)
- Contact (the raw contact — shared. ContactProfile is per-tenant)

**Decision:** Contact is shared because "mariah.tester@wgu.edu" exists independently of any student. ContactProfile is per-tenant because my relationship with Mariah differs from yours. This saves storage (one Contact node vs 1000 copies) and enables future cross-student features (if consented): "Mariah Tester is a mentor for 47 students."

---

## Part 3: How Schema + Tenancy Work Together

### Write path (mining pipeline)
```
1. Gmail sync fetches new emails for tseal3@wgu.edu
2. tenant_id = hash("tseal3@wgu.edu:wgu.edu")[:12] → "a3f8b2c1d4e5"
3. LLM enrichment returns JSON: {type: "deadline", title: "D191 OA", due_date: "2026-04-15", ...}
4. Pydantic validates: Deadline(id=..., tenant_id="a3f8b2c1d4e5", ...)  → passes
5. TenantQueryGuard wraps the Neo4j session with tenant_id="a3f8b2c1d4e5"
6. MERGE (d:Deadline {id: $id}) SET d.tenant_id = $tenant_id, d.title = $title, ...
7. Neo4j constraint checks: id is unique, required fields are present → passes
8. Write succeeds
```

### Read path (agent query)
```
1. Student asks: "What deadlines do I have?"
2. Agent calls neo4j_query with student_email → resolved to tenant_id
3. TenantQueryGuard injects tenant_id parameter
4. Cypher: MATCH (d:Deadline {tenant_id: $tenant_id}) WHERE d.status = 'active' RETURN ...
5. Composite index (tenant_id, status) → fast scan of just this student's deadlines
6. Results returned — no other student's data visible
```

### Schema change path (migration)
```
1. Developer wants to add "urgency" field to Deadline
2. Creates app/schema/migrations/005_deadline_urgency.cypher
3. Adds urgency: Optional[str] to Deadline Pydantic model
4. On next deploy, migrate.py runs migration 005
5. Existing Deadline nodes get urgency=null (no backfill needed — Optional field)
6. SchemaMigration node created: version=5
7. Agent's system prompt is updated to mention the new field
```
