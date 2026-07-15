"""Pydantic models for the chat / agent API."""

from pydantic import BaseModel


class ChatRequest(BaseModel):
    message: str
    conversation_id: str | None = None
    agent: str | None = None


class ChatResponse(BaseModel):
    response: str
    agent: str
    tokens: int | None = None
    conversation_id: str | None = None
