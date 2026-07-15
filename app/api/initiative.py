"""/api/initiative — Dio's opening move for a surface.

The frontend calls this the moment a chat surface opens (and there's no
prior conversation) so Dio leads instead of waiting for the student.
"""

import logging

from fastapi import APIRouter, HTTPException, Request

from app.auth_utils import get_session_email
from app.initiative.initiative_graph import run_initiative

logger = logging.getLogger(__name__)
router = APIRouter()


def _student_email(request: Request) -> str:
    email = get_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


@router.get("/initiative")
async def initiative(request: Request, surface: str,
                     id: str = "", title: str = ""):
    """Opening move for a surface. surface ∈ {course, concept, today};
    `id` is the course lms_id / concept key (omit for today)."""
    email = _student_email(request)
    try:
        return await run_initiative(email=email, surface=surface,
                                    scope_id=id, scope_title=title)
    except Exception as e:
        logger.exception("initiative failed")
        # Never block the surface from loading — just no opener.
        return {"message": "", "quick_replies": [], "move": "error",
                "error": str(e)[:200]}
