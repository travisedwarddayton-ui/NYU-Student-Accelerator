"""Graph routes: semantic search, DAG, stats."""

from fastapi import APIRouter, Request

from app.auth_utils import get_session_email
from app.graph import queries

router = APIRouter()


@router.get("/search")
async def search(request: Request, q: str, limit: int = 10):
    """Semantic search across emails by meaning."""
    email = get_session_email(request)
    return queries.semantic_search(email, q, limit)


@router.get("/similar")
async def similar(request: Request, subject: str, limit: int = 5):
    """Find emails semantically similar to a given one."""
    email = get_session_email(request)
    return queries.find_similar_emails(email, subject, limit)


@router.get("/dag")
async def student_dag(request: Request):
    email = get_session_email(request)
    return queries.get_student_dag(email)


@router.get("/stats")
async def graph_stats(request: Request):
    email = get_session_email(request)
    return queries.get_graph_stats(email)


@router.get("/contacts")
async def top_contacts(request: Request):
    email = get_session_email(request)
    return queries.get_top_contacts(email)


@router.get("/courses")
async def courses(request: Request):
    email = get_session_email(request)
    return queries.get_courses(email)


@router.get("/upcoming")
async def upcoming(request: Request, days: int = 7):
    email = get_session_email(request)
    return queries.get_upcoming_deadlines(email, days)
