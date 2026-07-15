"""Smart Planner Engine — produces an optimized time-blocked schedule.

Algorithm:
1. Collect all active tasks (deadlines, actions, financial) with estimated durations
2. Collect calendar events (blocked time)
3. Define available hours per day (default: 8am-6pm, minus meals)
4. Sort tasks by: urgency score = (priority_weight * deadline_proximity * importance)
5. Greedy fit: place highest-urgency task into earliest available slot
6. Output: list of time blocks per day for the next 7 days
"""

import logging
from datetime import datetime, timezone, timedelta, time as dtime
from dataclasses import dataclass, field

from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)

# Duration estimates by task type (minutes)
DURATION_ESTIMATES = {
    # Deadlines
    "assessment": 360,       # 6 hours (OA/PA study + attempt)
    "enrollment": 30,
    "payment": 15,
    "registration": 20,
    "form": 15,
    # Action items
    "form": 15,
    "survey": 10,
    "document_upload": 15,
    "reply_needed": 10,
    "appointment": 30,
    "registration": 20,
    # Financial
    "tuition": 15,
    "scholarship": 20,
    "refund": 15,
    "financial_aid": 30,
    # Defaults
    "other": 30,
    "default": 30,
}

PRIORITY_WEIGHTS = {
    "critical": 4.0,
    "high": 3.0,
    "normal": 2.0,
    "low": 1.0,
}

# Default available hours
DAY_START = dtime(8, 0)
DAY_END = dtime(18, 0)
LUNCH_START = dtime(12, 0)
LUNCH_END = dtime(13, 0)


@dataclass
class Task:
    title: str
    task_type: str       # deadline, action, financial
    subtype: str         # assessment, form, tuition, etc.
    due_date: str | None
    priority: str
    duration_min: int
    urgency: float = 0.0
    gmail_id: str | None = None
    course: str | None = None


@dataclass
class TimeBlock:
    date: str            # YYYY-MM-DD
    start: str           # HH:MM
    end: str             # HH:MM
    title: str
    task_type: str
    duration_min: int
    color: str
    gmail_id: str | None = None
    course: str | None = None
    is_quick_win: bool = False


@dataclass
class DayPlan:
    date: str
    day_name: str
    is_today: bool
    blocks: list[TimeBlock] = field(default_factory=list)
    free_minutes: int = 0



