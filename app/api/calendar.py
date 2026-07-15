"""Calendar API — merges Google Calendar + golden record into unified day view."""

import logging
from datetime import datetime, timezone, timedelta
from calendar import monthrange

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/calendar/plan")
async def get_plan(request: Request):
    """Get the AI-optimized time-blocked schedule."""
    email = get_session_email(request)
    from app.planner.engine import generate_plan
    return generate_plan(email)


@router.get("/calendar/board")
async def get_board(request: Request):
    """Get all active items grouped by urgency — the 'what needs attention' view."""
    email = get_session_email(request)
    # Use student-specific graph
    graph = get_student_graph(email)
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")

    lanes = {
        "overdue": {"label": "Overdue", "icon": "\U0001f6a8", "items": []},
        "today": {"label": "Today", "icon": "\u26a1", "items": []},
        "this_week": {"label": "This Week", "icon": "\U0001f4c5", "items": []},
        "upcoming": {"label": "Coming Up", "icon": "\U0001f4cb", "items": []},
        "open": {"label": "Open Tasks", "icon": "\U0001f7e0", "items": []},
        "done": {"label": "Done", "icon": "\u2705", "items": []},
    }

    seen_titles = set()  # dedup

    def _safe_query(graph, cypher, **params):
        """Run query, return records or empty list on error."""
        try:
            result = graph.query(cypher, params)
            return result.result_set
        except Exception as e:
            logger.debug(f"Query skipped: {e}")
            return []

    # Deadlines
    result = _safe_query(graph,
        """
        MATCH (d:Deadline {student_email: $email})
        WHERE d.status = 'active'
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(d)
        WITH d, collect(et.gmail_id)[0] AS gmail_id
        RETURN DISTINCT d.title AS title, d.due_date AS due, d.course_code AS course,
               d.type AS subtype, gmail_id
        """,
        email=email,
    )
    for r in result:
        title = r[0]
        if title in seen_titles:
            continue
        seen_titles.add(title)
        item = _build_item("deadline", r[0], r[1], r[2],
                           r[3], None, r[4], "#E85D75")
        _place_item(item, lanes, today, now)

    # Financial events
    result = _safe_query(graph,
        """
        MATCH (f:FinancialEvent {student_email: $email})
        WHERE f.status = 'active'
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(f)
        WITH f, collect(et.gmail_id)[0] AS gmail_id
        RETURN DISTINCT f.title AS title, f.due_date AS due, f.amount AS amount,
               f.type AS subtype, f.action_required AS action_required, gmail_id
        """,
        email=email,
    )
    for r in result:
        title = r[0]
        if title in seen_titles:
            continue
        seen_titles.add(title)
        item = _build_item("financial", r[0], r[1], None,
                           r[3], r[2], r[4], "#00b894")
        _place_item(item, lanes, today, now)

    # Action items
    result = _safe_query(graph,
        """
        MATCH (a:ActionItem {student_email: $email})
        WHERE a.status = 'active'
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(a)
        WITH a, collect(et.gmail_id)[0] AS gmail_id
        RETURN DISTINCT a.description AS title, a.due_date AS due, a.priority AS priority,
               a.type AS subtype, gmail_id
        """,
        email=email,
    )
    for r in result:
        title = r[0]
        if title in seen_titles:
            continue
        seen_titles.add(title)
        item = _build_item("action", r[0], r[1], None,
                           r[3], None, r[4], "#E8A838")
        item["priority"] = r[2]
        _place_item(item, lanes, today, now)

    # Calendar events (today + upcoming)
    result = _safe_query(graph,
        """
        MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent)
        WHERE ev.start >= $today
        RETURN ev.title AS title, ev.start AS start, ev.location AS location
        ORDER BY ev.start LIMIT 20
        """,
        email=email, today=today,
    )
    for r in result:
        title = r[0]
        if title in seen_titles:
            continue
        seen_titles.add(title)
        due = _extract_date(r[1])
        item = {
            "type": "event", "title": title, "due": due,
            "time": _extract_time(r[1]), "location": r[2],
            "color": "#4A90D9",
        }
        _place_item(item, lanes, today, now)

    # Done items (recently completed)
    for label, title_field in [("Deadline", "title"), ("ActionItem", "description"), ("FinancialEvent", "title")]:
        try:
            result = graph.query(
                f"""
                MATCH (n:{label} {{student_email: $email}})
                WHERE n.status = 'completed'
                RETURN DISTINCT n.{title_field} AS title
                LIMIT 5
                """,
                {"email": email}
            )
            for r in result.result_set:
                title = r[0]
                if title and title not in seen_titles:
                    seen_titles.add(title)
                    lanes["done"]["items"].append({
                        "type": label.lower(), "title": title, "color": "#555",
                    })
        except Exception as e:
            logger.debug(f"Done query for {label} skipped: {e}")

    # Week strip — which days have items
    week_strip = []
    for i in range(7):
        d = now + timedelta(days=i)
        ds = d.strftime("%Y-%m-%d")
        dn = d.strftime("%a")
        dl = d.strftime("%d")
        has_items = False
        for lane in lanes.values():
            if any(item.get("due") and str(item["due"])[:10] == ds for item in lane["items"]):
                has_items = True
                break
        week_strip.append({"date": ds, "day": dn, "num": dl, "is_today": i == 0, "has_items": has_items})

    # Keep lanes in order, include empty ones for kanban structure
    ordered = ["overdue", "today", "this_week", "upcoming", "open", "done"]
    result_lanes = [lanes[k] for k in ordered]
    total = sum(len(l["items"]) for l in result_lanes)

    return {"lanes": result_lanes, "total_items": total, "week_strip": week_strip}


