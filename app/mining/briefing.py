"""Agent-generated briefing — cached as properties on the Student node in Neo4j."""

import logging
import uuid
from datetime import datetime, timezone

import httpx

from app.config import settings
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)

BRIEFING_PROMPT = """Generate a Quick Briefing for this student. Think like a smart advisor who has read every email in their inbox. Your job is to surface only what actually matters to a university student right now.

## Step 1 — Query what exists

Run these three queries:

1. Active deadlines due in the next 14 days — with source email context:
   MATCH (d:Deadline {student_email: $email, status: 'active'})
   WHERE d.due_date >= date() AND d.due_date <= date() + duration({days: 14})
   OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(d)
   WITH d, collect(et)[0] AS src
   RETURN d.title, d.due_date, d.course_code, src.gmail_id, src.category, src.from_addr
   ORDER BY d.due_date ASC

2. Active action items — with source email context:
   MATCH (a:ActionItem {student_email: $email, status: 'active'})
   OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(a)
   WITH a, collect(et)[0] AS src
   RETURN a.description, a.priority, a.due_date, src.gmail_id, src.category, src.from_addr
   ORDER BY CASE a.priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1 ELSE 2 END LIMIT 10

3. Recent unread emails from academic/finance senders (last 7 days):
   MATCH (s:Student {email: $email})-[:HAS_EMAIL]->(et:EmailThread)
   WHERE et.category IN ['academic', 'finance'] AND et.is_read = false
   RETURN et.subject, et.from_addr, et.gmail_id, et.date
   ORDER BY et.date DESC LIMIT 10

## Step 2 — Reason about EACH item before including it

For every deadline and action item you found, ask yourself:
- **What is the CONSEQUENCE if the student ignores this?**
  - If the answer is "nothing happens" or "they miss a sale" — DO NOT INCLUDE IT
  - If the answer is "their grade drops", "they lose financial aid", "their registration is blocked" — INCLUDE IT
- **Who sent the source email?**
  - Professors, nyu.edu domains, registrar, bursar, financial aid, advisors → likely matters
  - Retail brands (Apple, Amazon, Waves Audio, any commercial store), promotional senders → EXCLUDE
  - Marketing/newsletter category → EXCLUDE regardless of due date
- **Would a student regret missing this tomorrow?**
  - "Apple sale ended" → No. A student does not care.
  - "VP/SWCB submission deadline" → Yes, if they're in that program.
  - "Package pickup deadline" → Only if it's a critical package — think about context.

**Never include:**
- Sale end dates, promotional expiry dates, discount expirations from any commercial sender
- Items where `src.category` is 'marketing' or the `src.from_addr` is a commercial domain
- Automated newsletters, digests, or any email the student did not need to act on

## Step 3 — Write the briefing

**Output ONLY the briefing. No reasoning narration, no filtering commentary, no preamble. Start directly with the first section header.**

Use these sections. Only populate a section if there are real items for it:

**### Urgent / Action Required** — due within 48 hours AND has real academic/financial/compliance consequence
**### Upcoming Deadlines** — academic, financial aid, or university compliance deadlines in next 14 days
**### Needs Your Attention** — action items from academic contacts; unanswered emails from professors/advisors
**### Recent from Your University** — notable unread emails from .edu senders in last 7 days

For each item:
- State what it is and WHY it matters to this student
- Include the due date
- End with [[open:GMAIL_ID]] so the student can open the source email directly

Max 5 items per section. If a section has nothing real, omit it entirely. Do not explain what you filtered out.
"""


async def cache_agent_briefing(student_email: str) -> dict:
    """Call the email agent to generate a briefing, cache on the Student node in Neo4j."""
    now = datetime.now(timezone.utc).isoformat()

    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(
                f"{settings.agent_service_url}/invoke",
                json={
                    "message": BRIEFING_PROMPT,
                    "student_email": student_email,
                    "agent": "email_agent",
                    "conversation_id": f"briefing-{uuid.uuid4()}",
                },
            )
            resp.raise_for_status()
            data = resp.json()
            briefing_text = data.get("response", "")
    except Exception as e:
        logger.error(f"Agent briefing failed for {student_email}: {e}")
        return {"briefing": None}

    graph = get_student_graph(student_email)
    result = graph.query(
        """
        MERGE (st:Student {email: $email})
        SET st.briefing = $briefing,
            st.briefing_generated_at = $now,
            st.briefing_source = 'agent'
        """,
        {
            "email": student_email,
            "briefing": briefing_text,
            "now": now,
        },
    )

    logger.info(f"Agent briefing cached for {student_email} ({len(briefing_text)} chars)")
    return {"briefing": briefing_text}
