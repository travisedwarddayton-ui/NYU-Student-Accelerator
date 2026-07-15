"""Nudge routes."""

from fastapi import APIRouter, Request

from app.auth_utils import get_session_email
from app.nudges.engine import generate_nudges

router = APIRouter()


@router.get("/current")
async def current_nudges(request: Request):
    email = get_session_email(request)
    return generate_nudges(email)
