"""Alert engine — generates StudentAlert nodes from golden record changes."""

import logging
from datetime import datetime, timezone, timedelta

from app.neo4j_driver import get_student_graph
from app.schema.models import StudentAlert, AlertType, AlertStatus, Priority, make_id
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)



def generate_alerts(student_email: str, enrichment_counts: dict) -> int:
    """Generate alerts. Auto-scheduled items get a summary alert; only critical/urgent items get individual alerts."""
    now = datetime.now(timezone.utc)
    total = 0
    scheduled_count = enrichment_counts.get("scheduled_count", 0)

    # 0. Summary alert for auto-scheduled items (one alert, not N)
    if scheduled_count > 0:
        summary_alert = StudentAlert(
            type=AlertType.NEW_DEADLINE,
            title=f"{scheduled_count} new item{'s' if scheduled_count != 1 else ''} added to your calendar",
            body=f"The email agent extracted {scheduled_count} dated item{'s' if scheduled_count != 1 else ''} from your inbox and scheduled them. Open the calendar to review.",
            priority=Priority.NORMAL,
            entity_type="Calendar",
            student_email=student_email,
        )
        _write_alert(summary_alert, now)
        total += 1

    # 1. Critical/urgent items still need individual alerts (things requiring action)
    # Only create alerts for items WITHOUT due_dates (can't auto-schedule them)
    total += _alert_unscheduled_critical(student_email, now)

    # 2. Changed deadlines (SUPERSEDES chain) — always alert
    total += _alert_changed_deadlines(student_email, now)

    # 3. Approaching deadlines (within 3 days) — student needs reminder
    total += _alert_approaching_deadlines(student_email, now)

    # 4. Grade updates — informational, not action
    total += _alert_new_entities(student_email, "GradeUpdate", now,
        AlertType.GRADE, "Grade update", Priority.NORMAL,
        lambda g: f"**{g.get('course_code', '?')} {g.get('assessment', '')}**: {g.get('result', '?')}")

    # 5. Missing responses (contacts with high email count, no recent reply)
    total += _alert_missing_responses(student_email, now)

    logger.info(f"Generated {total} alerts for {student_email} (scheduled: {scheduled_count})")
    return total



