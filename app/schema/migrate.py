'''Run schema migrations on startup. Idempotent — safe to run repeatedly.'''

import logging
from pathlib import Path

from app.mongo_driver import get_students_collection
from app.neo4j_driver import get_student_graph, initialize_student_graph

logger = logging.getLogger(__name__)
MIGRATIONS_DIR = Path(__file__).parent / "migrations"


async def run_migrations():
    '''Execute all .cypher migration files in order.'''
    # Early return if no students exist
    students = get_students_collection()
    count = await students.count_documents({})
    if count == 0:
        logger.info("No students found, skipping migrations.")
        return

    migration_files = sorted(MIGRATIONS_DIR.glob("*.cypher"))

    async for doc in students.find({}, {"email": 1}):
        email = doc["email"]
        graph = get_student_graph(email)
        initialize_student_graph(email)
        for f in migration_files:
            logger.info(f"Running migration {f.name} for student {email}")
            # Drop comment LINES before splitting on ';' — splitting first glues
            # the leading comment block to the first statement, which then never
            # runs (this silently ate the Student.email index for two days).
            sql = "\n".join(line for line in f.read_text().splitlines()
                            if not line.strip().startswith("//"))
            statements = [s.strip() for s in sql.split(";") if s.strip()]
            for stmt in statements:
                try:
                    graph.query(stmt)
                except Exception as e:
                    logger.warning(f"Migration statement skipped ({f.name}): {e}")
    logger.info(f"Migrations complete: {len(migration_files)} files")
