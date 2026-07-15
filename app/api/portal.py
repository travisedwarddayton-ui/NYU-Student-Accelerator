'''Portal login — coordinates headless browser login + session capture.'''

import logging
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel

from app.config import settings
from app.neo4j_driver import get_student_graph
from app.auth.detect import detect_provider
from app.store import detect_provider_for_domain
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)
router = APIRouter()


class PortalLoginRequest(BaseModel):
    university_domain: str
    portal_url: str
    username: str
    password: str

class PortalConfirmRequest(BaseModel):
    university_domain: str
    student_email: str

class PortalSmsCodeRequest(BaseModel):
    student_email: str
    university_domain: str
    code: str

@router.post("/portal/login")
async def portal_login(request: Request, body: PortalLoginRequest, background_tasks: BackgroundTasks):
    """Log into a university portal via headless browser, capture cookies."""
    # If the domain uses Google or Microsoft OAuth, redirect instead.
    # Save the portal credentials in the session so _post_login can use them
    # after OAuth to automatically authenticate the headless browser to Brightspace.
    # Agentic-not-API. Every domain goes through the agents service /session/login,
    # which drives OpenClaw (the same browser the post-login agents will use) to
    # perform the real portal login with the student's NetID + password. OpenClaw
    # retains the resulting cookies; agents share that session for all subsequent
    # scraping (email, calendar, courses). No OAuth, no admin consent, no second
    # Duo prompt. See agents/src/login-graph/ + agents/src/server.ts.
    #
    # Timeout must exceed the agents-side LoginGraph push_wait budget (90s) plus
    # navigation + classify overhead — otherwise FastAPI 504s before the graph
    # returns mfa_pending. See agents/src/login-graph/state.ts BUDGETS.MFA_PUSH_WAIT_MS.
    try:
        async with httpx.AsyncClient(timeout=150.0) as client:
            resp = await client.post(
                f"{settings.agent_service_url}/session/login",
                json={
                    "university_domain": body.university_domain,
                    "portal_url": body.portal_url,
                    "username": body.username,
                    "password": body.password,
                },
            )
    except httpx.ConnectError:
        raise HTTPException(503, "Agent service unavailable. Please try again.")
    except httpx.ReadTimeout:
        raise HTTPException(504, "Portal login timed out. The portal may be slow.")

    if resp.status_code != 200:
        detail = "Login failed."
        try:
            data = resp.json()
            detail = data.get("error", detail)
        except Exception:
            pass
        raise HTTPException(resp.status_code, detail)

    login_result = resp.json()

    # MFA required — pass the pending state through to the frontend
    if login_result.get("mfa_pending"):
        return {
            "success": False,
            "mfa_pending": True,
            "status": "mfa_pending",
            "university_domain": body.university_domain,
            "student_email": login_result.get("student_email", f"{body.username}@{body.university_domain}"),
            "message": login_result.get("message", "MFA verification required. Complete the prompt in your browser."),
        }

    if not login_result.get("success"):
        raise HTTPException(
            401,
            login_result.get("error", "Could not log into the portal. Check your credentials."),
        )

    # Upsert student profile in Neo4j
    student_email = login_result.get("student_email", f"{body.username}@{body.university_domain}")
    now = datetime.now(timezone.utc).isoformat()
    graph = get_student_graph(student_email)
    result = graph.query(
        """
        MERGE (st:Student {email: $email})
        SET st.university_domain = $domain,
                st.portal_url = $portal_url,
                st.name = COALESCE(st.name, $username),
                st.last_login = $now,
                st.updated_at = $now,
                st.onboarding_complete = COALESCE(st.onboarding_complete, false)
        """,
        {
            "email": student_email,
            "domain": body.university_domain,
            "portal_url": body.portal_url,
            "username": body.username,
            "now": now,
        }
    )

    request.session["student_email"] = student_email
    request.session["university_domain"] = body.university_domain

    # Tenancy is decided by WHERE they logged in, never by parsing the
    # (often synthesized) student identifier. Mandatory composite key.
    try:
        from app.schema.tenant_keys import stamp_student_tenant
        await stamp_student_tenant(student_email, body.university_domain)
    except Exception as e:
        logger.warning(f"[portal_login] tenant stamp failed: {e}")

    # Spawn the agentic data-fetch graph in the background.
    # Each leaf invokes an agent (email/calendar/brightspace) which uses
    # session_load + browser_set_cookies + OpenClaw to scrape the portal.
    try:
        from app.sync.post_auth_graph import enqueue_post_auth_sync
        background_tasks.add_task(enqueue_post_auth_sync, student_email)
    except Exception as e:
        logger.warning(f"[portal_login] could not enqueue PostAuthSync for {student_email}: {e}")

    # first login from an unknown campus: harvest its logo/name from the
    # public portal page so the nav wears the school's own mark (fail-soft)
    try:
        from app.branding_config import harvest_institution_branding
        background_tasks.add_task(harvest_institution_branding, body.university_domain)
    except Exception:
        pass

    # tell the operator (fail-soft, never blocks the student)
    try:
        from app.notify import notify_login
        background_tasks.add_task(notify_login, student_email, body.university_domain)
    except Exception:
        pass

    return {
        "success": True,
        "student_email": student_email,
        "student_name": body.username,
        "university_domain": body.university_domain,
        "portals_captured": login_result.get("portals_captured", 0),
        "session_ttl_minutes": login_result.get("ttl_minutes", 480),
    }


