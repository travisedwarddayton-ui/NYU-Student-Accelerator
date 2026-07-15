'''MongoDB-backed store for students, universities, and sync state.

Replaces PostgreSQL — MongoDB is the single source of truth for student registry.
'''

from datetime import datetime, timezone

from app.faith_config import faith_profile_for_institution
from app.mongo_driver import get_students_collection
from app.neo4j_driver import get_student_graph, initialize_student_graph


async def upsert_student(
    email: str,
    name: str,
    domain: str,
    provider: str,
    access_token: str,
    refresh_token: str | None,
    token_expires_at: str,
) -> dict:
    """Create or update a student + university in MongoDB. Returns student dict."""
    # Update student in MongoDB
    collection = get_students_collection()
    now = datetime.now(timezone.utc)
    await collection.update_one(
        {'email': email},
        {
            '$set': {
                'email': email,
                'name': name,
                'domain': domain,
                'provider': provider,
                'access_token': access_token,
                'refresh_token': refresh_token,
                'token_expires_at': token_expires_at,
            },
            '$setOnInsert': {'created_at': now}
        },
        upsert=True
    )
    
    # Create/update Student node in FalkorDB graph
    graph = get_student_graph(email)
    # Idempotent per-student graph init (vector indexes).
    initialize_student_graph(email)
    # faith_framing: ON CREATE only — the institutional profile seeds the default,
    # but a student's own setting must never be clobbered on re-login.
    profile = faith_profile_for_institution(domain)
    graph.query(
        'MERGE (s:Student {email: $email}) '
        'ON CREATE SET s.created_at = $now, s.faith_framing = $framing '
        'SET s.name = $name, s.chapel_label = $chapel_label',
        {
            'email': email, 'name': name, 'now': now.isoformat(),
            'framing': profile['default_framing'],
            'chapel_label': profile['chapel_label'],
        }
    )
    
    return {
        'email': email,
        'name': name,
        'id': email,  # Placeholder - will be updated to actual ID if needed
        'domain': domain,
        'provider': provider
    }


async def get_student_by_email(email: str) -> dict | None:
    """Fetch a student by email from MongoDB."""
    doc = await get_students_collection().find_one({'email': email})
    return doc


async def update_sync_status(email: str, status: str):
    """Update sync status on a student document in MongoDB."""
    await get_students_collection().update_one(
        {'email': email},
        {
            '$set': {
                'sync_status': status,
                'last_sync_at': datetime.now(timezone.utc)
            }
        }
    )


async def detect_provider_for_domain(domain: str) -> str | None:
    """Check if we already know a domain's provider from MongoDB."""
    doc = await get_students_collection().find_one({'domain': domain})
    return doc.get('provider') if doc else None

async def store_oauth_tokens(
    email: str,
    provider: str,
    access_token: str,
    refresh_token: str | None,
    expires_at: str,
) -> None:
    """Store tokens nested under oauth_tokens.<provider>. Supports a student
    holding tokens for multiple IdPs simultaneously (e.g. MS Entra for identity
    + Google for Gmail/Calendar on a federated NYU-style account).

    Must be called AFTER upsert_student created the base document.
    """
    collection = get_students_collection()
    now = datetime.now(timezone.utc)
    await collection.update_one(
        {"email": email},
        {"$set": {
            f"oauth_tokens.{provider}.access_token": access_token,
            f"oauth_tokens.{provider}.refresh_token": refresh_token,
            f"oauth_tokens.{provider}.expires_at": expires_at,
            f"oauth_tokens.{provider}.updated_at": now,
        }},
        upsert=False,
    )


async def get_oauth_tokens(email: str, provider: str) -> dict | None:
    """Read the OAuth-token bag for one provider. Returns None if absent."""
    doc = await get_students_collection().find_one(
        {"email": email}, {"oauth_tokens": 1}
    )
    if not doc:
        return None
    return (doc.get("oauth_tokens") or {}).get(provider)
