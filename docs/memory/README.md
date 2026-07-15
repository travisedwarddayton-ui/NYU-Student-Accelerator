# Project memory — Apostles

Version-controlled snapshots of the cross-session assistant memory for this project.
These are the durable record of **decisions, state, and constraints** that aren't
derivable from the code alone — kept in git so any session (human or agent) shares the
same ground truth and doesn't re-litigate or undo settled decisions.

Authoritative, code-enforced constraints live in [`CLAUDE.md`](../../CLAUDE.md) and the
ADRs under [`docs/engineering/`](../engineering/); these files are the narrative/state
layer behind them. If a memory names a file, flag, or number, trust the code over the
memory — the memory reflects what was true when written.

Scope: only Apostles-related memories are mirrored here. Unrelated / personal memories
are deliberately excluded.

| File | What it records |
|------|-----------------|
| `project_apostles.md` | The app: Dio rebranded for Christian higher-ed; stack, hosting. |
| `project_apostles_confessional_isolation.md` | **DECISION** — canon per confession, coursework per institution, fail-closed; tenant provisioning state. |
| `project_apostles_institution_model.md` | Institution-level shared-corpus / entitlement model. |
| `project_apostles_concept_diagrams.md` | Coach/doc concept diagrams (mind maps via Kroki). |
| `project_apostles_llm_sizing.md` | LLM-choice verdict; JSON = decoder fix; HHEM gate. |
| `project_apostles_serving_capacity.md` | Capacity/tiering: 400 students is light; cost ≈ electricity. |
| `project_apostles_patristic_data.md` | Shared Patristics corpus. |
| `project_apostles_patristic_taxonomy.md` | Orthodox interpretive-lens taxonomy. |
| `project_apostles_crm.md` | CRM (apostles_crm.prospects) — the outreach + tradition data. |
| `project_apostles_gameplan.md` | Business plan / revenue targets. |
| `project_apostles_tam.md` | Total addressable market (Populi institutions). |
| `infra_apostles_cloudflare.md` | Public demo infra (Cloudflare tunnel, DNS). |
