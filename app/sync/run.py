"""Core sync: fetch email + calendar, build semantic knowledge graph."""

import logging

from app.store import get_student_by_email, update_sync_status, upsert_student
from app.sync.email_sync import fetch_microsoft_emails, fetch_google_emails
from app.sync.calendar_sync import fetch_microsoft_calendar, fetch_google_calendar
from app.graph.builder import build_graph_from_sync

logger = logging.getLogger(__name__)


async def _ensure_fresh_token(student: dict) -> str:
    """Refresh the access token if we have a refresh token. Returns valid access token."""
    provider = student["provider"]
    refresh_token = student.get("refresh_token")
    if not refresh_token:
        return student["access_token"]

    from datetime import datetime, timezone
    expires_at = student.get("token_expires_at")
    if expires_at:
        try:
            exp = datetime.fromisoformat(expires_at)
            if exp > datetime.now(timezone.utc):
                return student["access_token"]  # still valid
        except (ValueError, TypeError):
            pass

    # Token expired or unknown — refresh it
    logger.info(f"Refreshing token for {student['email']}")
    if provider == "google":
        from app.auth.google import refresh_access_token
        tokens = await refresh_access_token(refresh_token)
    else:
        from app.auth.microsoft import refresh_access_token
        tokens = await refresh_access_token(refresh_token)

    new_token = tokens["access_token"]
    expires_in = tokens.get("expires_in", 3600)
    from datetime import timedelta
    new_expires = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).isoformat()

    upsert_student(
        email=student["email"],
        name=student.get("name", student["email"].split("@")[0]),
        domain=student["domain"],
        provider=provider,
        access_token=new_token,
        refresh_token=tokens.get("refresh_token", refresh_token),
        token_expires_at=new_expires,
    )
    return new_token


async def run_sync_for_student(email: str):
    """Fetch email + calendar and build semantic graph."""
    student = get_student_by_email(email)
    if not student or not student.get("access_token"):
        logger.error(f"No student or token for {email}")
        return

    provider = student["provider"]
    token = await _ensure_fresh_token(student)

    update_sync_status(email, "syncing")

    try:
        # Fetch calendar
        if provider == "microsoft":
            cal_result = await fetch_microsoft_calendar(token)
            email_result = await fetch_microsoft_emails(token)
        else:
            cal_result = await fetch_google_calendar(token)
            email_result = await fetch_google_emails(token)

        logger.info(
            f"Fetched {len(email_result['messages'])} emails, "
            f"{len(cal_result['events'])} calendar events for {email}"
        )

        # Build semantic knowledge graph
        build_graph_from_sync(
            student_email=email,
            university_domain=student["domain"],
            emails=email_result["messages"],
            calendar_events=cal_result["events"],
        )

        update_sync_status(email, "complete")

        # Run mining pipeline on new emails
        try:
            from app.mining.email_miner import run_mining_for_student
            mining_result = await run_mining_for_student(email)
            logger.info(f"Mining complete: {mining_result}")
        except Exception as me:
            logger.warning(f"Mining failed (non-fatal): {me}")

    except Exception as e:
        logger.exception(f"Sync failed for {email}: {e}")
        update_sync_status(email, f"error: {str(e)[:200]}")
        raise