class EventUpdateRequest(BaseModel):
    title: str
    node_type: str = "event"  # event | deadline
    notes: str | None = None
    location: str | None = None


@router.get("/calendar/event")
async def get_event(request: Request, title: str, node_type: str = "event"):
    """Fetch a single calendar event or deadline by title."""
    email = get_session_email(request)
    graph = get_student_graph(email)
    if node_type == "event":
        result = graph.query(
            """
            MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent {title: $title})
            RETURN ev.title AS title, ev.start AS start, ev.end AS end_time,
                   ev.location AS location, ev.notes AS notes,
                   ev.source_email AS source_email, ev.enriched_at AS enriched_at
            LIMIT 1
            """,
            {"email": email, "title": title},
        )
    elif node_type == "deadline":
        result = graph.query(
            """
            MATCH (d:Deadline {student_email: $email, title: $title})
            RETURN d.title AS title, d.due_date AS due_date,
                   d.notes AS notes, d.source_email AS source_email,
                   d.course_code AS course_code, d.priority AS priority,
                   d.enriched_at AS enriched_at
            LIMIT 1
            """,
            {"email": email, "title": title},
        )
    elif node_type == "financial":
        result = graph.query(
            """
            MATCH (f:FinancialEvent {student_email: $email, title: $title})
            RETURN f.title AS title, f.due_date AS due_date,
                   f.notes AS notes, f.amount AS amount, f.currency AS currency,
                   f.action_required AS action_required, f.type AS subtype
            LIMIT 1
            """,
            {"email": email, "title": title},
        )
    else:  # action
        result = graph.query(
            """
            MATCH (a:ActionItem {student_email: $email, description: $title})
            RETURN a.description AS title, a.due_date AS due_date,
                   a.notes AS notes, a.priority AS priority, a.type AS subtype
            LIMIT 1
            """,
            {"email": email, "title": title},
        )
    r = first_dict(result)
    if not r:
        raise HTTPException(status_code=404, detail="Event not found")
    return dict(zip(result.header, r))


