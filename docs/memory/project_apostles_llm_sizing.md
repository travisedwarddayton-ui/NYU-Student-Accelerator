---
name: project-apostles-llm-sizing
description: Apostles LLM-choice verdict — keep 30B-A3B for interactive generation; JSON failures are a decoder fix; HHEM faithfulness gate live; extraction can go small.
metadata: 
  node_type: memory
  type: project
  originSessionId: 60a494ad-48dc-4d0d-a871-103055fc3598
---

Deep-research verdict (2026-07-09, 107 agents, adversarially verified) on whether to swap the local `qwen3-30b` (Qwen3-30B-A3B-Instruct-2507 AWQ, MoE 3.3B-active, ~22.9GB on the 4090) for a smaller model, given Apostles is RAG-grounded (knowledge = retrieved coursework + patristic canon).

- **Premise "size only buys world-knowledge, so small is fine for grounded gen" was REFUTED (3-0).** Sub-7B models fail to use oracle-retrieved context 85-100% of the time and degrade MORE under distractor passages; 7-14B ~2× the grounded-reasoning error rate of 27-35B. But "faithfulness improves with size" was ALSO refuted — size is NOT a reliable predictor either way. ⇒ **A/B on our own patristic+coursework data before swapping interactive.** No head-to-head exists.
- **Keep the 30B-A3B for interactive Coach generation** (it's already 3B-active speed + 30B robustness + 262K context — a defensible near-optimal for a 24GB card). **Extraction/sweep CAN go small** (structured task).
- **JSON parse failures are a DECODER fix, not a size problem.** vLLM 0.21.0 honors `response_format:json_schema` (the top-level `guided_json` field is SILENTLY IGNORED by this build — verified). Added `schema=` to `app/qwen.py` chat()/chat_json(); E2 extraction now grammar-constrained → [E2] "no parseable JSON block" eliminated (4/4 clean). Constrained decoding guarantees FORMAT only, can hurt free-form reasoning (Tam et al.) — use for extraction schemas, validate elsewhere.
- **Faithfulness JUDGMENT is not size-bound** — a 110M detector matches GPT-4o. Wired **HHEM-2.1-open** (`vectara/hallucination_evaluation_model`, CPU, 84ms, fail-open) as an additive gate on the Coach judge (`app/grounding/faithfulness_hhem.py`, config `hhem_gate_enabled`/`hhem_threshold=0.3`): flips LLM-passed answers to unfaithful when context-consistency is clearly low. Verified 0.959 faithful / 0.028 hallucinated.

Serving/tiering: [[project-apostles-serving-capacity]]. Model server: [[local-llm-server]]. App: [[project-apostles]].
