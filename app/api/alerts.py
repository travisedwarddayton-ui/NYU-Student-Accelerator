"""Alerts API — serves proactive alerts to the frontend."""

import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/alerts")
async def list_alerts(request: Request, status: str | None = None, limit: int = 20):
    """Get alerts for the current student, newest first."""
    email = get_session_email(request)
    graph = get_student_graph(email)

    where = "WHERE a.student_email = $email"
    if status:
        where += " AND a.status = $status"
    else:
        # Default: hide actioned and dismissed
        where += " AND a.status IN ['new', 'seen']"

    result = graph.query(f"""
        MATCH (a:StudentAlert)
        {where}
        // Try to find the source email via EXTRACTED relationship
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(src {{id: a.id}})
        // Fallback: find email by matching title keywords to subject
        WITH a, et
        OPTIONAL MATCH (et2:EmailThread {{student_email: $email}})
        WHERE et IS NULL AND et2.subject CONTAINS substring(a.title, 0, 30)
        WITH a, COALESCE(et, et2) AS source_email
        RETURN a.id AS id, a.type AS type, a.title AS title, a.body AS body,
               a.priority AS priority, a.status AS status, a.entity_type AS entity_type,
               a.created_at AS created_at,
               source_email.gmail_id AS gmail_id,
               source_email.subject AS email_subject,
               source_email.from_addr AS email_from
        ORDER BY
            CASE a.priority
                WHEN 'critical' THEN 0
                WHEN 'high' THEN 1
                WHEN 'normal' THEN 2
                WHEN 'low' THEN 3
            END,
            a.created_at DESC
        LIMIT $limit
        """, {"email": email, "status": status, "limit": limit})
    rows = [dict(zip([h[1] for h in result.header], r)) for r in result.result_set]
    alerts = []
    for r in rows:
        created = r["created_at"]
        gmail_id = r["gmail_id"]
        alert = {
            "id": r["id"],
            "type": r["type"],
            "title": r["title"],
            "body": r["body"],
            "priority": r["priority"],
            "status": r["status"],
            "entity_type": r["entity_type"],
            "created_at": created.iso_format() if hasattr(created, "iso_format") else str(created),
            "email_subject": r["email_subject"],
            "email_from": r["email_from"],
        }
        if gmail_id:
            alert["gmail_id"] = gmail_id
        alerts.append(alert)
    return alerts


@router.get("/alerts/count")
async def alert_count(request: Request):
    """Count unread alerts."""
    email = get_session_email(request)
    graph = get_student_graph(email)

    result = graph.query("MATCH (a:StudentAlert {student_email: $email, status: 'new'}) RETURN count(a) AS count", {"email": email})
    rows = [dict(zip([h[1] for h in result.header], r)) for r in result.result_set]
    count = rows[0]["count"]
    return {"count": count}


@router.post("/alerts/{alert_id}/seen")
async def mark_seen(alert_id: str, request: Request):
    """Mark an alert as seen."""
    email = get_session_email(request)
    graph = get_student_graph(email)

    graph.query("""
        MATCH (a:StudentAlert {id: $id, student_email: $email})
        SET a.status = 'seen', a.seen_at = datetime()
        """, {"id": alert_id, "email": email})
    return {"ok": True}


@router.post("/alerts/{alert_id}/dismiss")
async def dismiss_alert(alert_id: str, request: Request):
    """Dismiss an alert."""
    email = get_session_email(request)
    graph = get_student_graph(email)

    graph.query("""
        MATCH (a:StudentAlert {id: $id, student_email: $email})
        SET a.status = 'dismissed', a.dismissed_at = datetime()
        """, {"id": alert_id, "email": email})
    return {"ok": True}


class ScheduleAlertRequest(BaseModel):
    alert_id: str
    when: str = "today"  # today, tomorrow, this_week
    duration_min: int = 30