@router.patch("/calendar/event")
async def update_event(request: Request, body: EventUpdateRequest):
    """Update notes/location on a calendar event or deadline."""
    email = get_session_email(request)
    graph = get_student_graph(email)
    if body.node_type == "event":
        graph.query(
            """
            MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent {title: $title})
            SET ev.notes = $notes,
                ev.location = COALESCE($location, ev.location),
                ev.updated_at = datetime()
            """,
            {"email": email, "title": body.title,
             "notes": body.notes, "location": body.location},
        )
    elif body.node_type == "deadline":
        graph.query(
            """
            MATCH (d:Deadline {student_email: $email, title: $title})
            SET d.notes = $notes, d.updated_at = datetime()
            """,
            {"email": email, "title": body.title, "notes": body.notes},
        )
    elif body.node_type == "financial":
        graph.query(
            """
            MATCH (f:FinancialEvent {student_email: $email, title: $title})
            SET f.notes = $notes, f.updated_at = datetime()
            """,
            {"email": email, "title": body.title, "notes": body.notes},
        )
    elif body.node_type == "action":
        graph.query(
            """
            MATCH (a:ActionItem {student_email: $email, description: $title})
            SET a.notes = $notes, a.updated_at = datetime()
            """,
            {"email": email, "title": body.title, "notes": body.notes},
        )
    return {"ok": True}


def _build_item(item_type, title, due, course, subtype, amount, gmail_id, color):
    item = {"type": item_type, "title": title, "due": due, "color": color}
    if course:
        item["course"] = course
    if subtype:
        item["subtype"] = subtype
    if amount:
        item["amount"] = amount
    if gmail_id:
        item["gmail_id"] = gmail_id
    return item


def _place_item(item, lanes, today, now):
    due = item.get("due")
    if not due:
        lanes["open"]["items"].append(item)
        return

    due_str = str(due)[:10]
    if due_str < today:
        lanes["overdue"]["items"].append(item)
    elif due_str == today:
        lanes["today"]["items"].append(item)
    elif due_str <= (now + timedelta(days=7)).strftime("%Y-%m-%d"):
        lanes["this_week"]["items"].append(item)
    else:
        lanes["upcoming"]["items"].append(item)


class MoveItemRequest(BaseModel):
    item_title: str
    item_type: str
    target_lane: str


@router.post("/calendar/move")
async def move_item(request: Request, body: MoveItemRequest):
    """Move a kanban card to a different lane — updates due_date or status."""
    email = get_session_email(request)
    return _board_action(email, "reschedule" if body.target_lane != "done" else "complete",
                         body.item_title, body.item_type, body.target_lane)


class BoardActionRequest(BaseModel):
    student_email: str
    action: str  # complete, archive, reschedule, bulk_clean, prioritize
    title: str | None = None
    item_type: str | None = None
    new_due_date: str | None = None
    priority: str | None = None
    older_than_days: int | None = None


@router.post("/calendar/board-action")
async def board_action(body: BoardActionRequest):
    """Agent-callable board management endpoint."""
    return _board_action_impl(body)


