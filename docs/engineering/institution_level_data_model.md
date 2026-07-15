# Institution-Level Data Model — dedup without breaking isolation

Status: **DESIGN — approved direction (2026-07-09)**. Supersedes the implicit
"one isolated graph per student, materials duplicated per student" model for the
*shared reading-material* layer only. Private/sacred student data is untouched.

Related: `docs/engineering/patristic_lens_graph_nodes.md`,
`docs/engineering/patristic_concept_extraction_graph.md`, `CLAUDE.md` (§Hard Constraints).

---

## 1. Problem & goals

Today every reading material is ingested, embedded (Voyage/Qwen), and
concept-extracted **once per student**. 50 students in one section = 50× the GPU
work and 50× storage for byte-identical content. The tombstone that *should* make
ingestion idempotent is keyed per-student —
`app/sync/resource_concept_extraction.py`, `_id = "{student_email}:{resource_id}"`
— so the sharing is computed and then thrown away.

Three goals, in priority order:

1. **Isolation (non-negotiable).** A student can retrieve *only* the materials
   they are entitled to. Guarantee must be **testable**, not merely structural.
2. **Minimise duplication.** Store + GPU-process each unique material once, within
   its institution.
3. **Product lever.** The institution carries the **theological lens** (Reformed
   seminary vs. Orthodox seminary vs. D2C individual) as *config*, so one engine
   serves incompatible doctrinal framings simultaneously with **zero code
   branches** — folds into `[[project-apostles-patristic-taxonomy]]`.

## 2. Core model — three tiers

```
TIER 1  INSTITUTION            Mongo doc: identity + lens config (traditions, councils, corpora)
                               ── the tenant boundary AND the product's doctrinal dial

TIER 2  SHARED CORPUS          FalkorDB graph  corpus_<institution_id>
        (per institution)      Material{content_hash} ─HAS_CHUNK→ Chunk ─MENTIONS→ Concept
                               • ingested/embedded/extracted ONCE per (institution, content_hash)
                               • carries NO student identity — nothing personal to leak
                               • read-only to students

TIER 1½ PER-STUDENT GRAPH      student_<email>   (isolation invariant UNCHANGED)
        (overlay = the ACL)    (Student{email, institution_id})
                                 ├─[:ENTITLED_TO {course, section, assigned_at, progress}]→ MaterialRef{content_hash}
                                 ├─ annotations, highlights, mastery, chat refs
                                 ├─ their essays/papers  (unique hash → never dedups → private, no special-case)
                                 └─ grades, formation  (SACRED — never enters a shared corpus)
```

**Isolation is enforced at Tier 1½ (the entitlement allow-list), not by physical
separation of content.** The shared corpus is a content-addressable blob store;
possessing a `content_hash` in your own `ENTITLED_TO` set is the *capability* to
read it. Hashes only ever originate from the student's own private graph, so there
is no path to another student's content, and no back-edge from a shared chunk to
"who references me" that a student can query.

## 3. Institution identity & resolver

New: `institution_id` — a stable, sanitisable tenant key.

| Mode        | `institution_id` source                            | Notes |
|-------------|----------------------------------------------------|-------|
| **B2B2C**   | **Populi tenant** (each college = one Populi instance) | authoritative when portal login is Populi |
| **D2C**     | **the signup email address** (each consumer = own single-tenant) | explicit product mode, not a fallback |
| SSO         | Entra/Okta tenant or email domain (see `app/auth/detect.py`) | when not Populi |
| **Unknown** | **degenerate → the student's own email** (private, no dedup) | **FAIL-CLOSED**: never guess a tenant |

**Fail-closed rule (HARD):** dedup is an optimisation that engages *only* when the
institution is resolved with certainty. If uncertain, `institution_id = student_email`
→ the corpus is `corpus_<email>` → behaves exactly like today (private, no sharing).
We never risk mis-attributing content across tenants to save storage.
(Ref: `[[feedback_never_assume]]`, `[[feedback_never_destructive_on_shared_data]]`.)

Resolver lives at auth (`app/auth/`), writes `institution_id` onto the Student
(Mongo `dio` student doc **and** the graph `Student` node) at `upsert_student`.