def generate_plan(student_email: str, days: int = 7) -> dict:
    """Generate optimized time-blocked schedule for the next N days."""
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")

    # 1. Collect all active tasks
    tasks = _collect_tasks(student_email, today)

    # 2. Score urgency
    for t in tasks:
        t.urgency = _score_urgency(t, now)

    # Sort by urgency (highest first)
    tasks.sort(key=lambda t: t.urgency, reverse=True)

    # 3. Collect calendar events (blocked time)
    blocked = _collect_blocked_time(student_email, today, days)

    # 4. Build available slots for each day
    day_plans = []
    for i in range(days):
        d = now + timedelta(days=i)
        date_str = d.strftime("%Y-%m-%d")
        day_name = d.strftime("%A")
        if i == 0:
            day_name = "Today"
        elif i == 1:
            day_name = "Tomorrow"

        slots = _get_available_slots(date_str, blocked.get(date_str, []), now if i == 0 else None)
        day_plans.append(DayPlan(
            date=date_str,
            day_name=day_name,
            is_today=(i == 0),
            free_minutes=sum(s[1] for s in slots),
        ))

    # 5. Greedy scheduling — fit tasks into slots
    remaining_tasks = list(tasks)
    for day in day_plans:
        slots = _get_available_slots(day.date, blocked.get(day.date, []), now if day.is_today else None)

        for slot_start, slot_duration in slots:
            if not remaining_tasks:
                break

            remaining_in_slot = slot_duration
            while remaining_in_slot >= 10 and remaining_tasks:
                # Find best task that fits
                task = None
                task_idx = None
                for idx, t in enumerate(remaining_tasks):
                    if t.duration_min <= remaining_in_slot:
                        task = t
                        task_idx = idx
                        break

                if task is None:
                    # No task fits — try splitting the highest priority task
                    if remaining_tasks[0].duration_min > remaining_in_slot >= 30:
                        task = remaining_tasks[0]
                        # Create a partial block
                        block = TimeBlock(
                            date=day.date,
                            start=slot_start,
                            end=_add_minutes(slot_start, remaining_in_slot),
                            title=f"{task.title} (part 1)",
                            task_type=task.task_type,
                            duration_min=remaining_in_slot,
                            color=_type_color(task.task_type),
                            gmail_id=task.gmail_id,
                            course=task.course,
                        )
                        day.blocks.append(block)
                        task.duration_min -= remaining_in_slot
                        remaining_in_slot = 0
                    else:
                        break
                    continue

                # Place the task
                is_quick = task.duration_min <= 20
                block = TimeBlock(
                    date=day.date,
                    start=slot_start,
                    end=_add_minutes(slot_start, task.duration_min),
                    title=task.title,
                    task_type=task.task_type,
                    duration_min=task.duration_min,
                    color=_type_color(task.task_type),
                    gmail_id=task.gmail_id,
                    course=task.course,
                    is_quick_win=is_quick,
                )
                day.blocks.append(block)

                slot_start = block.end
                remaining_in_slot -= task.duration_min
                remaining_tasks.pop(task_idx)

        # Calculate actual free time
        used = sum(b.duration_min for b in day.blocks)
        total_available = sum(s[1] for s in _get_available_slots(day.date, blocked.get(day.date, []), now if day.is_today else None))
        day.free_minutes = total_available - used

    # 6. Build response
    unscheduled = [{"title": t.title, "type": t.task_type, "duration_min": t.duration_min, "urgency": round(t.urgency, 1)} for t in remaining_tasks]

    return {
        "generated_at": now.isoformat(),
        "days": [
            {
                "date": d.date,
                "day_name": d.day_name,
                "is_today": d.is_today,
                "blocks": [
                    {
                        "start": b.start,
                        "end": b.end,
                        "title": b.title,
                        "type": b.task_type,
                        "duration_min": b.duration_min,
                        "color": b.color,
                        "gmail_id": b.gmail_id,
                        "course": b.course,
                        "is_quick_win": b.is_quick_win,
                    }
                    for b in d.blocks
                ],
                "free_minutes": d.free_minutes,
                "block_count": len(d.blocks),
            }
            for d in day_plans
        ],
        "total_tasks": len(tasks),
        "scheduled": len(tasks) - len(remaining_tasks),
        "unscheduled": unscheduled,
    }



def _collect_tasks(email: str, today: str) -> list[Task]:
    """Get all active tasks from the golden record."""
    tasks = []
    seen = set()

    # Deadlines
    graph = get_student_graph(email)
    for r in graph.query("""
        MATCH (d:Deadline {student_email: $email}) WHERE d.status = 'active'
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(d)
        WITH d, collect(et.gmail_id)[0] AS gid
        RETURN DISTINCT d.title AS title, d.due_date AS due, d.type AS subtype,
               d.course_code AS course, gid
        """, {"email": email}).result_set:
        t = r[0]
        if t in seen: continue
        seen.add(t)
        subtype = r[3] or "other"
        tasks.append(Task(
            title=t, task_type="deadline", subtype=subtype,
            due_date=r[1], priority="high",
            duration_min=DURATION_ESTIMATES.get(subtype, 30),
            gmail_id=r[4] if r[4] else None,
            course=r[2],
        ))

    # Action items
    for r in graph.query("""
        MATCH (a:ActionItem {student_email: $email}) WHERE a.status = 'active'
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(a)
        WITH a, collect(et.gmail_id)[0] AS gid
        RETURN DISTINCT a.description AS title, a.due_date AS due, a.type AS subtype,
               a.priority AS priority, gid
        """, {"email": email}).result_set:
        t = r[0]
        if t in seen: continue
        seen.add(t)
        subtype = r[2] or "other"
        tasks.append(Task(
            title=t, task_type="action", subtype=subtype,
            due_date=r[1], priority=r[3] or "normal",
            duration_min=DURATION_ESTIMATES.get(subtype, 30),
            gmail_id=r[4] if r[4] else None,
        ))

    # Financial events needing action
    for r in graph.query("""
        MATCH (f:FinancialEvent {student_email: $email})
        WHERE f.status = 'active' AND f.action_required = true
        OPTIONAL MATCH (et:EmailThread)-[:EXTRACTED]->(f)
        WITH f, collect(et.gmail_id)[0] AS gid
        RETURN DISTINCT f.title AS title, f.due_date AS due, f.type AS subtype, gid
        """, {"email": email}).result_set:
        t = r[0]
        if t in seen: continue
        seen.add(t)
        subtype = r[2] or "other"
        tasks.append(Task(
            title=t, task_type="financial", subtype=subtype,
            due_date=r[1], priority="high",
            duration_min=DURATION_ESTIMATES.get(subtype, 15),
            gmail_id=r[3] if r[3] else None,
        ))

    return tasks



