"""Chat endpoint — routes simple queries locally, reasoning to agent service."""

import uuid

import httpx
from fastapi import APIRouter, HTTPException, Request

from app.config import settings
from app.auth_utils import get_session_email
from app.graph.queries import (
    get_graph_stats,
    get_courses,
    get_upcoming_deadlines,
)
from app.api.schemas import ChatRequest, ChatResponse
from app.api.gateway import classify

router = APIRouter()

# Simple action handlers — no LLM, just Neo4j
SIMPLE_HANDLERS = {
    "stats": lambda email: _format_stats(get_graph_stats(email)),
    "courses": lambda email: _format_courses(get_courses(email)),
    "upcoming": lambda email: _format_upcoming(get_upcoming_deadlines(email)),
}


def _format_stats(stats: dict) -> str:
    if not stats:
        return "No data yet. Try syncing your account first."
    return (
        f"Your graph has **{stats.get('emails', 0)} emails**, "
        f"**{stats.get('events', 0)} events**, and "
        f"**{stats.get('contacts', 0)} contacts**."
    )


def _format_courses(courses: list[dict]) -> str:
    if not courses:
        return "No courses detected yet. Sync your email and calendar to discover them."
    lines = []
    for c in courses:
        lines.append(
            f"- **{c.get('code', '?')}** {c.get('name', '')} "
            f"({c.get('assignments', 0)} assignments, {c.get('exams', 0)} exams)"
        )
    return "Your courses:\n" + "\n".join(lines)


def _format_upcoming(events: list[dict]) -> str:
    if not events:
        return "Nothing on your calendar for the next 7 days."
    lines = []
    for e in events:
        title = e.get("title", "Untitled")
        start = e.get("start", "")
        loc = e.get("location", "")
        line = f"- **{title}** — {start}"
        if loc:
            line += f" @ {loc}"
        lines.append(line)
    return "Upcoming:\n" + "\n".join(lines)


@router.post("/chat", response_model=ChatResponse)
async def chat(request: Request, body: ChatRequest):
    """Main chat endpoint. Simple queries handled locally, complex ones go to agents."""
    email = get_session_email(request)
    conversation_id = body.conversation_id or str(uuid.uuid4())

    classification = classify(body.message)

    if classification["type"] == "simple":
        handler = SIMPLE_HANDLERS.get(classification["action"])
        if handler:
            response_text = handler(email)
            return ChatResponse(
                response=response_text,
                agent="gateway",
                conversation_id=conversation_id,
            )

    # Route to agent service
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            payload = {
                "message": body.message,
                "student_email": email,
                "conversation_id": conversation_id,
            }
            if body.agent:
                payload["agent"] = body.agent
            resp = await client.post(
                f"{settings.agent_service_url}/invoke",
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
            return ChatResponse(
                response=data.get("response", "No response from agent."),
                agent=data.get("agent", "unknown"),
                tokens=data.get("tokens"),
                conversation_id=conversation_id,
            )
    except httpx.ConnectError:
        raise HTTPException(
            status_code=503,
            detail="Agent service unavailable. Try a simpler question.",
        )
    except httpx.ReadTimeout:
        raise HTTPException(
            status_code=504,
            detail="Agent took too long to respond. Please try again.",
        )
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=502, detail=f"Agent error: {e.response.text}")


@router.get("/history")
async def chat_history(request: Request, limit: int = 50):
    """Proxy conversation history from agent service."""
    email = get_session_email(request)
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{settings.agent_service_url}/history",
                params={"student_email": email, "limit": str(limit)},
            )
            resp.raise_for_status()
            return resp.json()
    except (httpx.ConnectError, httpx.HTTPStatusError):
        return []