def _board_action_impl(body: BoardActionRequest) -> dict:
    # Use student-specific graph
    graph = get_student_graph(body.student_email)
    email = body.student_email
    now = datetime.now(timezone.utc)

    label_map = {"deadline": "Deadline", "action": "ActionItem", "financial": "FinancialEvent"}

    if body.action == "complete" and body.title:
        label = label_map.get(body.item_type, "")
        if not label:
            # Try all labels
            for lbl, tf in [("Deadline", "title"), ("ActionItem", "description"), ("FinancialEvent", "title")]:
                graph.query(
                    f"""
                    MATCH (n:{lbl} {{student_email: $email}}) WHERE n.{tf} = $title SET n.status = 'completed'
                    """,
                    {"email": email, "title": body.title},
                )
        else:
            tf = "description" if label == "ActionItem" else "title"
            graph.query(
                f"""
                MATCH (n:{label} {{student_email: $email}}) WHERE n.{tf} = $title SET n.status = 'completed'
                """,
                {"email": email, "title": body.title},
            )
        return {"ok": True, "action": "completed", "title": body.title}

    elif body.action == "archive" and body.title:
        for lbl, tf in [("Deadline", "title"), ("ActionItem", "description"), ("FinancialEvent", "title")]:
            graph.query(
                f"""
                MATCH (n:{lbl} {{student_email: $email}}) WHERE n.{tf} = $title SET n.status = 'dismissed'
                """,
                {"email": email, "title": body.title},
            )
        return {"ok": True, "action": "archived", "title": body.title}

    elif body.action == "reschedule" and body.title and body.new_due_date:
        for lbl, tf in [("Deadline", "title"), ("ActionItem", "description"), ("FinancialEvent", "title")]:
            graph.query(
                f"""
                MATCH (n:{lbl} {{student_email: $email}}) WHERE n.{tf} = $title SET n.due_date = $due
                """,
                {"email": email, "title": body.title, "due": body.new_due_date},
            )
        return {"ok": True, "action": "rescheduled", "title": body.title, "new_due_date": body.new_due_date}

    elif body.action == "bulk_clean" and body.older_than_days:
        cutoff = (now - timedelta(days=body.older_than_days)).strftime("%Y-%m-%d")
        total = 0
        result = graph.query(
            """
            MATCH (n:Deadline {student_email: $email})
            WHERE n.status = 'active' AND n.due_date IS NOT NULL AND n.due_date < $cutoff
            SET n.status = 'dismissed'
            RETURN count(n) AS cleaned
            """,
            {"email": email, "cutoff": cutoff},
        )
        total += result.result_set[0][0] if result.result_set else 0
        
        result = graph.query(
            """
            MATCH (n:ActionItem {student_email: $email})
            WHERE n.status = 'active' AND n.due_date IS NOT NULL AND n.due_date < $cutoff
            SET n.status = 'dismissed'
            RETURN count(n) AS cleaned
            """,
            {"email": email, "cutoff": cutoff},
        )
        total += result.result_set[0][0] if result.result_set else 0
        
        result = graph.query(
            """
            MATCH (n:FinancialEvent {student_email: $email})
            WHERE n.status = 'active' AND n.due_date IS NOT NULL AND n.due_date < $cutoff
            SET n.status = 'dismissed'
            RETURN count(n) AS cleaned
            """,
            {"email": email, "cutoff": cutoff},
        )
        total += result.result_set[0][0] if result.result_set else 0
        return {"ok": True, "action": "bulk_clean", "archived": total, "older_than_days": body.older_than_days}

    elif body.action == "prioritize" and body.title and body.priority:
        graph.query(
            "MATCH (n:ActionItem {student_email: $email}) WHERE n.description = $title SET n.priority = $pri",
            {"email": email, "title": body.title, "pri": body.priority},
        )
        return {"ok": True, "action": "prioritized", "title": body.title, "priority": body.priority}

    return {"ok": False, "error": "Invalid action or missing params"}


def _board_action(email, action, title, item_type, lane):
    now = datetime.now(timezone.utc)
    lane_dates = {
        "today": now.strftime("%Y-%m-%d"),
        "this_week": (now + timedelta(days=3)).strftime("%Y-%m-%d"),
        "upcoming": (now + timedelta(days=14)).strftime("%Y-%m-%d"),
    }
    body = BoardActionRequest(
        student_email=email, action=action, title=title, item_type=item_type,
        new_due_date=lane_dates.get(lane),
    )
    return _board_action_impl(body)


