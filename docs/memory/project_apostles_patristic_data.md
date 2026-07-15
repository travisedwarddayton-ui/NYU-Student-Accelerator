---
name: project_apostles_patristic_data
description: Apostles shared Patristics corpus + HARD RULE that patristic_data is in all LLM content.
metadata: 
  node_type: memory
  type: project
  originSessionId: 42debccf-5703-4aed-b44c-2ecb2e72bc9f
---

Shared reference corpus for [[project_apostles]] students — its OWN FalkorDB graph `patristic_data` (NOT student-isolated; it's a read-mostly library). Schema `app/patristics/schema.py`: `(:Father)-[:WROTE]->(:Work)-[:HAS_CHUNK]->(:PatristicChunk {text,embedding,ref})`.

**Contents (2026-07-07):** 22 Fathers / 25 works / **7,644 chunks, all embedded at 4096-d** (`qwen3-embedding-8b`). Sources: the Philokalia (Palmer–Sherrard–Ware, 3,994 chunks — COPYRIGHTED, local index only, never verbatim student-facing) + St John Chrysostom Homilies-on-John & collected Writings (NPNF/Schaff, 3,650 chunks — PUBLIC DOMAIN, safe student-facing).

**HARD RULE (Travis):** `patristic_data` shall ALWAYS be included in ALL LLM-generated content as contextualised (not primary) data. Single choke point = `app/patristics/context.py::patristic_overlay(query)`. Wired into: paper writer (via `paper_grounding` blend) + doc-chat (`doc_chat_graph._generate`). REMAINING generation surfaces (insights, dashboard synthesis, ~24 graphs) still to adopt the overlay.

**Embedding decision:** 1024-d was REJECTED (fragments the box's one embedding space — Populi + corpus-ontology are 8B/4096). Everything is 4096-d, one comparable space. Live query-time retrieval = keyword (the 30B owns the single 4090, embedder swapped out); semantic KNN lights up on swap/batch or a 2nd GPU. See [[feedback_periodic_4090_impact]].

**GPU swap — coordinated only:** swap via the host `gpu_swap_service` on `:8098` (`POST /ensure {mode:"embed"|"chat"}`, lock-serialized, wraps `model.sh`). NEVER run `model.sh` directly while :8098 is live — that race froze the box (see [[feedback_no_double_launch_heavy_jobs]]). Batch embed = `app.patristics.schema.embed_corpus()` (resumable, fills missing vectors only).
