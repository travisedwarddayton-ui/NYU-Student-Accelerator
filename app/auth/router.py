"""Auth routes: login, OAuth callbacks, logout."""

import asyncio
import logging
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import RedirectResponse

from app.auth import microsoft, google
from app.auth.detect import detect_provider
from app.config import settings
from app.neo4j_driver import get_student_graph
from app.store import upsert_student, detect_provider_for_domain, store_oauth_tokens
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)



router = APIRouter()


@router.get("/login/{domain}")
async def login(domain: str, request: Request):
    """Initiate OAuth flow for a domain."""
    domain = domain.lower().strip()

    provider = await detect_provider_for_domain(domain) or detect_provider(domain)
    if not provider:
        raise HTTPException(
            status_code=400,
            detail=f"Could not detect email provider for {domain}.",
        )

    import uuid
    state = f"{domain}:{provider}:{uuid.uuid4().hex}"
    request.session["oauth_state"] = state

    if provider == "microsoft":
        return RedirectResponse(microsoft.get_auth_url(state))
    else:
        return RedirectResponse(google.get_auth_url(state))


@router.get("/callback/microsoft")
async def callback_microsoft(code: str, state: str, request: Request, background_tasks: BackgroundTasks):
    """Handle Microsoft OAuth callback."""
    stored_state = request.session.get("oauth_state")
    if not stored_state or stored_state != state:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")

    parts = state.split(":")
    domain = parts[0]

    tokens = await microsoft.exchange_code(code)
    profile = await microsoft.get_user_profile(tokens["access_token"])

    email = profile.get("mail") or profile.get("userPrincipalName")
    name = profile.get("displayName", email.split("@")[0])
    expires_in = tokens.get("expires_in", 3600)
    expires_at = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() + expires_in, tz=timezone.utc
    ).isoformat()

    await upsert_student(
        email=email,
        name=name,
        domain=domain,
        provider="microsoft",
        access_token=tokens["access_token"],
        refresh_token=tokens.get("refresh_token"),
        token_expires_at=expires_at,
    )
    await store_oauth_tokens(
        email=email,
        provider="microsoft",
        access_token=tokens["access_token"],
        refresh_token=tokens.get("refresh_token"),
        expires_at=expires_at,
    )

    request.session["student_email"] = email
    request.session.pop("oauth_state", None)

    # Chain to Google OAuth so we can read the student's Gmail + Calendar
    # (NYU email lives on Google Workspace even though SSO is Microsoft).
    # NYU Google Workspace is SAML-federated to NYU's MS Entra IdP, so this
    # second leg completes silently — the student approves Google scopes
    # but does not see another Duo prompt.
    import uuid
    g_state = f"{domain}:secondary:{uuid.uuid4().hex}"
    request.session["oauth_state"] = g_state
    return RedirectResponse(google.get_auth_url(g_state))


@router.get("/callback/google")
async def callback_google(code: str, state: str, request: Request, background_tasks: BackgroundTasks):
    """Handle Google OAuth callback."""
    stored_state = request.session.get("oauth_state")
    if not stored_state or stored_state != state:
        raise HTTPException(status_code=400, detail="Invalid OAuth state")

    parts = state.split(":")
    domain = parts[0]

    tokens = await google.exchange_code(code)
    profile = await google.get_user_profile(tokens["access_token"])

    email = profile["email"]
    name = profile.get("name", email.split("@")[0])
    expires_in = tokens.get("expires_in", 3600)
    expires_at = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() + expires_in, tz=timezone.utc
    ).isoformat()

    # Two callers can reach here:
    #  (a) Primary Google login (provider=google domain like wgu.edu) — no
    #      student row yet; we create it with provider=google.
    #  (b) Secondary leg after MS OAuth (chained from /callback/microsoft) —
    #      session already has student_email from the MS leg; we only
    #      attach Google tokens without changing the primary provider.
    chained_email = request.session.get("student_email")
    is_secondary = bool(chained_email) and chained_email != email

    if is_secondary:
        # MS leg created the student; just add Google tokens to it.
        target_email = chained_email
    else:
        target_email = email
        await upsert_student(
            email=email,
            name=name,
            domain=domain,
            provider="google",
            access_token=tokens["access_token"],
            refresh_token=tokens.get("refresh_token"),
            token_expires_at=expires_at,
        )

    await store_oauth_tokens(
        email=target_email,
        provider="google",
        access_token=tokens["access_token"],
        refresh_token=tokens.get("refresh_token"),
        expires_at=expires_at,
    )

    request.session["student_email"] = target_email
    request.session.pop("oauth_state", None)

    # Kick off the PostAuthSync LangGraph. Runs in the background — student
    # lands on /dashboard immediately, SSE delivers progress.
    from app.sync.post_auth_graph import enqueue_post_auth_sync
    background_tasks.add_task(enqueue_post_auth_sync, target_email)

    return RedirectResponse("/dashboard")



async def finalizing(request: Request):
    """
    Intermediate page shown after Microsoft/Google OAuth callback while the
    headless OpenClaw capture runs.  Polls /api/portal/finalize-status, surfaces
    the SMS MFA prompt inline, and redirects to /dashboard once cookies are
    captured.
    """
    email = request.session.get("student_email")
    if not email:
        return RedirectResponse("/")

    # Lazy imports — avoid hard dependency on starlette templates from elsewhere
    from fastapi.templating import Jinja2Templates
    templates = Jinja2Templates(directory="app/templates")
    return templates.TemplateResponse(
        "finalizing.html",
        {"request": request, "student_email": email},
    )


@router.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/")
