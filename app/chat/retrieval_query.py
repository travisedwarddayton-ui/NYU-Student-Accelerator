"""Compose the embedding-retrieval query from the current question +
the trailing turns of conversation history.

Why
───
Every chat endpoint (today / course / concept / syllabus) embeds the
user's bare question to retrieve relevant chunks.  For first-turn
questions this works — the question is the topic.  For follow-ups like
"why", "tell me more", "what about the other one", or "ok continue"
the bare-question vector is *meaningless for retrieval* — it returns
chunks about the abstract word "why", not about whatever the prior
turn established as the topic.

Result: the assistant has the conversation history in its prompt (so
it can speak grammatically) but it has the WRONG retrieved context —
chunks about a different subject — and produces incoherent follow-ups.
The user just hit exactly this: a Wasserman identity-salience answer
followed by a Job Titles workbook answer on "why".

Fix shape
─────────
When there's prior context, concatenate the last user turn + a short
slice of the last assistant answer + the current question, and embed
that.  The retriever sees a vector that lives in the topic
neighbourhood of the conversation, not just the bare follow-up.

This module is the single seam every chat endpoint should call
instead of embedding the question directly.
"""

from __future__ import annotations


def _last_role_turn(history: list[dict] | None, role: str) -> str:
    if not history:
        return ""
    for h in reversed(history):
        if h.get("role") == role and h.get("content"):
            return str(h["content"])
    return ""


def compose_retrieval_query(
    question: str,
    history: list[dict] | None,
    *,
    assistant_chars: int = 600,
    user_chars: int = 240,
) -> str:
    """Build the string we'll embed for semantic chunk retrieval.

    If history is empty, returns the question unchanged (first turn
    behaviour preserved).  Otherwise prepends the trailing user + a
    trimmed assistant turn so the resulting embedding lives in the
    conversation's topic neighbourhood.
    """
    q = (question or "").strip()
    if not history:
        return q
    prior_user = _last_role_turn(history[:-1], "user")[:user_chars]
    prior_assistant = _last_role_turn(history, "assistant")[:assistant_chars]
    parts = [s for s in (prior_user, prior_assistant, q) if s]
    return "\n".join(parts) if parts else q