@router.get("/calendar/week")
async def get_week(request: Request, offset: int = 0):
    """Get 7 days of events starting from today + offset weeks."""
    email = get_session_email(request)

    now = datetime.now(timezone.utc)
    start_date = now + timedelta(weeks=offset)
    # Align to Monday
    start_date = start_date - timedelta(days=start_date.weekday())

    days_data = []
    # Use student-specific graph
    graph = get_student_graph(email)

    for i in range(7):
        day = start_date + timedelta(days=i)
        date_str = day.strftime("%Y-%m-%d")
        day_name = day.strftime("%a")
        day_num = day.strftime("%b %d")
        is_today = day.strftime("%Y-%m-%d") == now.strftime("%Y-%m-%d")
        is_past = day.date() < now.date()
        items = []

        # Calendar events
        result = graph.query(
            """
            MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent)
            WHERE ev.start STARTS WITH $date
            RETURN ev.title AS title, ev.start AS start, ev.end AS end_time,
                   ev.location AS location
            ORDER BY ev.start
            """,
            {"email": email, "date": date_str},
        )
        for r in result.result_set:
            items.append({
                "type": "event", "title": r[0],
                "time": _extract_time(r[1]),
                "location": r[3],
                "color": "#4A90D9",
            })

        # Deadlines — aggregate email sources to avoid one-row-per-email duplication
        result = graph.query(
            """
            MATCH (d:Deadline {student_email: $email})
            WHERE d.status = 'active' AND d.due_date = $date
            WITH d
            OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(d)
            WITH d, collect(et.gmail_id)[0] AS gmail_id
            RETURN DISTINCT d.title AS title, d.course_code AS course, d.type AS dtype,
                   gmail_id
            ORDER BY d.title
            """,
            {"email": email, "date": date_str},
        )
        seen_deadlines: set[str] = set()
        for r in result.result_set:
            key = r[0] or ""
            if key in seen_deadlines:
                continue
            seen_deadlines.add(key)
            item = {"type": "deadline", "title": r[0], "course": r[1],
                    "subtype": r[2], "color": "#E85D75"}
            if r[3]:
                item["gmail_id"] = r[3]
            items.append(item)

        # Financial events
        result = graph.query(
            """
            MATCH (f:FinancialEvent {student_email: $email})
            WHERE f.status = 'active' AND f.due_date = $date
            WITH f
            OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(f)
            WITH f, collect(et.gmail_id)[0] AS gmail_id
            RETURN DISTINCT f.title AS title, f.amount AS amount, f.type AS ftype,
                   f.action_required AS action_required, gmail_id
            ORDER BY f.title
            """,
            {"email": email, "date": date_str},
        )
        seen_financial: set[str] = set()
        for r in result.result_set:
            key = r[0] or ""
            if key in seen_financial:
                continue
            seen_financial.add(key)
            item = {"type": "financial", "title": r[0], "amount": r[1],
                    "subtype": r[2], "action_required": r[3],
                    "color": "#00b894"}
            if r[4]:
                item["gmail_id"] = r[4]
            items.append(item)

        # Action items
        result = graph.query(
            """
            MATCH (a:ActionItem {student_email: $email})
            WHERE a.status = 'active' AND a.due_date = $date
            WITH a
            OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(a)
            WITH a, collect(et.gmail_id)[0] AS gmail_id
            RETURN DISTINCT a.description AS title, a.priority AS priority, a.type AS atype,
                   gmail_id
            ORDER BY a.description
            """,
            {"email": email, "date": date_str},
        )
        seen_actions: set[str] = set()
        for r in result.result_set:
            key = r[0] or ""
            if key in seen_actions:
                continue
            seen_actions.add(key)
            item = {"type": "action", "title": r[0], "priority": r[1],
                    "subtype": r[2], "color": "#E8A838"}
            if r[3]:
                item["gmail_id"] = r[3]
            items.append(item)

        # ── Semantic study blocks — auto-populated by the scheduler from
        # LMSAssignment + MENTIONS-linked LMSConcepts.  Color comes from the
        # owning course; theme = the cluster's dominant concept.
        result = graph.query(
            """
            MATCH (b:StudyBlock {student_email: $email})
            WHERE b.block_date = $date
            OPTIONAL MATCH (b)-[:PREPS_FOR]->(a:LMSAssignment)
            WITH b, collect(DISTINCT a.lms_id)[0] AS asg_lms_id,
                 collect(DISTINCT a.course_lms_id)[0] AS asg_course_lms_id
            RETURN b.id AS id, b.title AS title, b.theme AS theme,
                   b.start AS start, b.end AS end_time,
                   b.duration_min AS duration_min,
                   b.importance AS importance,
                   b.color AS color, b.course_title AS course_title,
                   b.concepts AS concepts, b.source AS source,
                   asg_lms_id, asg_course_lms_id
            ORDER BY b.start
            """,
            {"email": email, "date": date_str},
        )
        for r in result.result_set:
            items.append({
                "type": "study_block",
                "id": r[0],
                "title": r[1] or r[2],
                "theme": r[2],
                "course": r[7],
                "time": _extract_time(r[3]),
                "duration_min": r[4],
                "importance": r[5],
                "concepts": r[6] or [],
                "color": r[8] or "#7c5cff",
                "source": r[9],
                # Click-through targets — let the calendar UI route the
                # student straight to the assignment drilldown so they
                # can chat-RAG against it.
                "assignment_lms_id": r[10],
                "course_lms_id": r[11],
            })

        days_data.append({
            "date": date_str,
            "day_name": day_name,
            "day_label": day_num,
            "is_today": is_today,
            "is_past": is_past,
            "items": items,
        })

    # Undated action items — show as a separate "anytime" list
    undated_actions = []
    result = graph.query(
        """
        MATCH (a:ActionItem {student_email: $email})
        WHERE a.status = 'active' AND (a.due_date IS NULL OR a.due_date = '')
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(a)
        WITH a, collect(et.gmail_id)[0] AS gmail_id
        RETURN DISTINCT a.description AS title, a.priority AS priority, a.type AS atype,
               gmail_id
        ORDER BY CASE a.priority WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END
        LIMIT 10
        """,
        {"email": email},
    )
    for r in result.result_set:
        item = {"type": "action", "title": r[0], "priority": r[1],
                "subtype": r[2], "color": "#E8A838"}
        if r[3]:
            item["gmail_id"] = r[3]
        undated_actions.append(item)

    week_label = f"{days_data[0]['day_label']} — {days_data[6]['day_label']}"
    if offset == 0:
        week_label = "This Week"
    elif offset == 1:
        week_label = "Next Week"
    elif offset == -1:
        week_label = "Last Week"

    return {
        "week_label": week_label,
        "offset": offset,
        "days": days_data,
        "total_items": sum(len(d["items"]) for d in days_data),
        "undated_actions": undated_actions,
    }