def _score_urgency(task: Task, now: datetime) -> float:
    """Score urgency: higher = do sooner. Combines priority, deadline proximity, and quick-win bonus."""
    score = PRIORITY_WEIGHTS.get(task.priority, 2.0)

    if task.due_date:
        try:
            due = datetime.strptime(str(task.due_date)[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            days_until = (due - now).days

            if days_until < 0:
                score *= 3.0  # Overdue — very urgent
            elif days_until == 0:
                score *= 2.5  # Due today
            elif days_until <= 3:
                score *= 2.0  # Due soon
            elif days_until <= 7:
                score *= 1.5
            # else: no boost
        except (ValueError, TypeError):
            pass

    # Quick win bonus — short tasks get slight priority bump
    if task.duration_min <= 15:
        score *= 1.3

    return score



def _collect_blocked_time(email: str, today: str, days: int) -> dict[str, list]:
    """Get calendar events that block time slots."""
    end_date = (datetime.strptime(today, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")
    blocked = {}

    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent)
        WHERE ev.start >= $start AND ev.start <= $end
        RETURN ev.title AS title, ev.start AS start, ev.end AS end_time
        """, {"email": email, "start": today, "end": end_date + "T23:59:59"})
    for r in result.result_set:
        start = str(r[1])
        date_key = start[:10] if "T" in start else start
        if date_key not in blocked:
            blocked[date_key] = []
        blocked[date_key].append({
            "title": r[0],
            "start": start[11:16] if "T" in start else "09:00",
            "end": str(r[2])[11:16] if r[2] and "T" in str(r[2]) else "10:00",
        })

    return blocked



def _get_available_slots(date_str: str, blocked_events: list, now: datetime | None = None) -> list[tuple[str, int]]:
    """Get available time slots for a day. Returns [(start_time, duration_minutes), ...]."""
    # Build list of blocked intervals
    blocked = []
    # Lunch
    blocked.append(("12:00", "13:00"))
    # Calendar events
    for ev in blocked_events:
        blocked.append((ev["start"], ev["end"]))

    # If today, block everything before current time
    if now:
        current_time = now.strftime("%H:%M")
        if current_time > "08:00":
            blocked.append(("08:00", current_time))

    # Sort blocked intervals
    blocked.sort()

    # Generate available slots between DAY_START and DAY_END
    slots = []
    cursor = "08:00"
    end = "18:00"

    for b_start, b_end in blocked:
        if b_start > cursor and b_start < end:
            duration = _minutes_between(cursor, b_start)
            if duration >= 10:
                slots.append((cursor, duration))
        if b_end > cursor:
            cursor = b_end

    # Final slot after last block
    if cursor < end:
        duration = _minutes_between(cursor, end)
        if duration >= 10:
            slots.append((cursor, duration))

    return slots



def _minutes_between(t1: str, t2: str) -> int:
    h1, m1 = map(int, t1.split(":"))
    h2, m2 = map(int, t2.split(":"))
    return (h2 * 60 + m2) - (h1 * 60 + m1)



def _add_minutes(time_str: str, minutes: int) -> str:
    h, m = map(int, time_str.split(":"))
    total = h * 60 + m + minutes
    return f"{total // 60:02d}:{total % 60:02d}"



def _type_color(task_type: str) -> str:
    return {"deadline": "#E85D75", "action": "#E8A838", "financial": "#00b894", "event": "#4A90D9"}.get(task_type, "#888")