@router.post("/portal/confirm")
async def portal_confirm(request: Request, body: PortalConfirmRequest, background_tasks: BackgroundTasks):
    """Complete portal login after the student finishes MFA in the browser."""
    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            resp = await client.post(
                f"{settings.agent_service_url}/session/confirm",
                json={
                    "university_domain": body.university_domain,
                    "student_email": body.student_email,
                },
            )
    except httpx.ConnectError:
        raise HTTPException(503, "Agent service unavailable.")
    except httpx.ReadTimeout:
        raise HTTPException(504, "Confirmation timed out.")

    if resp.status_code != 200:
        detail = "Confirmation failed."
        try:
            data = resp.json()
            detail = data.get("error", detail)
        except Exception:
            pass
        raise HTTPException(resp.status_code, detail)

    confirm_result = resp.json()

    # MFA still not done — pass back to frontend to keep waiting
    if confirm_result.get("mfa_still_pending"):
        return {
            "success": False,
            "mfa_still_pending": True,
            "message": confirm_result.get("message", "MFA not yet completed. Please approve the request in your browser."),
        }

    if not confirm_result.get("success"):
        raise HTTPException(
            401,
            confirm_result.get("error", "Could not complete portal login."),
        )

    # Set session
    request.session["student_email"] = body.student_email
    request.session["university_domain"] = body.university_domain

    try:
        from app.schema.tenant_keys import stamp_student_tenant
        await stamp_student_tenant(body.student_email, body.university_domain)
    except Exception as e:
        logger.warning(f"[portal_login/mfa] tenant stamp failed: {e}")

    # Upsert student
    now = datetime.now(timezone.utc).isoformat()
    graph = get_student_graph(body.student_email)
    result = graph.query(
        """
        MERGE (st:Student {email: $email})
        SET st.university_domain = $domain,
                st.last_login = $now,
                st.updated_at = $now,
                st.onboarding_complete = COALESCE(st.onboarding_complete, false)
        """,
        {
            "email": body.student_email,
            "domain": body.university_domain,
            "now": now,
        }
    )

    # MFA-mediated success path: kick off PostAuthSync for this student now
    # that the captured cookies are in :PortalSession.
    try:
        from app.notify import notify_login
        background_tasks.add_task(notify_login, body.student_email,
                                  body.university_domain, via="portal+mfa")
    except Exception:
        pass
    try:
        from app.sync.post_auth_graph import enqueue_post_auth_sync
        background_tasks.add_task(enqueue_post_auth_sync, body.student_email)
    except Exception as e:
        logger.warning(f"[portal_confirm] could not enqueue PostAuthSync for {body.student_email}: {e}")

    return {
        "success": True,
        "student_email": body.student_email,
        "university_domain": body.university_domain,
        "portals_captured": confirm_result.get("portals_captured", 0),
    }


@router.post("/portal/sms-code")
async def portal_sms_code(request: Request, body: PortalSmsCodeRequest, background_tasks: BackgroundTasks):
    """Forward an SMS MFA code from the dashboard to the agent service so it
    can fill the code into the live OpenClaw page and complete portal capture.

    NYU's "Duo" MFA is actually SMS-OTP: after the agent clicks the Duo
    factor tile, NYU sends a 7-digit code to the student's phone. The
    student types it here; the agent types it into the form and
    captureAndPersistPortals snapshots the resulting cookies into
    :PortalSession in Falkor.
    """
    try:
        # 200s — submitOktaSmsCode + captureAndPersistPortals across portals
        # can legitimately take 60-90s end-to-end.
        async with httpx.AsyncClient(timeout=200.0) as client:
            resp = await client.post(
                f"{settings.agent_service_url}/session/sms-code",
                json={
                    "student_email": body.student_email,
                    "university_domain": body.university_domain,
                    "code": body.code,
                },
            )
    except httpx.ConnectError:
        raise HTTPException(503, "Agent service unavailable.")
    except httpx.ReadTimeout:
        raise HTTPException(504, "MFA submission timed out.")

    if resp.status_code >= 500:
        raise HTTPException(resp.status_code, "Agent service error completing MFA.")

    result = resp.json()

    if result.get("mfa_still_pending"):
        return {
            "success": False,
            "mfa_still_pending": True,
            "message": result.get("message", "Code was not accepted. Please try again."),
        }

    if not result.get("success"):
        raise HTTPException(
            resp.status_code if resp.status_code != 200 else 400,
            result.get("error", "Could not complete SMS MFA."),
        )

    # Upsert (:Student) in this student's FalkorDB graph + set the FastAPI
    # session so /dashboard recognises them on the next request. Both are
    # critical — without the session, /dashboard 302s back to / and the
    # student sees the login wizard a second time ("the flow repeats").
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    try:
        graph = get_student_graph(body.student_email)
        graph.query(
            """
            MERGE (st:Student {email: $email})
            SET st.university_domain = $domain,
                st.last_login = $now,
                st.updated_at = $now,
                st.onboarding_complete = COALESCE(st.onboarding_complete, false)
            """,
            {"email": body.student_email, "domain": body.university_domain, "now": now},
        )
    except Exception as e:
        logger.warning(f"[portal_sms_code] Student upsert failed for {body.student_email}: {e}")

    request.session["student_email"] = body.student_email
    request.session["university_domain"] = body.university_domain

    # Spawn PostAuthSync now that the portal session is captured.
    try:
        from app.sync.post_auth_graph import enqueue_post_auth_sync
        background_tasks.add_task(enqueue_post_auth_sync, body.student_email)
    except Exception as e:
        logger.warning(f"[portal_sms_code] could not enqueue PostAuthSync for {body.student_email}: {e}")

    return {
        "success": True,
        "student_email": body.student_email,
        "university_domain": body.university_domain,
        "portals_captured": result.get("portals_captured", 0),
        "ttl_minutes": result.get("ttl_minutes", 480),
    }
