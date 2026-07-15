"""Anthropic→OpenAI shim.

Drop-in replacement for `https://api.anthropic.com` that the agents
service hits when `ANTHROPIC_BASE_URL` points here.  Translates the
Anthropic `/v1/messages` request shape to the OpenAI-compatible
`/v1/chat/completions` request the local Qwen server expects, then
translates the response back.

Why this exists: the agents service is a TypeScript app using the
official `@anthropic-ai/sdk`.  Replacing the SDK with a Qwen client
across 8 agent files would be a multi-hour change.  Setting
`ANTHROPIC_BASE_URL` on the agents container points the SDK at this
shim, and zero agent code has to change.

Streaming (`stream: true`) is NOT handled yet — return 400.  The
existing agents don't appear to stream; if that changes, add SSE
translation here.
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request

router = APIRouter()

QWEN_URL = os.environ.get("QWEN_URL", "http://172.17.0.1:8088/v1")
QWEN_MODEL = os.environ.get("QWEN_MODEL", "qwen3.6-27b")


def _flatten_content(content: Any) -> str:
    """Anthropic content can be a string or a list of content blocks
    (`{"type": "text", "text": "..."}` etc.).  Flatten to plain text
    for OpenAI's chat-completions API."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    # Best-effort: encode tool_use as readable JSON so the
                    # local model at least sees what was called.  Real tool
                    # calling isn't supported by this shim.
                    parts.append(f"[tool_use {block.get('name', '')}]")
                elif block.get("type") == "tool_result":
                    inner = block.get("content")
                    parts.append(_flatten_content(inner) if inner else "")
        return "\n".join(p for p in parts if p)
    return ""


def _to_openai_messages(system: str | None, messages: list[dict]) -> list[dict]:
    out: list[dict] = []
    if system:
        out.append({"role": "system", "content": system})
    for m in messages:
        role = m.get("role", "user")
        # Anthropic doesn't have a 'system' role inside messages.  Map any
        # exotic role to user just to be safe.
        if role not in ("user", "assistant"):
            role = "user"
        out.append({"role": role, "content": _flatten_content(m.get("content", ""))})
    return out


def _stop_reason(finish_reason: str | None) -> str:
    return {
        "stop": "end_turn",
        "length": "max_tokens",
        "tool_calls": "tool_use",
        "content_filter": "stop_sequence",
    }.get(finish_reason or "stop", "end_turn")


@router.post("/v1/messages")
async def messages(request: Request):
    """Anthropic-format messages endpoint backed by local Qwen."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON body")

    if body.get("stream"):
        # No SSE translation yet — fall back to non-streaming and let the
        # SDK collect the whole response at once.
        raise HTTPException(400, "stream=true is not yet supported by this shim")

    messages_in = body.get("messages") or []
    system = body.get("system")
    if isinstance(system, list):
        # Anthropic also allows system as a list of content blocks.
        system = _flatten_content(system)

    openai_payload = {
        "model": QWEN_MODEL,
        "messages": _to_openai_messages(system, messages_in),
        "max_tokens": int(body.get("max_tokens") or 1024),
        # Qwen 3.x ships with "thinking" enabled by default which leaks
        # internal reasoning into the response.  Disable it so the agent
        # gets a clean answer like Claude would have produced.
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if "temperature" in body:
        openai_payload["temperature"] = float(body["temperature"])
    if "top_p" in body:
        openai_payload["top_p"] = float(body["top_p"])
    if "stop_sequences" in body and body["stop_sequences"]:
        openai_payload["stop"] = body["stop_sequences"]

    async with httpx.AsyncClient(timeout=120.0) as client:
        try:
            resp = await client.post(
                f"{QWEN_URL.rstrip('/')}/chat/completions",
                json=openai_payload,
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise HTTPException(
                e.response.status_code,
                f"Local LLM error: {e.response.text[:300]}",
            )
        except httpx.RequestError as e:
            raise HTTPException(503, f"Local LLM unreachable: {e}")

    data = resp.json()
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    text = message.get("content") or ""
    usage = data.get("usage") or {}

    # Translate to Anthropic Messages response shape.
    return {
        "id": f"msg_{uuid.uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "model": body.get("model") or QWEN_MODEL,
        "stop_reason": _stop_reason(choice.get("finish_reason")),
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }
