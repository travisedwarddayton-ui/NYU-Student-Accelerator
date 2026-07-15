---
name: project-apostles-concept-diagrams
description: "Apostles concept-diagram service — Qwen emits C4-PlantUML, Kroki renders SVG, shown under every Coach + document-reader explanation."
metadata: 
  node_type: memory
  type: project
  originSessionId: 60a494ad-48dc-4d0d-a871-103055fc3598
---

Apostles turns every grounded explanation into a **C4-style concept diagram**
(illustration under the text) in both the Coach and the document reader. Built
2026-07-09. Part of [[project-apostles]] / [[project-apostles-patristic-data]].

**Pipeline:** `app/grounding/diagram.py::concept_diagram(text, title)` — Qwen
(`chat_json`) emits ONLY the C4-PlantUML *element lines* (we own the
`@startuml`/`!include <C4/C4_Container>`/`title`/`@enduml` wrapper, so the model
can't break it) → POST to **Kroki** `/plantuml/svg` → validate → ONE repair retry
feeding the render error back → **fail OPEN** (no diagram never breaks the answer)
→ cache by content hash (Mongo `coach_diagrams`) → return an SVG **data-URI**.

**Surface:** shared endpoint `POST /api/coach/diagram {text,title}` used by BOTH
`coach.html` and `material.html`; frontends AUTO-FETCH it after the text renders
(so text latency is unchanged) and inject a collapsible `<img>` (data-URI = XSS-safe).
The diagram re-represents already-faithfulness-gated text → introduces no new claims.
Generalises to any concept (validated: East/West sin comparison + single-concept grace).

**Config (`app/config.py`):** `kroki_url` (default public `https://kroki.io`;
point at a self-hosted kroki container for FULLY LOCAL rendering) + `diagrams_enabled`.
Rasterise SVG→PNG for viewing: `rsvg-convert -z 2 -b white`. Reusable `.puml`
pattern + samples in `~/Pictures/east-west-sin-c4*`.

**Cost:** one extra Qwen call per *new* explanation (cached after). On the single
4090 this serialises behind chat generation — a 2nd 4090 (or self-hosted kroki +
a dedicated diagram model) would let diagrams render off the conversational path.
