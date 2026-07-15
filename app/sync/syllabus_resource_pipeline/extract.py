"""LLM-based reference extraction from syllabus text.

Reads the full syllabus body (or as much as fits in the prompt window),
asks Qwen3-30B to surface every "Additional Resources" / "Required
Readings" / etc. entry as structured JSON. Classification (url / book /
video / other) is done by the model in the same pass — keeps the
pipeline single-roundtrip per syllabus.
"""

from __future__ import annotations

import logging

from app.qwen import chat_json, QwenError

from .schemas import ExtractedReference

logger = logging.getLogger(__name__)


SYSTEM = """/no_think
You are extracting references from a course syllabus.

Look for sections labeled like:
- Additional Resources / Additional Reading / Additional Materials
- Required Readings / Required Books / Required Materials / Texts
- Recommended Readings / Recommended Resources
- Course Materials / Bibliography / References / Citations
- Supplementary Materials / Further Reading

For each distinct reference, classify "kind" as exactly one of:
  - "book"  : physical or electronic book (author + title typical)
  - "url"   : link to article, website, course page, public document
  - "video" : YouTube / Vimeo / video link
  - "other" : podcast, software, tool, anything else worth noting

Output ONLY a JSON object with this shape:
{
  "references": [
    {
      "kind": "url" | "book" | "video" | "other",
      "title": "...",
      "url": "https://..." | null,
      "author": "..." | null,
      "section": "Additional Resources" | "Required Readings" | ... ,
      "context": "5-15 words from the syllabus around this reference"
    },
    ...
  ]
}

Rules:
- Capture every reference verbatim. Do not invent or "correct" URLs.
- For URLs, capture the full https:// link as written in the syllabus.
- For books, capture title and author exactly.
- Skip anything that is just course administrivia (Brightspace login,
  classroom location, office hours).
- Return {"references": []} if no resource sections are present.
- No reasoning, no preamble, no code fences. JSON only."""

# Max syllabus chars to send to the LLM. Most syllabi are 8-25 KB of text;
# resource sections typically live in the middle or near the end. We send
# the whole doc up to this cap — Qwen3-30B handles 8k context comfortably,
# so ~16k chars (~4k tokens) stays well under.
_MAX_INPUT_CHARS = 16000


async def extract_references_from_syllabus(text: str) -> list[ExtractedReference]:
    """Returns the list of extracted references for one syllabus.

    On LLM error or parse failure, returns []. Errors are logged so the
    pipeline run summary surfaces them, but they don't block other syllabi.
    """
    if not text or len(text.strip()) < 100:
        return []

    payload = text[:_MAX_INPUT_CHARS]
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": f"Syllabus text:\n---\n{payload}\n---"},
    ]
    try:
        data = await chat_json(messages, max_tokens=2400, temperature=0.1)
    except QwenError as e:
        logger.warning("extract_references qwen error: %s", e)
        return []

    raw_refs = (data or {}).get("references", []) if isinstance(data, dict) else []
    out: list[ExtractedReference] = []
    seen: set[tuple[str, str]] = set()
    for r in raw_refs:
        try:
            ref = ExtractedReference(**r)
        except Exception:
            continue
        # In-syllabus dedup: same (kind, url or title) → skip
        dedup_key = (ref.kind, (ref.url or ref.title or "").strip().lower())
        if not dedup_key[1] or dedup_key in seen:
            continue
        seen.add(dedup_key)
        out.append(ref)
    return out
