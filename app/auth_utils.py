"""Shared authentication helpers.

Works for both portal-based sessions (MongoDB) and OAuth sessions (Neo4j).
"""

import hmac

from fastapi import HTTPException, Request

from app.config import settings
from app.store import get_student_by_email


def _internal_call_ok(request: Request) -> bool:
    """X-Student-Email impersonation is allowed ONLY for service-to-service
    calls proving possession of the shared internal token. No token
    configured → the header path is disabled entirely (fail-closed): a bare
    X-Student-Email from a browser must never select another student's data."""
    expected = settings.internal_api_token
    presented = request.headers.get("X-Internal-Token", "")
    return bool(expected) and hmac.compare_digest(presented, expected)


def get_session_email(request: Request) -> str:
    """Get the student email from the request.

    Checks (in order):
    1. X-Student-Email header — internal service-to-service calls only,
       gated on a matching X-Internal-Token (see _internal_call_ok)
    2. Session cookie (browser requests)
    """
    header = request.headers.get("X-Student-Email")
    if header and _internal_call_ok(request):
        return header
    email = request.session.get("student_email")
    if not email:
        raise HTTPException(status_code=401, detail="Not logged in")
    return email


def get_current_student(request: Request) -> dict:
    """Get the current student as a dict with at minimum {email}.

    Tries Neo4j first (OAuth users), then falls back to a minimal dict
    from the session (portal users). Portal user profiles live in MongoDB
    but we don't do an async lookup here — the email is enough for most
    endpoints. Use get_session_email() when you only need the email.
    """
    email = get_session_email(request)

    # Try Neo4j (OAuth-based login)
    student = get_student_by_email(email)
    if student:
        return student

    # Fall back to session data (portal-based login)
    domain = request.session.get("university_domain", "")
    return {
        "email": email,
        "name": email.split("@")[0],
        "domain": domain,
        "provider": "portal",
        "sync_status": "active",
    }