@router.get("/calendar/month")
async def get_month(request: Request, year: int = 0, month: int = 0):
    """Get all events/deadlines/actions for a month, merged from all sources."""
    email = get_session_email(request)

    now = datetime.now(timezone.utc)
    if not year:
        year = now.year
    if not month:
        month = now.month

    _, days_in_month = monthrange(year, month)
    start = f"{year}-{month:02d}-01"
    end = f"{year}-{month:02d}-{days_in_month}"

    # Use student-specific graph
    graph = get_student_graph(email)
    days: dict[str, list] = {}

    # 1. Google Calendar events from Neo4j
    result = graph.query(
        """
        MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent)
        WHERE ev.start >= $start AND ev.start <= $end
        RETURN ev.title AS title, ev.start AS start, ev.end AS end_time,
               ev.location AS location, ev.recurring AS recurring
        ORDER BY ev.start
        """,
        {"email": email, "start": start, "end": end + "T23:59:59"},
    )
    for r in result.result_set:
        date_key = _extract_date(r[1])
        if date_key:
            days.setdefault(date_key, []).append({
                "type": "event",
                "title": r[0],
                "time": _extract_time(r[1]),
                "end_time": _extract_time(r[2]),
                "location": r[3],
                "color": "#4A90D9",
                "source": "google_calendar",
            })

    # 2. Deadlines from golden record
    result = graph.query(
        """
        MATCH (d:Deadline {student_email: $email})
        WHERE d.status = 'active' AND d.due_date IS NOT NULL
          AND d.due_date >= $start AND d.due_date <= $end
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(d)
        RETURN d.title AS title, d.due_date AS due_date, d.type AS dtype,
               d.course_code AS course, d.confidence AS confidence,
               et.gmail_id AS gmail_id, et.subject AS email_subject
        ORDER BY d.due_date
        """,
        {"email": email, "start": start, "end": end},
    )
    for r in result.result_set:
        date_key = _extract_date(r[1])
        if date_key:
            item = {
                "type": "deadline",
                "title": r[0],
                "subtype": r[2],
                "course": r[3],
                "color": "#E85D75",
                "source": "golden_record",
                "confidence": r[4],
            }
            if r[5]:
                item["gmail_id"] = r[5]
            if r[6]:
                item["email_subject"] = r[6]
            days.setdefault(date_key, []).append(item)

    # 3. Financial events with due dates
    result = graph.query(
        """
        MATCH (f:FinancialEvent {student_email: $email})
        WHERE f.status = 'active' AND f.due_date IS NOT NULL
          AND f.due_date >= $start AND f.due_date <= $end
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(f)
        RETURN f.title AS title, f.due_date AS due_date, f.type AS ftype,
               f.amount AS amount, f.currency AS currency,
               f.action_required AS action_required,
               et.gmail_id AS gmail_id
        ORDER BY f.due_date
        """,
        {"email": email, "start": start, "end": end},
    )
    for r in result.result_set:
        date_key = _extract_date(r[1])
        if date_key:
            item = {
                "type": "financial",
                "title": r[0],
                "subtype": r[2],
                "amount": r[3],
                "currency": r[4],
                "action_required": r[5],
                "color": "#00b894",
                "source": "golden_record",
            }
            if r[6]:
                item["gmail_id"] = r[6]
            days.setdefault(date_key, []).append(item)

    # 4. Action items with due dates
    result = graph.query(
        """
        MATCH (a:ActionItem {student_email: $email})
        WHERE a.status = 'active' AND a.due_date IS NOT NULL
          AND a.due_date >= $start AND a.due_date <= $end
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(a)
        RETURN a.description AS title, a.due_date AS due_date, a.type AS atype,
               a.priority AS priority, et.gmail_id AS gmail_id
        ORDER BY a.due_date
        """,
        {"email": email, "start": start, "end": end},
    )
    for r in result.result_set:
        date_key = _extract_date(r[1])
        if date_key:
            item = {
                "type": "action",
                "title": r[0],
                "subtype": r[2],
                "priority": r[3],
                "color": "#E8A838",
                "source": "golden_record",
            }
            if r[4]:
                item["gmail_id"] = r[4]
            days.setdefault(date_key, []).append(item)

    return {
        "year": year,
        "month": month,
        "days_in_month": days_in_month,
        "today": now.strftime("%Y-%m-%d"),
        "days": days,
    }


def _extract_date(val) -> str | None:
    """Extract YYYY-MM-DD from various date formats."""
    if not val:
        return None
    s = str(val)
    # Handle ISO datetime
    if "T" in s:
        return s.split("T")[0]
    # Handle plain date
    if len(s) >= 10 and s[4] == "-":
        return s[:10]
    return None


def _extract_time(val) -> str | None:
    """Extract HH:MM from datetime."""
    if not val:
        return None
    s = str(val)
    if "T" in s:
        time_part = s.split("T")[1]
        return time_part[:5]
    return None
