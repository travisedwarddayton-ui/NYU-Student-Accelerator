# NYU Student Accelerator

An AI-powered student platform for NYU students: one intelligent interface that
consolidates coursework, deadlines, email, study planning, and a Socratic
writing coach — the assistant plans around your real schedule and real
weaknesses instead of just displaying them.

## Stack

- **Backend:** FastAPI (Python 3.12) — `app/main.py`
- **Agents:** Node.js/TypeScript service — `agents/`, port 3100
- **Graph DB:** FalkorDB, one isolated graph per student
- **Registry:** MongoDB · **Sessions:** Redis
- **Embeddings:** Voyage AI `voyage-3-large` · **LLM:** local Qwen via OpenAI-compatible server
- **Pipelines:** ~24 LangGraph graphs

## Run

```bash
cp .env.example .env   # fill in secrets
docker compose up --build
# web UI on :8080
```

> ⚠️ This box also runs the upstream Apostles deployment. Host ports 8080,
> 8030, 6379, and 3110 collide with it — do not bring both stacks up on the
> same host without remapping ports.

## Provenance

Full-stack fork of the Apostles codebase (2026-07-15), rebranded for NYU.
It shares no git history, containers, volumes, or databases with the Apostles
installation and must be operated as a fully separate app.