## 4. Data-model changes (concrete)

### 4a. Graph naming — mirror the existing pattern
`app/neo4j_driver.py` already does `select_graph(settings.falkor_db_prefix + _sanitise_id(id))`
(`falkor_db_prefix='student_'`). Add a parallel corpus accessor:

```python
# app/config.py
falkor_corpus_prefix: str = 'corpus_'

# app/neo4j_driver.py
def get_corpus_graph(institution_id: str):
    return falkor_client.select_graph(settings.falkor_corpus_prefix + _sanitise_id(institution_id))
```
`_sanitise_id` is mirrored in `agents/src/tools/neo4j.ts` — **add the corpus
accessor there too** so Python and TS resolve the same graph name.

### 4b. Student node — new dimension
`institution_id: str` on the `Student` graph node + Mongo student doc. Three-layer
governance (`CLAUDE.md`): if a Pydantic model gains it, also add migration +
enforcer registration. (Student is currently a graph node + Mongo doc, no Pydantic
model — confirm at implementation whether an enforcer rule is needed.)

### 4c. Shared-corpus node shape
Reuse the patristic corpus shape (so the existing concept-extraction LangGraph runs
unchanged — it's already parameterised by `graph_name` after the last commit):
```
(:Material {content_hash, source_ref, title, kind, institution_id, ingested_at})
   -[:HAS_CHUNK]-> (:Chunk {id, ordinal, text, embedding, content_hash})
       -[:MENTIONS]-> (:Concept {name_key, ...})
```
`content_hash` = sha256 of **normalised extracted text** (we already compute this:
`syllabus_resource_pipeline/fetch.py` `content_hash`, `resource_concept_extraction._chunks_hash`).
Robust to re-uploads / cross-course reuse; brittle resource-ids are NOT the key.

### 4d. Entitlement overlay (per-student, isolation boundary)
```
MERGE (s:Student {email:$email})
MERGE (m:MaterialRef {content_hash:$hash})       // lightweight pointer in the student's own graph
MERGE (s)-[e:ENTITLED_TO]->(m)
  SET e.course=$course, e.section=$section, e.assigned_at=$ts
```

### 4e. Re-key the dedup tombstone (the bleed-stop)
`app/sync/resource_concept_extraction.py`:
```
_id = f"{student_email}:{resource_id}"      →      _id = f"{institution_id}:{content_hash}"
```
Content-addressed + institution-scoped + resource-id-independent → the same content
in two courses at the same college dedups. On a hit: **copy** cached vector +
concepts into the corpus / link the student; **do not** re-embed or re-extract.

### 4f. Institution config — the lens dial (Tier 1)
Mongo collection `institutions`:
```json
{ "_id": "<institution_id>",
  "display_name": "...",
  "mode": "b2b2c" | "d2c",
  "grounding_corpora": ["patristic_data"],        // Orthodox seminary
  "traditions": ["eastern_orthodox"],
  "councils": ["nicaea_i", ... ],                  // council-set as day-1 param
  "comparative_lens": false }
```
A Reformed institution → `grounding_corpora:["western_data", ...]`,
`traditions:["reformed"]`. `patristic_overlay()` / the Coach read this config to
pick which corpus/tradition grounds generation — **no `if reformed:` branches**.
(This is where "compatible with Reformed and Orthodox at the same time" lives.)

## 5. Retrieval — the single gated choke-point

**Every** student-facing read of shared content goes through one function. Nothing
else may touch a `corpus_*` graph for a student.

```python
def retrieve_for_student(email: str, query: str, k: int = 12) -> list[dict]:
    inst = student_institution(email)                 # from Student node
    sg   = get_student_graph(email)
    entitled = [r[0] for r in sg.query(               # STEP 1 — inside student's own graph only
        "MATCH (:Student {email:$e})-[:ENTITLED_TO]->(m:MaterialRef) "
        "RETURN m.content_hash", {"e": email}).result_set]
    if not entitled:
        return []                                     # FAIL-CLOSED — no allow-list, no content
    cg = get_corpus_graph(inst)                       # STEP 2 — shared corpus, MANDATORY gate
    return cg.query(
        "MATCH (m:Material)-[:HAS_CHUNK]->(c:Chunk) "
        "WHERE m.content_hash IN $hashes "            # can ONLY return entitled material
        "RETURN c.text, c.content_hash, m.title "
        "ORDER BY <lexical/vector score> LIMIT $k",
        {"hashes": entitled, "k": k}).result_set
```

**Isolation contract (the testable invariants):**
- I1 — `entitled` is derived *only* from the caller's own `student_<email>` graph.
- I2 — the corpus query **always** carries `WHERE ... IN $entitled`; empty ⇒ `[]`.
- I3 — a student can only reach `corpus_<their institution_id>`.
- I4 — shared Chunk/Material carry **no** `student_email`; nothing personal to leak.

**CI red-team test:** seed students A, B in the same institution with disjoint
entitlements over a shared material; assert `retrieve_for_student(A, …)` can never
surface a `content_hash` present only in B's `ENTITLED_TO`, and that a forged empty
allow-list returns `[]` (never "all"). This is the guarantee we ship on.

**Callers to route through it:** `app/api/coach.py` (`/coach/chat`,
`/coach/concept/*/chat`), dashboard view composers, `app/graph/semantic_search`.

## 6. Ingestion path change

`app/sync/course_sync_graph.py` / `content_extractor` per material:
```
text → normalise → content_hash
  tombstone_get(institution_id, content_hash):
    HIT  → link student (ENTITLED_TO) ; DONE   (no embed, no extract — the win)
    MISS → ingest ONCE into corpus_<inst> (chunk→embed→concept-extract via the
           graph_name-parameterised sweep) ; tombstone_set ; link student
```
Idempotent by construction; safe to re-run; unchanged content is skipped.

## 7. Deletion & GC (refcount, server-side only)

- Delete student ⇒ drop their `student_<email>` graph + `ENTITLED_TO` overlay ⇒
  `retrieve_for_student` returns `[]`. Their view of the data is gone.
- Shared material persists for others via a **server-side refcount** in Mongo
  (`institutions`/`materials`), **never student-queryable**. GC a Material only when
  its entitlement count hits 0. Non-personal reading content isn't the student's
  personal data, so this satisfies "deletable in one action" for *their* data.

## 8. One-time idempotent backfill

Migration graph (a LangGraph, per `[[feedback_langgraph_imperative]]`; idempotent +
resumable per `[[feedback_genuine_langgraph_decomposition]]`):
1. For each existing student: resolve `institution_id`; hash each of their chunks.
2. Promote unique `(institution_id, content_hash)` into `corpus_<inst>` (skip if
   present).
3. Rewrite the student's material nodes as `ENTITLED_TO` overlay links.
4. Verify: every pre-existing student-visible material is still reachable via
   `retrieve_for_student` (no coverage regression) before deleting the old
   per-student copies. Fail-closed: never delete an original until its shared
   replacement is proven reachable.

## 9. Phased rollout

- **P0 — bleed-stop (day, no migration):** re-key tombstone (§4e) to
  `{institution_id}:{content_hash}` with `institution_id` resolved-or-degenerate.
  Stops duplicate GPU work immediately; graph shape + isolation unchanged.
- **P1 — identity:** institution resolver + `institution_id` on Student (§3, §4b).
- **P2 — shared corpus + choke-point:** `get_corpus_graph`, `Material/Chunk`,
  `ENTITLED_TO`, `retrieve_for_student`, route Coach/search through it, ship the
  CI red-team test (§4–5). Migration `004_institution_level.cypher`.
- **P3 — backfill (§8)** then retire per-student material copies.
- **P4 — lens config (§4f):** `institutions` collection wired into `patristic_overlay`
  / Coach → Reformed & Orthodox tenants co-exist.

## 10. Decisions locked / open

- LOCKED: per-institution granularity; content-hash dedup key; Populi tenant =
  institution for B2B2C; **D2C signup email = institution**; fail-closed to private.
- OPEN: does an existing Populi field give a stable tenant id, or do we derive it
  from the portal host? (confirm during P1). Whether `institution_id` warrants a
  formal enforcer rule (confirm P2 against `app/schema/enforcer.py`).