@router.post("/alerts/{alert_id}/schedule")
async def schedule_alert(alert_id: str, body: ScheduleAlertRequest, request: Request):
    """Schedule an alert as a calendar block, mark it as actioned, dedupe."""
    email = get_session_email(request)
    graph = get_student_graph(email)
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)

    # Map "when" to date
    if body.when == "today":
        target_date = now.strftime("%Y-%m-%d")
    elif body.when == "tomorrow":
        target_date = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    elif body.when == "this_week":
        target_date = (now + timedelta(days=3)).strftime("%Y-%m-%d")
    else:
        target_date = body.when  # accept ISO date

    # Get the alert
    result = graph.query("MATCH (a:StudentAlert {id: $id, student_email: $email}) RETURN a.title AS title, a.entity_type AS entity_type", {"id": alert_id, "email": email})
    rows = [dict(zip([h[1] for h in result.header], r)) for r in result.result_set]
    if not rows:
        raise HTTPException(404, "Alert not found")

    title = rows[0]["title"]
    entity_type = rows[0]["entity_type"]

    # Dedup check: is there already a Deadline or ActionItem on this date with this title?
    result = graph.query("""
        OPTIONAL MATCH (d:Deadline {student_email: $email, title: $title, due_date: $date}) WHERE d.status = 'active'
        OPTIONAL MATCH (a:ActionItem {student_email: $email, description: $title, due_date: $date}) WHERE a.status = 'active'
        RETURN d.id AS d_id, a.id AS a_id
        """, {"email": email, "title": title, "date": target_date})
    rows = [dict(zip([h[1] for h in result.header], r)) for r in result.result_set]
    existing = rows[0] if rows else {}

    already_scheduled = bool(existing and (existing["d_id"] or existing["a_id"]))

    if not already_scheduled:
        # Find the linked entity and update its due_date, OR create a new ActionItem
        # First try to find by title match
        result = graph.query("""
            OPTIONAL MATCH (d:Deadline {student_email: $email})
            WHERE d.status = 'active' AND d.title CONTAINS substring($title, 0, 30)
              AND (d.due_date IS NULL OR d.due_date = '')
            WITH d LIMIT 1
            SET d.due_date = $date
            RETURN d.id AS updated_id
            """, {"email": email, "title": title, "date": target_date})
        rows = [dict(zip([h[1] for h in result.header], r)) for r in result.result_set]
        updated = rows[0] if rows else {}

        if not updated or not updated["updated_id"]:
            # Try ActionItem
            result = graph.query("""
                OPTIONAL MATCH (a:ActionItem {student_email: $email})
                WHERE a.status = 'active' AND a.description CONTAINS substring($title, 0, 30)
                  AND (a.due_date IS NULL OR a.due_date = '')
                WITH a LIMIT 1
                SET a.due_date = $date
                RETURN a.id AS updated_id
                """, {"email": email, "title": title, "date": target_date})
            rows = [dict(zip([h[1] for h in result.header], r)) for r in result.result_set]
            updated = rows[0] if rows else {}

        if not updated or not updated["updated_id"]:
            # No existing entity — create a new ActionItem
            import hashlib
            new_id = hashlib.sha256(f"{email}:scheduled:{title}:{target_date}".encode()).hexdigest()[:16]
            graph.query("""
                MATCH (s:Student {email: $email})
                CREATE (a:ActionItem {
                    id: $id,
                    description: $title,
                    student_email: $email,
                    status: 'active',
                    type: 'other',
                    priority: 'normal',
                    due_date: $date,
                    completed: false,
                    confidence: 1.0,
                    created_at: datetime()
                })
                CREATE (s)-[:HAS_ACTION]->(a)
                """, {"id": new_id, "email": email, "title": title, "date": target_date})

    # Mark the alert as actioned (so it disappears from urgent list)
    graph.query("""
        MATCH (a:StudentAlert {id: $id, student_email: $email})
        SET a.status = 'actioned',
            a.actioned_at = datetime(),
            a.scheduled_for = $date
        """, {"id": alert_id, "email": email, "date": target_date})

    return {
        "ok": True,
        "scheduled_for": target_date,
        "duplicate": already_scheduled,
        "title": title,
    }


