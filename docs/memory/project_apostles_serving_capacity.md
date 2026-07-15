---
name: project-apostles-serving-capacity
description: Apostles serving capacity — 400 students/mo is LIGHT for one 4090; vLLM batching IS the queue; tier background work; cost-to-serve ≈ electricity.
metadata: 
  node_type: memory
  type: project
  originSessionId: 60a494ad-48dc-4d0d-a871-103055fc3598
---

Capacity analysis (2026-07-09). Business floor = serve ~400 students/mo (see [[project-apostles-gameplan]]).

- **400 students/mo is a LIGHT load.** ~40 requests/student → ~16k/mo → ~2-3 req/min in busy hours, ~0.5 req/s peak. One 4090 with vLLM continuous-batching handles this with **10-25× headroom** (observed KV-cache use 3.6%). Going smaller is NOT required to hit 400 — it's for margin/headroom, not survival.
- **vLLM continuous-batching IS the queue** (the `Running/Waiting reqs` scheduler), and does high-concurrency GPU serving better than llama.cpp. So don't build a queue — tier the work.
- **Tier: interactive students on the GPU model; background/batch (patristic sweep, mining, briefings) on a separate tier** — llama.cpp-CPU (cheap, slow, overnight) OR a 2nd small model on GPU IF a smaller interactive model frees VRAM (~15GB). The real prize of "smaller" is freed VRAM, not tok/s (30B-A3B is already 3B-active fast).
- **Cost-to-serve ≈ electricity** — 4090 busy ~120h/mo at ~300W ≈ 36 kWh ≈ $5-15/mo for ALL inference. Local = near-zero marginal cost/student = what makes 400 students "make ends meet". Hosted API would be hundreds/mo.
- GPU note: a background patristic **extraction sweep runs INSIDE apostles-web-1** (per-container process, connects to vLLM as the web container's IP) and pins the 4090 during corpus builds — legitimate, resumable, not user activity.

Model verdict: [[project-apostles-llm-sizing]]. GPU: [[project-gpu-workload]], [[feedback-periodic-4090-impact]].
