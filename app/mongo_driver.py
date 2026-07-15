"""MongoDB client for the student registry.

The registry holds identity, OAuth tokens, sync state — small structured records.
Per-student knowledge graphs (emails, deadlines, etc.) live in FalkorDB; see
`app/neo4j_driver.py::get_student_graph`.

Indexes to create (see sub-plan E):
  - students: { email: 1 }   unique
  - students: { domain: 1 }
"""

import logging

from motor.motor_asyncio import AsyncIOMotorClient

from app.config import settings

logger = logging.getLogger(__name__)

_client: AsyncIOMotorClient | None = None


def get_mongo_client() -> AsyncIOMotorClient:
    global _client
    if _client is None:
        _client = AsyncIOMotorClient(settings.mongo_uri)
        logger.info(f"Mongo client connected to {settings.mongo_uri}")
    return _client


def get_db():
    return get_mongo_client()[settings.mongo_db]


def get_students_collection():
    return get_db()[settings.mongo_students_collection]


async def ensure_mongo_indexes() -> None:
    """Create the registry's MongoDB indexes (idempotent). Call once at startup."""
    students = get_students_collection()
    await students.create_index('email', unique=True)
    await students.create_index('domain')
    logger.info('mongo students collection: email (unique) + domain indexes ensured')
