# NYU source catalog + the 17 second reader stall

2026-08-10. Two defects found on the live demo (nyu.realtimedata.ai, `nyu-web-demo`
via `nyu-demo-proxy` :8091), both inherited from the Apostles fork.

## 1. The Coach "Reference sources" panel offered theology

### What was on screen

The panel rendered a heading of "Context shelves, background, never authority" over
five checkboxes: Second Temple & Jewish records, Classical philosophy, Islamic
sources, Modern scholarship, Gnostic texts. Their descriptions spoke of "the
Fathers", and the footer read "Uncheck a tradition to keep it out of your answers".
This is a secular university product shown to NYU core curriculum faculty.

### What was actually behind them

Worse than the branding. Live `GET /api/coach/config` returned `"ready": false` on
all five. Every one was backed by `graph_name="patristic_data"` with a `category`
filter, and in this deployment that graph content probes to **0 nodes**:

```
$ redis-cli GRAPH.QUERY patristic_data "MATCH (n) RETURN count(n)"
0
```

`sources.source_is_ready()` therefore fail closed on each, and `resolve_active()`
excluded them, exactly as designed. The three confessional lenses (Orthodox,
Catholic, Protestant) were in the same state on `patristic_data` / `western_data` /
`reformed_data`, and were invisible only because `test@nyu.edu` resolves to a D2C
self tenant and `keys_for_confessions(None, fail_closed=True)` drops anything
declaring a `tradition`.

So all eight rows were checkboxes that could never ground an answer. They
advertised sources the product does not have.

### Fix

`app/grounding/sources.py`: all eight registry rows removed. `coursework` is the
only entry, and it is the only live grounding pool in this deployment
(`nyu_student_test_nyu_edu`: 47 `LMSResource`, 23,517 `LMSChunk` across 7 courses).
They were removed rather than relabelled, because a relabelled dead shelf is still
a dead shelf.

Nothing else in the codebase referenced those keys. `TRADITION_ORDER` and
`TRADITION_LABELS` are emptied but kept, along with `tradition_label()` and
`order_traditions()`, which `coach_graph.py` and `patristics/library.py` import.
The comparison path is now inert and answers render as one plain block grouped
under "Your course materials" (`tradition_label(None)`).

`app/templates/coach.html`: panel copy rewritten. The hint now states the real
guarantee, which is the thing worth demoing to a faculty audience: the coach
answers only from the student's own assigned readings, and every claim is cited
back to the reading it came from.

### Adding a real NYU reference shelf later

Ingest the corpus into its own FalkorDB graph in the shape the coursework corpus
uses, then add one `Source(...)` row with `graph_name=<that graph>`,
`role="context"`, `default_on=False`. `source_is_ready()` content probes the graph
per request on a 60 second TTL, so the shelf appears when the corpus lands and
disappears if it is ever offloaded. No restart, no code change, and never a
checkbox for a corpus that is not there.

## 2. The document reader stalled ~17 seconds on every open

### Symptom

The reader pane sat blank for about 17 seconds on most materials, then the PDF
appeared.

### Measurement

```
/material/CCOL-UH-1013__Bhabha_Location-of-Culture              200   58 KB    0.006 s
/api/populi/file/<id>/view?reader=1                             200  107  B   17.436 s   <-- stall
/api/populi/file/<id>/insights                                  200  1.4 KB   0.010 s
/api/populi/file/<id>            (the 12.6 MB PDF itself)       200  12.6 MB  0.022 s
```

Repeat calls: 17.44 s, 18.29 s, 17.32 s. The same URL without `?reader=1`: 0.012 s.
The 107 byte body is `{"mode":"pdf", ...}`, the correct answer. The reader cannot
start pdf.js until `/view` answers, so the pane is blank for the whole parse.

### Cause

`app/populi/materials.py::render_document`, PDF branch with `reader=True`. It
checks `r.reader_html` for a cached reflow, and on a miss re-extracts text from the
original bytes to decide whether the PDF can be reflowed for the mobile reader. For
a scanned or unmappable font PDF that probe ends at `txt = ""` and the function
returns `{"mode": "pdf"}`.

**Only the positive outcome was memoised.** `r.reader_html` is written when the
reflow succeeds; the "this PDF cannot be reflowed" verdict was written nowhere, so
every single open re-parsed the whole file to reach the same conclusion. 37 of the
47 demo materials are in that bucket, so this was the normal case, not an edge one.

### Fix

Symmetric memo. The verdict is stored as `r.reader_pdf_only` and read on the same
fast path as `r.reader_html`.

- Keyed on `chunk_count`, so a re-ingest (including an OCR pass, which is what
  would make a scan reflowable) re-probes instead of staying pinned to a stale
  verdict.
- Written only on the clean probe path, never from the `except` branch, so a
  transient extraction failure cannot pin a document to pdf-only permanently.

### Verified

```
Bhabha  (12.6 MB scan)   call1 17.322 s   call2 0.014 s   call3 0.023 s
Fanon                    call1 17.082 s   call2 0.011 s
```

Response body byte identical before and after. All 37 cold materials were then
warmed once so the demo never pays first open cost.

## 3. Every "could not fully ground" answer served the same wrong diagram

### What was on screen

Under a refusal citing Bhabha, Said, Riis and Sinclair, the concept diagram was a
mind map rooted on `Smith_Decolonizing-Methodologies?` branching into Indigenous
Knowledge Systems, Western Academic Dominance, Research as Power and so on. Smith
is a real course material, but it belongs to CCOL-UH 1002, and the answer cited
nothing from that course.

### Cause, proven

`coach_graph.downgrade()` hands back a **constant** answer string, and sets
`grounded: True, abstained: False`. `diagram.py::_key()` hashed the answer text
only, excluding the title, even though the title becomes the mind map's root node
in `_wrap()`. So every downgraded answer in the app, on every surface, for every
question, hashed to one cache entry and served the mind map built from the first
downgrade ever recorded.

Verified rather than inferred:

```
sha256("mind|" + normalised downgrade string)
  = 9e4123ead04257f231c5d7c829968cb4f8c71f672fb5a6b0f94aa0c1815aebbf

nyu_accelerator.coach_diagrams._id
  = 9e4123ead04257f231c5d7c829968cb4f8c71f672fb5a6b0f94aa0c1815aebbf
    title  "Smith_Decolonizing-Methodologies?"
    at     2026-07-17T18:53:03Z
```

Someone typed that document name as a question on 2026-07-17, it downgraded, and
every downgrade for the three weeks since has been served that render.

### Fix

- `diagram.py::_key()` now hashes title plus text. Old entries keep their old keys
  and are simply never hit again, so nothing needed deleting.
- `coach.html` no longer requests a diagram when `grounding === 'downgraded'`. A
  refusal is not an explanation; there is nothing grounded to re-represent, which
  is the invariant the module docstring claims.

## Still open, not fixed here

- **"Explain the main argument of this week's reading" cannot ground.** "This week"
  has no referent: one `LMSLesson` is seeded in the whole demo
  (`nyu-demo-ccea1009x-week1`, on CCEA-UH 1009X). Retrieval falls back to a
  similarity sweep across all 7 courses, returns tangential chunks from four
  unrelated books, and the faithfulness gate correctly rejects what the generator
  built from them. The downgrade is the system working. The missing lesson data is
  the defect, and it is the single highest value thing to seed before the demo:
  the question a student actually asks is a deictic one.
