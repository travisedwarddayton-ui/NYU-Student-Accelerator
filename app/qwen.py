"""Local Qwen 3.6 27B client.

Talks to the workbench's OpenAI-compatible HTTP server (default:
http://172.17.0.1:8088/v1, where 172.17.0.1 is the Docker host gateway from
inside our container network). Override with QWEN_URL.

Used by the material extractor to generate per-resource summaries, concept
lists, and prerequisite hints — the semantic-understanding layer on top of
the LMS crawl.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

import httpx

logger = logging.getLogger(__name__)

QWEN_URL = os.environ.get("QWEN_URL", "http://172.17.0.1:8088/v1")
QWEN_MODEL = os.environ.get("QWEN_MODEL", "qwen3.6-27b")
QWEN_TIMEOUT = float(os.environ.get("QWEN_TIMEOUT", "240"))


class QwenError(RuntimeError):
    pass


QWEN_RETRIES = int(os.environ.get("QWEN_RETRIES", "3"))
QWEN_RETRY_BACKOFF = float(os.environ.get("QWEN_RETRY_BACKOFF", "2.0"))

# llama-server is single-threaded — queueing more than one inflight call
# at a time turns into a head-of-line block where small prompts wait
# behind a stuck large one.  Cap our concurrency at the client.
import asyncio as _asyncio
_QWEN_INFLIGHT = _asyncio.Semaphore(int(os.environ.get("QWEN_CONCURRENCY", "1")))


async def chat(messages: list[dict[str, str]], *, max_tokens: int = 1024,
               temperature: float = 0.2, json_only: bool = False,
               schema: dict | None = None) -> str:
    """Single chat-completion call with retries.  Returns the assistant string.

    Retries on connection errors / timeouts / 5xx — these tend to be
    transient (llama-server warming a new context, GPU stall, etc).  4xx
    bubbles up immediately because it usually means our payload is malformed.
    """
    payload: dict[str, Any] = {
        "model": QWEN_MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        # Qwen 3.6 is a hybrid reasoning model — by default it emits a
        # multi-page "Thinking Process" preamble before answering, which
        # routinely burns through max_tokens.  `/no_think` in the system
        # prompt is supposed to disable this but doesn't reliably; the
        # llama-server template kwarg is the definitive switch.  We turn
        # thinking OFF for ALL calls — every caller of this client wants
        # an immediate answer, never internal deliberation.
        "chat_template_kwargs": {"enable_thinking": False},
    }
    # Structured output. When a JSON Schema is supplied we use the vLLM/OpenAI
    # `json_schema` response_format, which constrains decoding to the grammar
    # (xgrammar) — the model CANNOT emit prose, code fences, schema echoes, or
    # wrong keys, so the output always parses (the only residual failure is
    # truncation if max_tokens is hit mid-object; keep the budget generous).
    # NOTE verified against the running vLLM 0.21.0: the top-level `guided_json`
    # field is silently ignored by this build; `response_format:json_schema` is
    # the one it honors. Falls back to loose json_object when no schema given.
    if schema is not None:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "out", "schema": schema},
        }
    elif json_only:
        payload["response_format"] = {"type": "json_object"}

    import asyncio
    last_err: Exception | None = None
    for attempt in range(QWEN_RETRIES + 1):
        try:
            # Serialize Qwen calls — single-threaded llama-server can't
            # handle parallel inferences without head-of-line blocking.
            async with _QWEN_INFLIGHT:
                async with httpx.AsyncClient(timeout=QWEN_TIMEOUT) as client:
                    r = await client.post(f"{QWEN_URL}/chat/completions", json=payload)
                    if r.status_code >= 500:
                        raise httpx.HTTPStatusError("server error",
                                                    request=r.request, response=r)
                    r.raise_for_status()
                    data = r.json()
            try:
                return data["choices"][0]["message"]["content"]
            except (KeyError, IndexError) as e:
                raise QwenError(f"Qwen unexpected response shape: {data}") from e
        except (httpx.ConnectError, httpx.ReadTimeout,
                httpx.RemoteProtocolError, httpx.HTTPStatusError) as e:
            last_err = e
            if attempt < QWEN_RETRIES:
                wait = QWEN_RETRY_BACKOFF * (attempt + 1)
                logger.warning("Qwen call failed (%s) — retrying in %.1fs (attempt %d/%d)",
                               type(e).__name__, wait, attempt + 1, QWEN_RETRIES)
                await asyncio.sleep(wait)
                continue
            break
        except json.JSONDecodeError as e:
            raise QwenError(f"Qwen non-JSON response: {e}") from e
    raise QwenError(f"Qwen unreachable after {QWEN_RETRIES} retries: {last_err}")


# Qwen 3.6 is a reasoning model — it often prepends "*Here's a thinking
# process:" or wraps content in <think>...</think> blocks before emitting
# the JSON object.  Strip both, then locate the outermost balanced { ... }.
_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def _all_balanced_json_objects(text: str) -> list[str]:
    """Return every balanced top-level {...} block in `text`, in order.
    Brace-counts and respects strings + escapes.  Used to pick the LAST
    block — Qwen often echoes the schema (template `{}`) before its real
    answer, so the last block is what we want."""
    text = _THINK_BLOCK.sub("", text)
    blocks: list[str] = []
    i = 0
    while i < len(text):
        if text[i] != "{":
            i += 1
            continue
        depth = 0
        in_string = False
        escape = False
        for j in range(i, len(text)):
            ch = text[j]
            if escape:
                escape = False
                continue
            if ch == "\\" and in_string:
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if in_string:
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(text[i:j + 1])
                    i = j + 1
                    break
        else:
            # Unterminated — bail out
            break
    return blocks


async def chat_json(messages: list[dict[str, str]], *,
                    max_tokens: int = 1024, temperature: float = 0.2,
                    schema: dict | None = None) -> dict:
    """Same as chat() but returns parsed JSON.  Tolerates reasoning prefixes
    and schema echoes — picks the LAST parseable balanced object in the
    response, which is the actual answer.  Pass ``schema`` (a JSON Schema) to
    constrain decoding so the output is grammar-guaranteed valid — recommended
    for extraction pipelines where a parse failure drops data."""
    raw = await chat(messages, max_tokens=max_tokens, temperature=temperature,
                     json_only=True, schema=schema)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    blocks = _all_balanced_json_objects(raw)
    # Try blocks from last to first; prefer the largest valid parse.
    for block in reversed(blocks):
        try:
            return json.loads(block)
        except json.JSONDecodeError:
            continue
    raise QwenError(f"Qwen returned no parseable JSON block:\n{raw[:600]}")


# ---------------------------------------------------------------------------
# Material understanding — single Qwen call that returns the full bundle.
# ---------------------------------------------------------------------------

# Qwen 3.6 is a hybrid reasoning model.  Pass `/no_think` to disable the
# reasoning preamble — without this the model burns ~1500 tokens "thinking"
# before emitting its answer, blowing through max_tokens and returning a
# truncated response.  See unsloth/Qwen3.6-27B docs.
UNDERSTAND_SYSTEM = """/no_think
You are a precise academic content analyst.  Read the course material
and output ONLY a valid JSON object with the keys requested.  No
reasoning, no preamble, no code fences — just the JSON object."""


UNDERSTAND_USER_TEMPLATE = """Analyze this course material.  Output a single JSON object with these keys:

- summary: a 3-sentence neutral summary of what this material covers
- concepts: array of up to 10 objects, each with name (short canonical term) and description (one sentence)
- prerequisites: array of up to 5 short terms a student should already know
- learning_objectives: array of up to 5 short bullet objectives
- material_kind: one of lecture, reading, assignment, syllabus, exam, reference, other

Course: {course_title}
Material title: {material_title}

Content:
---
{content}
---

Respond with ONLY the JSON object, nothing else."""


async def understand_material(*, course_title: str, material_title: str,
                              content: str, max_chars: int = 5000) -> dict:
    """Run Qwen on a material's text and return summary/concepts/etc."""
    truncated = content[:max_chars] if len(content) > max_chars else content
    messages = [
        {"role": "system", "content": UNDERSTAND_SYSTEM},
        {
            "role": "user",
            "content": UNDERSTAND_USER_TEMPLATE.format(
                course_title=course_title or "(unknown)",
                material_title=material_title or "(untitled)",
                content=truncated,
            ),
        },
    ]
    return await chat_json(messages, max_tokens=2500, temperature=0.15)


# ---------------------------------------------------------------------------
# Fallback: when the LMS gives us a near-empty description (a quiz/exam
# stub like "See the syllabus"), we synthesize understanding from the
# title + course context + the concepts already extracted from richer
# materials in the same course.  This ensures every assignment is
# RAG-able even when its Canvas body is bare.
# ---------------------------------------------------------------------------

INFER_SYSTEM = """/no_think
You output a JSON object with exactly these keys:
  summary           string  (2 sentences about what this assignment covers)
  concepts          array of objects, each {name: string, description: string}
  prerequisites     array of short strings
  learning_objectives  array of short strings
  material_kind     one of: quiz, exam, assignment, other

Fill the values with content specific to the assignment.  Do not echo
this schema.  Do not include any text outside the JSON.  Do not write
"Thinking Process" or any analysis.  Begin your response immediately
with the opening curly brace."""


INFER_USER_TEMPLATE = """Course: {course_title}
Assignment title: {material_title}
Available concepts in this course: {concept_names}

Pick concepts from the course list that match the title (e.g. "Quiz 6 Ch 10"
covers Chapter 10 topics).  Up to 6 concepts, 3 prerequisites, 3 objectives.

Now output the JSON object with REAL values for this assignment."""


async def infer_assignment_from_context(*, course_title: str, material_title: str,
                                         points: float | None, due: str | None,
                                         course_concepts: list[dict]) -> dict:
    """Synthesize understanding for an assignment whose LMS description is
    too short to extract from directly.  Uses the title + course-level
    concept inventory as the only signal.

    Heavily pruned prompt because Qwen 3.6 ignores `/no_think` for inferential
    tasks and starts a "Thinking Process: 1. Analyze the request..." preamble
    that burns through max_tokens before producing JSON.  The concept names
    are passed as a single comma-joined string (no descriptions) so the model
    has minimal surface to over-analyze.
    """
    # Use just the names — the descriptions encourage step-by-step
    # rumination.  Names alone fit easily and still anchor the output.
    top = course_concepts[:30]
    concept_names = ", ".join(c.get("name", "") for c in top if c.get("name")) or "(none)"
    messages = [
        {"role": "system", "content": INFER_SYSTEM},
        {
            "role": "user",
            "content": INFER_USER_TEMPLATE.format(
                course_title=course_title or "(unknown)",
                material_title=material_title or "(untitled)",
                concept_names=concept_names,
            ),
        },
    ]
    # Bumped max_tokens to 4000 so even when Qwen does leak some reasoning
    # the JSON still fits.  chat_json picks the LAST balanced object so
    # reasoning preamble before the JSON is fine.
    return await chat_json(messages, max_tokens=4000, temperature=0.15)