def _alert_unscheduled_critical(student_email: str, now: datetime) -> int:
    """Alert for critical action items that have no due_date (can't auto-schedule)."""
    cutoff = (now - timedelta(minutes=30)).isoformat()
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (a:ActionItem {student_email: $email})
        WHERE a.status = 'active'
          AND a.created_at > datetime($cutoff)
          AND a.priority IN ['critical', 'high']
          AND (a.due_date IS NULL OR a.due_date = '')
        RETURN a
        """, {"email": student_email, "cutoff": cutoff})

    count = 0
    for row in result.result_set:
        a = dict(zip([h[1] for h in result.header], row))
        alert = StudentAlert(
            type=AlertType.ACTION_REQUIRED,
            title=f"Action needed: {a.get('description', '?')[:60]}",
            body=f"**{a.get('description', '?')}** — no due date set, please review",
            priority=Priority.HIGH if a.get("priority") == "critical" else Priority.NORMAL,
            entity_type="ActionItem",
            student_email=student_email,
        )
        _write_alert(alert, now)
        count += 1
    return count



def _alert_new_entities(
    student_email: str, label: str, now: datetime,
    alert_type: AlertType, title_prefix: str, priority: Priority,
    body_fn, extra_where: str = "",
) -> int:
    """Generate alerts for entities created in the last 30 minutes (fresh from mining)."""
    cutoff = (now - timedelta(minutes=30)).isoformat()
    graph = get_student_graph(student_email)
    result = graph.query(f"""
        MATCH (e:{label} {{student_email: $email}})
        WHERE e.status = 'active'
          AND e.created_at > datetime($cutoff)
          {extra_where}
        RETURN e
        """, {"email": student_email, "cutoff": cutoff})

    count = 0
    for row in result.result_set:
        entity = dict(zip([h[1] for h in result.header], row))
        alert = StudentAlert(
            type=alert_type,
            title=f"{title_prefix}: {entity.get('title', entity.get('description', entity.get('result', '?')))}",
            body=body_fn(entity),
            priority=priority,
            entity_type=label,
            student_email=student_email,
        )
        _write_alert(alert, now)
        count += 1
    return count



def _alert_changed_deadlines(student_email: str, now: datetime) -> int:
    """Alert when a deadline's due date changed (SUPERSEDES relationship created recently)."""
    cutoff = (now - timedelta(minutes=30)).isoformat()
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (new:Deadline {student_email: $email})-[sup:SUPERSEDES]->(old:Deadline)
        WHERE sup.detected_at > datetime($cutoff)
        RETURN new, old, sup.changed_fields AS changed
        """, {"email": student_email, "cutoff": cutoff})

    count = 0
    for row in result.result_set:
        new_d = dict(zip([h[1] for h in result.header], row))
        old_d = dict(zip([h[1] for h in result.header], row))
        changed = new_d.get("changed")

        if "due_date" in changed:
            body = f"**{new_d.get('title', '?')}** moved from {old_d.get('due_date', '?')} to {new_d.get('due_date', '?')}"
        else:
            body = f"**{new_d.get('title', '?')}** was updated: {', '.join(changed)}"

        alert = StudentAlert(
            type=AlertType.CHANGED_DEADLINE,
            title=f"Deadline changed: {new_d.get('title', '?')}",
            body=body,
            priority=Priority.HIGH,
            entity_type="Deadline",
            student_email=student_email,
        )
        _write_alert(alert, now)
        count += 1
    return count



def _alert_approaching_deadlines(student_email: str, now: datetime) -> int:
    """Alert for deadlines within 7 days that haven't been alerted yet."""
    week_from_now = (now + timedelta(days=7)).strftime("%Y-%m-%d")
    today = now.strftime("%Y-%m-%d")

    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (d:Deadline {student_email: $email})
        WHERE d.status = 'active'
          AND d.due_date IS NOT NULL
          AND d.due_date >= $today
          AND d.due_date <= $week
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(d)
        WITH d, collect(et.category)[0] AS source_category
        RETURN d, source_category
        """, {"email": student_email, "today": today, "week": week_from_now})

    count = 0
    for row in result.result_set:
        d = dict(zip([h[1] for h in result.header], row))
        source_category = row[1] if len(row) > 1 else "general"
        days_left = _days_until(d.get("due_date"), now)
        if days_left is None:
            continue

        # Marketing/social deadlines (sale ends, event RSVPs) are never CRITICAL
        noise_categories = {"marketing", "social", "general"}
        if source_category in noise_categories:
            priority = Priority.NORMAL
        else:
            priority = Priority.CRITICAL if days_left <= 2 else Priority.HIGH if days_left <= 4 else Priority.NORMAL

        alert = StudentAlert(
            type=AlertType.APPROACHING_DEADLINE,
            title=f"Due in {days_left} day{'s' if days_left != 1 else ''}: {d.get('title', '?')}",
            body=f"**{d.get('title', '?')}** is due {d.get('due_date')}" + (f" ({d.get('course_code')})" if d.get('course_code') else ""),
            priority=priority,
            entity_type="Deadline",
            student_email=student_email,
        )
        _write_alert(alert, now)
        count += 1
    return count



def _alert_missing_responses(student_email: str, now: datetime) -> int:
    """Alert when a frequent/important contact sent email 3+ days ago with no reply detected."""
    three_days_ago = (now - timedelta(days=3)).isoformat()

    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (c:Contact)-[:SENT]->(e:EmailThread)<-[:HAS_EMAIL]-(s:Student {email: $email})
        WHERE e.category IN ['academic', 'finance']
          AND e.date < $cutoff
        WITH c, count(e) AS total, max(e.date) AS last_email
        WHERE total >= 3
        RETURN c.email AS contact, total, last_email
        ORDER BY total DESC LIMIT 5
        """, {"email": student_email, "cutoff": three_days_ago})

    count = 0
    for row in result.result_set:
        contact = row[0]
        alert = StudentAlert(
            type=AlertType.MISSING_RESPONSE,
            title=f"No reply to {contact}",
            body=f"**{contact}** has sent you {row[1]} emails. Last one was {row[2]}. Consider replying.",
            priority=Priority.NORMAL,
            entity_type="Contact",
            student_email=student_email,
        )
        _write_alert(alert, now)
        count += 1
    return count



def _write_alert(alert: StudentAlert, now: datetime):
    """Write a StudentAlert to Neo4j, linked to Student node."""
    aid = alert.alert_id()
    graph = get_student_graph(alert.student_email)
    result = graph.query("""
        MATCH (s:Student {email: $student_email})
        MERGE (a:StudentAlert {id: $id})
        ON CREATE SET
            a.type = $type,
            a.title = $title,
            a.body = $body,
            a.priority = $priority,
            a.status = 'new',
            a.entity_type = $entity_type,
            a.student_email = $student_email,
            a.created_at = datetime($now)
        MERGE (s)-[:HAS_ALERT]->(a)
        """, {"id": aid, "type": alert.type.value, "title": alert.title, "body": alert.body, "priority": alert.priority.value, "entity_type": alert.entity_type, "student_email": alert.student_email, "now": now.isoformat()})



def _days_until(date_str: str | None, now: datetime) -> int | None:
    if not date_str:
        return None
    try:
        target = datetime.strptime(date_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return max(0, (target - now).days)
    except (ValueError, TypeError):
        return None
