from falkordb import FalkorDB

from app.config import settings

falkor_client = FalkorDB(host=settings.falkor_host, port=settings.falkor_port, password=(settings.falkor_password or None))


def _sanitise_id(student_id: str) -> str:
    # Replace invalid chars with _ — matches TS sanitiseStudentId in
    # agents/src/tools/neo4j.ts so Python and TS land on the same graph name.
    import re
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", student_id)
    if not cleaned:
        raise ValueError("Student ID must contain at least one alphanumeric character after sanitization")
    return cleaned


def get_student_graph(student_id: str):
    return falkor_client.select_graph(settings.falkor_db_prefix + _sanitise_id(student_id))


def get_corpus_graph(institution_id: str):
    """The shared, deduplicated reading-material corpus for an institution
    (corpus_<institution_id>). Read-mostly; ingestion writes here ONCE per
    (institution, content_hash). Students never query it directly — only through
    the gated retrieve_for_student choke-point (entitlement allow-list).

    Mirror any change to the graph-name shape in agents/src/tools/neo4j.ts.
    See docs/engineering/institution_level_data_model.md."""
    return falkor_client.select_graph(settings.falkor_corpus_prefix + _sanitise_id(institution_id))


# Vector dimension matches the local sentence-transformers model (all-MiniLM-L6-v2)
# kept in sync with app/graph/embedder.py::VECTOR_DIMENSIONS.
_VECTOR_DIM = 384


def initialize_student_graph(student_email: str) -> None:
    """Create vector indexes inside this student's FalkorDB graph (idempotent).

    Called at student creation (`upsert_student`) and during run_migrations
    for every existing student. FalkorDB raises on duplicate index creation,
    so we swallow that specific error.
    """
    graph = get_student_graph(student_email)
    # Extend with every text-bearing LMS node so semantic search across
    # coursework works alongside email/calendar. All share the same _VECTOR_DIM.
    for label in ('EmailThread', 'CalendarEvent',
                  'LMSAnnouncement', 'LMSDiscussion',
                  'LMSAssignment', 'LMSResource',
                  'LMSCourse'):
        try:
            graph.query(
                f"CREATE VECTOR INDEX FOR (n:{label}) ON (n.embedding) "
                f"OPTIONS {{dimension: {_VECTOR_DIM}, similarityFunction: 'cosine'}}"
            )
        except Exception as e:
            # Already-exists is the common case; log everything else for visibility.
            msg = str(e).lower()
            if 'already' not in msg and 'exists' not in msg:
                import logging
                logging.getLogger(__name__).warning(
                    f"vector index create on {label} for {student_email}: {e}"
                )