@router.get("/alerts/{alert_id}/resolve")
async def resolve_alert(alert_id: str, request: Request):
    """Get actionable resolution options for an alert.

    Returns: { actions: [{type, label, url, ...}, ...] }
    Action types: open_email, schedule_block, click_link, draft_reply, mark_done
    """
    email = get_session_email(request)
    graph = get_student_graph(email)

    # Get alert + source email
    result = graph.query("""
        MATCH (a:StudentAlert {id: $id, student_email: $email})
        OPTIONAL MATCH (et:EmailThread {student_email: $email})
        WHERE et.subject CONTAINS substring(a.title, 0, 30)
        WITH a, et LIMIT 1
        RETURN a.title AS title, a.body AS body, a.type AS type,
               a.priority AS priority, a.entity_type AS entity_type,
               et.gmail_id AS gmail_id, et.subject AS email_subject,
               et.from_addr AS email_from
        """, {"id": alert_id, "email": email})
    rows = [dict(zip([h[1] for h in result.header], r)) for r in result.result_set]
    record = rows[0] if rows else {}
    if not record:
        raise HTTPException(404, "Alert not found")

    actions = []
    gmail_id = record["gmail_id"]

    # Action 1: Open the source email (always available if we have it)
    if gmail_id:
        actions.append({
            "type": "open_email",
            "label": "Read & Reply",
            "icon": "\u2709",
            "gmail_id": gmail_id,
        })

    # Action 2: Schedule it on the calendar (for action items / deadlines)
    if record["entity_type"] in ("Deadline", "ActionItem"):
        actions.append({
            "type": "schedule_block",
            "label": "Add to Calendar",
            "icon": "\U0001f4c5",
            "alert_id": alert_id,
            "title": record["title"],
        })

    # Action 3: If we have a Gmail ID, fetch the body to extract URLs
    if gmail_id:
        try:
            from app.store import get_student_by_email
            from app.sync.run import _ensure_fresh_token
            import httpx, re
            student = get_student_by_email(email)
            if student:
                token = await _ensure_fresh_token(student)
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(
                        f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{gmail_id}",
                        params={"format": "full"},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    if resp.status_code == 200:
                        from app.api.gmail_actions import _extract_body
                        body_text = _extract_body(resp.json().get("payload", {}))
                        # Find URLs in the email body
                        urls = re.findall(r'https?://[^ - <>"]+', body_text)
                        # Filter to relevant ones (skip tracking, images, etc.)
                        skip_patterns = ["unsubscribe", "tracking", "click.", "/u/", ".gif", ".png", ".jpg",
                                          "google.com/calendar", "fonts.google", "googleusercontent"]
                        relevant_urls = []
                        seen_domains = set()
                        for url in urls:
                            if any(p in url.lower() for p in skip_patterns):
                                continue
                            domain = url.split("/")[2] if "/" in url[8:] else url
                            if domain in seen_domains:
                                continue
                            seen_domains.add(domain)
                            relevant_urls.append(url)
                            if len(relevant_urls) >= 3:
                                break

                        for url in relevant_urls:
                            domain = url.split("/")[2] if "/" in url[8:] else url
                            actions.append({
                                "type": "click_link",
                                "label": f"Open {domain}",
                                "icon": "\U0001f517",
                                "url": url,
                            })
        except Exception as e:
            logger.debug(f"URL extraction failed: {e}")

    # Action 4: Mark done (always available)
    actions.append({
        "type": "mark_done",
        "label": "Mark Done",
        "icon": "\u2705",
        "alert_id": alert_id,
    })

    return {"alert_id": alert_id, "title": record["title"], "actions": actions}


@router.get("/briefing")
async def get_briefing(request: Request):
    """Get the pre-computed briefing (instant, no LLM call)."""
    email = get_session_email(request)
    graph = get_student_graph(email)
    result = graph.query("MATCH (st:Student {email: $email}) RETURN st.briefing AS briefing, st.briefing_generated_at AS generated_at", {"email": email})
    rows = [dict(zip([h[1] for h in result.header], r)) for r in result.result_set]
    if rows and rows[0]["briefing"]:
        return {"briefing": rows[0]["briefing"], "generated_at": rows[0]["generated_at"]}
    return {"briefing": None, "generated_at": None}


@router.post("/briefing/refresh")
async def refresh_briefing(request: Request):
    """Clear cached briefing and regenerate via the email agent immediately."""
    email = get_session_email(request)
    from app.mining.briefing import cache_agent_briefing
    graph = get_student_graph(email)
    graph.query("MATCH (st:Student {email: $email}) REMOVE st.briefing, st.briefing_generated_at", {"email": email})
    result = await cache_agent_briefing(email)
    if result.get("briefing"):
        return {"ok": True, "briefing": result["briefing"]}
    return {"ok": False, "briefing": None}


@router.get("/schema/audit")
async def schema_audit(request: Request):
    """Audit the student's graph for schema violations and orphaned nodes."""
    email = get_session_email(request)
    from app.schema.enforcer import StudentGraph
    graph = StudentGraph(email)
    return graph.audit()


@router.post("/alerts/dismiss-all")
async def dismiss_all(request: Request):
    """Dismiss all alerts for the student."""
    email = get_session_email(request)
    graph = get_student_graph(email)

    graph.query("""
        MATCH (a:StudentAlert {student_email: $email})
        WHERE a.status = 'new'
        SET a.status = 'dismissed', a.dismissed_at = datetime()
        """, {"email": email})
    return {"ok": True}
