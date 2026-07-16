from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Redis (sessions)
    redis_url: str = "redis://localhost:6379/0"

    # App
    secret_key: str = "change-me-in-production"
    env: str = "development"

    # Microsoft OAuth
    microsoft_client_id: str = ""
    microsoft_client_secret: str = ""
    microsoft_redirect_uri: str = "http://localhost:8000/auth/callback/microsoft"

    # Google OAuth
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/auth/callback/google"

    # Agent service
    agent_service_url: str = "http://agents:3100"

    # FalkorDB (per-student database isolation)
    falkor_host: str = 'localhost'
    falkor_port: int = 6379
    falkor_password: str = ''
    falkor_db_prefix: str = 'nyu_student_'
    # Shared, deduplicated reading-material corpora — one graph per institution
    # (nyu_corpus_<institution_id>). See docs/engineering/institution_level_data_model.md.
    falkor_corpus_prefix: str = 'nyu_corpus_'

    # MongoDB (student registry — identity, OAuth tokens, sync state)
    mongo_uri: str = 'mongodb://mongodb:27017'
    mongo_db: str = 'nyu_accelerator'
    mongo_students_collection: str = 'students'
    mongo_institutions_collection: str = 'institutions'

    # Concept-diagram service (C4-PlantUML rendered via Kroki). Defaults to the
    # self-hosted kroki container in docker-compose (fully local, CPU-only — nothing
    # leaves the box). Override KROKI_URL=https://kroki.io to use the public service.
    kroki_url: str = 'http://kroki:8000'
    diagrams_enabled: bool = True

    # HHEM-2.1-open faithfulness gate (110M cross-encoder, CPU) layered on the Coach
    # LLM judge. Independent, cheap (~84ms), fail-open. An answer scoring below
    # hhem_threshold against its retrieved context is treated as unfaithful (triggers
    # the existing retry→downgrade path). Conservative threshold to avoid blocking
    # borderline-but-grounded answers; tune from logs.
    hhem_gate_enabled: bool = True
    hhem_model: str = 'vectara/hallucination_evaluation_model'
    hhem_threshold: float = 0.3
    # above this, HHEM alone confirms faithfulness and the (expensive) LLM
    # judge is skipped; between the two thresholds the LLM judge decides
    hhem_fast_accept: float = 0.55

    # Confessional isolation gate. When ON, a student's available grounding sources
    # are capped by their INSTITUTION's confession(s); an institution with no
    # confession configured fails CLOSED to the non-confessional baseline (coursework
    # only, NO canon). When OFF, the legacy fail-OPEN behaviour (all sources) applies.
    # See docs/engineering/confessional_isolation_architecture.md.
    confession_gate_enabled: bool = True

    # Shared secret for service-to-service calls (agents → web). A request may
    # impersonate a student via X-Student-Email ONLY when it also presents this
    # value in X-Internal-Token. Empty (unset) disables the header path
    # entirely — fail-closed.
    internal_api_token: str = ""

    class Config:
        env_file = ".env"


settings = Settings()
