"""LLM enrichment — send email batches to Claude, get structured entities back."""

import json
import logging
import os

import httpx

from app.schema.models import (
    EmailEnrichmentResult, Deadline, ScheduleChange, FinancialEvent,
    GradeUpdate, ActionItem, DeadlineType, ScheduleChangeType,
    FinancialEventType, ActionItemType, Priority,
)

logger = logging.getLogger(__name__)

# Local-only LLM. The vllm-coder service serves qwen3-coder-30b on the host
# at :8000; docker-compose puts that into QWEN_URL for the web/worker containers.
LOCAL_LLM_URL = os.environ.get("QWEN_URL", "http://172.17.0.1:8000/v1")
LOCAL_LLM_MODEL = os.environ.get("QWEN_MODEL", "qwen3-coder-30b")

EXTRACTION_PROMPT = """You are an email intelligence extractor for a university student. Your PRIMARY job is to find EVERY date-bearing item so the student's calendar stays populated.

For EACH email, identify:
1. **Deadlines** — ANY date or timeframe mentioned: due dates, expiration dates, effective dates, start dates, end dates, event dates, registration windows, term dates. Be AGGRESSIVE about extracting dates — if an email mentions "by March 15" or "starting next Monday" or "deadline is end of month", that's a deadline.
2. **Schedule changes** — class time/location changes, cancellations, new sessions, office hours changes
3. **Financial events** — tuition, refunds, scholarships, fees, payment confirmations. ALWAYS extract due_date if mentioned.
4. **Grade updates** — assessment results, course completion, scores
5. **Action items** — things the student needs to DO. ALWAYS try to extract a due_date — even approximate ones like "this week" → convert to the Friday of the current week, "end of month" → last day of the month mentioned.

CRITICAL RULES:
- DATES ARE THE MOST IMPORTANT THING TO EXTRACT. The student's calendar depends on this. If you see any date in any email, create an entity for it.
- Convert relative dates to absolute ISO dates (YYYY-MM-DD) using the email's date as reference.
- "Next Monday" → calculate from the email date. "End of term" → use the term end date if known.
- Include the email index (0-based) in source_indices so we know which email each entity came from.
- Skip marketing/newsletter content — only extract actionable information.
- Confidence >= 0.5 (lower threshold — we'd rather have a low-confidence date than miss it).

Also classify EVERY email into one category based on its full meaning — not keywords:
- "academic" — coursework, assignments, exams, grades, professors, registration, academic advising
- "finance" — tuition, fees, payments, scholarships, financial aid, refunds, billing
- "career" — jobs, internships, interviews, recruiting, career services
- "social" — clubs, events, parties, student organizations (no academic consequence)
- "marketing" — store promotions, product sales, newsletters, unsubscribe-style bulk mail
- "transactional" — receipts, order confirmations, shipping, password resets, security alerts
- "general" — anything that doesn't clearly fit above

Return ONLY valid JSON matching this schema:
{
  "deadlines": [{"title": "...", "due_date": "YYYY-MM-DD or null", "course_code": "C950 or null", "type": "assessment|enrollment|payment|registration|form|other", "confidence": 0.0-1.0}],
  "schedule_changes": [{"description": "...", "change_type": "time|location|cancellation|addition|instructor", "old_value": "or null", "new_value": "or null", "effective_date": "or null", "course_code": "or null", "confidence": 0.0-1.0}],
  "financial_events": [{"title": "...", "type": "tuition|scholarship|refund|fee|financial_aid|payment_confirmation", "amount": 0.0, "currency": "USD", "due_date": "or null", "action_required": true/false, "confidence": 0.0-1.0}],
  "grade_updates": [{"course_code": "or null", "assessment": "OA|PA|Final|etc or null", "result": "Passed|Not Passed|etc", "score": null, "date": "or null", "confidence": 0.0-1.0}],
  "action_items": [{"description": "...", "type": "form|survey|document_upload|reply_needed|appointment|registration|other", "priority": "critical|high|normal|low", "due_date": "or null", "confidence": 0.0-1.0}],
  "source_indices": {"deadlines": [0, 2], "schedule_changes": [], "financial_events": [1], "grade_updates": [], "action_items": [0, 1]},
  "categories": {"0": "academic", "1": "marketing", "2": "finance"}
}

If no entities are found, return empty arrays. categories must have an entry for EVERY email index. Never return non-JSON text."""


async def enrich_email_batch(emails: list[dict]) -> EmailEnrichmentResult:
    """Send a batch of emails to Claude for entity extraction.

    Each email dict has: subject, from_addr, snippet, date, category
    Returns validated EmailEnrichmentResult.
    """
    # Format emails for the prompt
    email_block = ""
    for i, e in enumerate(emails):
        email_block += f"\n--- Email {i} ---\n"
        email_block += f"Subject: {e.get('subject', '(no subject)')}\n"
        email_block += f"From: {e.get('from_addr', 'unknown')}\n"
        email_block += f"Date: {e.get('date', 'unknown')}\n"
        email_block += f"Category: {e.get('category', 'general')}\n"
        email_block += f"Preview: {e.get('snippet', '')[:500]}\n"

    # Local-only call to vllm-coder via OpenAI-compatible /chat/completions.
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                f"{LOCAL_LLM_URL.rstrip('/')}/chat/completions",
                json={
                    "model": LOCAL_LLM_MODEL,
                    "messages": [
                        {
                            "role": "user",
                            "content": f"{EXTRACTION_PROMPT}\n\nHere are the emails to analyze:\n{email_block}",
                        }
                    ],
                    "max_tokens": 4096,
                    "temperature": 0.1,
                    "chat_template_kwargs": {"enable_thinking": False},
                },
            )
            resp.raise_for_status()
            data = resp.json()

        # Extract text from OpenAI-compatible response shape.
        text = (data["choices"][0]["message"]["content"] or "").strip()

        # Parse JSON — handle markdown code blocks
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]

        raw = json.loads(text)

        # Validate through Pydantic
        return EmailEnrichmentResult(
            deadlines=[Deadline(**d) for d in raw.get("deadlines", [])],
            schedule_changes=[ScheduleChange(**s) for s in raw.get("schedule_changes", [])],
            financial_events=[FinancialEvent(**f) for f in raw.get("financial_events", [])],
            grade_updates=[GradeUpdate(**g) for g in raw.get("grade_updates", [])],
            action_items=[ActionItem(**a) for a in raw.get("action_items", [])],
            source_indices=raw.get("source_indices", {}),
        )

    except httpx.HTTPStatusError as e:
        logger.error(f"Claude API error: {e.response.status_code} {e.response.text[:200]}")
        return EmailEnrichmentResult()
    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse Claude response as JSON: {e}")
        return EmailEnrichmentResult()
    except Exception as e:
        logger.exception(f"Enrichment failed: {e}")
        return EmailEnrichmentResult()
