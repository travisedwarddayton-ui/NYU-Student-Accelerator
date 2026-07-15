"""Semantic study-calendar auto-populator.

Reads :LMSAssignment nodes (with their MENTIONS-linked :LMSConcept nodes
and parent :LMSCourse), scores each by importance, picks a prep date
proportional to the score, clusters assignments that share concepts
within a sliding 5-day window, and writes :StudyBlock nodes the calendar
view renders alongside :CalendarEvent and :Deadline.

Importance score (0..1):
  0.50 × points / max_points_in_window
  0.30 × due-date proximity (1 - days_until/14, clamped)
  0.20 × concept centrality (own concepts ∩ all concepts in window / 10)

Block scheduling:
  prep_days = round(importance × 5) — at least 1
  block_date = due_date - prep_days
  duration_min = clamp(round(points / 25) × 30, 30, 120)
  start_time = round-robin {09:00, 14:00, 19:00} per day to spread load

Cluster merging:
  If two assignments share ≥1 concept AND blocks fall within 5 days:
  → merge into a single block themed by their dominant shared concept,
  duration = max(individual durations).

Idempotent: deletes :StudyBlock nodes flagged source='auto' for the
student before recreating them.  Manual edits (source='manual') are
preserved.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)

LOOKAHEAD_DAYS = 30
CLUSTER_WINDOW_DAYS = 5
MAX_PREP_DAYS = 5
SLOT_HOURS = (9, 14, 19)


# ---------------------------------------------------------------------------
# Read-side — pull every assignment with concepts in one query
# ---------------------------------------------------------------------------

def _fetch_assignments(student_email: str, lookahead_days: int) -> list[dict]:
    today = date.today()
    horizon = (today + timedelta(days=lookahead_days)).isoformat()
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (course:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        WHERE a.due_date IS NOT NULL
          AND a.due_date >= $today
          AND a.due_date <= $horizon
        OPTIONAL MATCH (a)-[:MENTIONS]->(k:LMSConcept)
        WITH course, a, collect(DISTINCT k.name) AS concept_names
        RETURN a.lms_id AS lms_id, a.title AS title,
               a.due_date AS due_date, a.points AS points,
               a.html_url AS html_url, a.summary AS summary,
               a.material_kind AS kind,
               course.lms_id AS course_lms_id, course.title AS course_title,
               course.color AS course_color,
               concept_names
        ORDER BY a.due_date ASC
        """, {"email": student_email, "today": today.isoformat(), "horizon": horizon})
    return rows_to_dicts(result)


# ---------------------------------------------------------------------------
# Scoring + clustering
# ---------------------------------------------------------------------------

def _parse_due(due_str: str) -> date | None:
    if not due_str:
        return None
    try:
        # Canvas dates come like "2026-05-05T03:59:59Z"
        return datetime.fromisoformat(due_str.replace("Z", "+00:00")).date()
    except Exception:
        try:
            return date.fromisoformat(due_str[:10])
        except Exception:
            return None


def _compute_importance(asg: dict, max_points: float, today: date) -> float:
    points = float(asg.get("points") or 0)
    points_score = (points / max_points) if max_points > 0 else 0.0

    due = _parse_due(asg.get("due_date") or "")
    if due is None:
        proximity_score = 0.0
    else:
        days_until = max(0, (due - today).days)
        proximity_score = max(0.0, 1.0 - days_until / 14.0)

    concept_count = len(asg.get("concept_names") or [])
    centrality_score = min(1.0, concept_count / 10.0)

    return 0.50 * points_score + 0.30 * proximity_score + 0.20 * centrality_score


def _build_block(asg: dict, importance: float, today: date) -> dict | None:
    due = _parse_due(asg.get("due_date") or "")
    if due is None or due < today:
        return None
    prep_days = max(1, round(importance * MAX_PREP_DAYS))
    block_date = max(today, due - timedelta(days=prep_days))

    points = float(asg.get("points") or 0)
    duration = int(min(120, max(30, round(points / 25) * 30 or 30)))

    concepts = asg.get("concept_names") or []
    theme = (concepts[0] if concepts else asg.get("course_title") or "Study").strip()

    return {
        "id": str(uuid.uuid4()),
        "assignment_lms_ids": [asg["lms_id"]],
        "course_lms_id": asg["course_lms_id"],
        "course_title": asg["course_title"],
        "course_color": asg.get("course_color") or "#7c5cff",
        "title": (asg.get("title") or "")[:120],
        "theme": theme,
        "concepts": concepts[:10],
        "block_date": block_date,           # date, not datetime
        "due_date": due,
        "duration_min": duration,
        "importance": round(importance, 3),
        "html_urls": [asg["html_url"]] if asg.get("html_url") else [],
        "summaries": [asg["summary"]] if asg.get("summary") else [],
    }


def _cluster_blocks(blocks: list[dict]) -> list[dict]:
    """Merge blocks that share a concept AND are due within
    CLUSTER_WINDOW_DAYS of each other.  Greedy single-pass."""
    if not blocks:
        return blocks
    # Sort by block_date so adjacency checks are local.
    blocks = sorted(blocks, key=lambda b: b["block_date"])
    out: list[dict] = []
    i = 0
    while i < len(blocks):
        head = blocks[i]
        head_concepts = {c.lower() for c in head["concepts"]}
        j = i + 1
        merged_into_head = False
        while j < len(blocks):
            cand = blocks[j]
            day_gap = abs((cand["block_date"] - head["block_date"]).days)
            if day_gap > CLUSTER_WINDOW_DAYS:
                j += 1
                continue
            cand_concepts = {c.lower() for c in cand["concepts"]}
            shared = head_concepts & cand_concepts
            if shared:
                # Merge cand into head
                head["assignment_lms_ids"].extend(cand["assignment_lms_ids"])
                head["html_urls"].extend(cand["html_urls"])
                head["summaries"].extend(cand["summaries"])
                head["concepts"] = list(head_concepts | cand_concepts)[:10]
                head["duration_min"] = min(120, head["duration_min"] + 30)
                head["importance"] = round(max(head["importance"], cand["importance"]) + 0.05, 3)
                head["theme"] = next(iter(shared)).title()
                head["title"] = f"Study cluster: {head['theme']}"
                blocks.pop(j)
                merged_into_head = True
                continue
            j += 1
        out.append(head)
        i += 1
    return out


def _assign_slots(blocks: list[dict]) -> list[dict]:
    """Spread blocks across the day so we don't stack 4 sessions at 09:00.
    Per (date), iterate slots 09/14/19/22; bump to next day if all taken."""
    by_day: dict[date, list[dict]] = defaultdict(list)
    for b in blocks:
        by_day[b["block_date"]].append(b)
    scheduled: list[dict] = []
    for day, day_blocks in sorted(by_day.items()):
        # Sort by importance so most-important gets the morning slot.
        day_blocks.sort(key=lambda b: -b["importance"])
        for idx, b in enumerate(day_blocks):
            slot_hour = SLOT_HOURS[idx] if idx < len(SLOT_HOURS) else SLOT_HOURS[-1]
            start = datetime.combine(b["block_date"], datetime.min.time(),
                                     tzinfo=timezone.utc).replace(hour=slot_hour)
            b["start"] = start.isoformat()
            b["end"] = (start + timedelta(minutes=b["duration_min"])).isoformat()
            scheduled.append(b)
    return scheduled


# ---------------------------------------------------------------------------
# Write-side — replace auto-generated blocks for the student
# ---------------------------------------------------------------------------

def _replace_auto_blocks(student_email: str, blocks: list[dict]) -> int:
    graph = get_student_graph(student_email)
    now_iso = datetime.now(timezone.utc).isoformat()
    # Wipe prior auto-generated blocks (preserves manual ones).
    graph.query("""
        MATCH (b:StudyBlock {student_email: $email, source: 'auto'})
        DETACH DELETE b
        """, {"email": student_email})
    for b in blocks:
        graph.query("""
            MERGE (st:Student {email: $email})
            CREATE (b:StudyBlock {
                id: $id, student_email: $email, source: 'auto',
                kind: $kind,
                course_lms_id: $course_lms_id,
                course_title: $course_title, color: $color,
                title: $title, theme: $theme,
                concepts: $concepts,
                assignment_lms_ids: $assignment_lms_ids,
                summaries: $summaries,
                html_urls: $html_urls,
                block_date: $block_date,
                due_date: $due_date,
                start: $start, end: $end,
                duration_min: $duration_min,
                importance: $importance,
                created_at: $now
            })
            CREATE (st)-[:HAS_STUDY_BLOCK]->(b)
            WITH b
            UNWIND $assignment_lms_ids AS aid
            MATCH (a:LMSAssignment {student_email: $email, lms_id: aid})
            MERGE (b)-[:PREPS_FOR]->(a)
            """, {"email": student_email, "id": b["id"], "kind": b.get("kind", "prep"), "course_lms_id": b["course_lms_id"], "course_title": b["course_title"], "color": b["course_color"], "title": b["title"], "theme": b["theme"], "concepts": b["concepts"], "assignment_lms_ids": b["assignment_lms_ids"], "summaries": b["summaries"], "html_urls": b["html_urls"], "block_date": b["block_date"].isoformat(), "due_date": b["due_date"].isoformat(), "start": b["start"], "end": b["end"], "duration_min": b["duration_min"], "importance": b["importance"], "now": now_iso})
    return len(blocks)


# ---------------------------------------------------------------------------
# Top-level
# ---------------------------------------------------------------------------

def _fetch_weak_concepts(student_email: str, threshold: float = 80.0,
                         min_assignments: int = 2, min_points: float = 5.0,
                         limit: int = 10) -> list[dict]:
    """Mirror of /api/coach/weaknesses — concepts where the student is
    averaging below `threshold` on past-due graded work.  These are the
    knowledge gaps the scheduler should plant remediation blocks for.
    """
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (a:LMSAssignment {student_email: $email})-[:MENTIONS]->
              (lc:LMSConcept)-[:CANONICALIZES_AS]->(g:Concept {student_email: $email})
        WHERE a.submission_score IS NOT NULL
          AND coalesce(a.points_possible, a.points, 0) >= $min_points
          AND (a.due_date IS NULL OR a.due_date <= toString(date()))
        WITH g, a,
             (toFloat(a.submission_score) / toFloat(coalesce(a.points_possible, a.points))) * 100.0 AS pct
        WITH g,
             count(DISTINCT a)             AS asg_count,
             avg(pct)                       AS avg_pct,
             collect(DISTINCT {
                 lms_id: a.lms_id, title: a.title,
                 course_lms_id: a.course_lms_id,
                 pct: pct
             })[..4]                        AS samples
        WHERE asg_count >= $min_assignments AND avg_pct < $threshold
        OPTIONAL MATCH (a:LMSCourse {student_email: $email, lms_id: head(samples).course_lms_id})
        RETURN g.name AS concept,
               round(avg_pct * 10) / 10.0 AS avg_pct,
               asg_count, samples,
               a.title AS course_title,
               a.color AS course_color,
               a.lms_id AS course_lms_id
        ORDER BY avg_pct ASC, asg_count DESC
        LIMIT $limit
        """, {"email": student_email, "threshold": float(threshold), "min_assignments": int(min_assignments), "min_points": float(min_points), "limit": int(limit)})
    return rows_to_dicts(result)



def _build_remediation_blocks(weak_concepts: list[dict], today: date,
                              existing_concept_dates: set[tuple[str, date]]) -> list[dict]:
    """Spread remediation blocks across the next 14 days, one per weak
    concept, skipping (concept, date) pairs that already have a block.

    Importance scales with the gap: avg_pct=50% → 1.0; avg_pct=79% → ~0.05.
    Lower avg_pct → earlier date.
    """
    blocks: list[dict] = []
    # Sort by gap descending (worst first → scheduled earliest).
    weak_concepts = sorted(weak_concepts, key=lambda w: w.get("avg_pct") or 0)
    horizon_days = 14
    cursor = 1  # start tomorrow

    for w in weak_concepts:
        concept_name = w.get("concept") or ""
        if not concept_name:
            continue
        avg_pct = float(w.get("avg_pct") or 0)
        gap = max(0.0, (80.0 - avg_pct) / 80.0)  # 0..1
        importance = round(min(1.0, max(0.15, gap)), 3)

        # Find the next available cursor that doesn't already host this concept.
        block_date = today + timedelta(days=cursor)
        attempts = 0
        while (concept_name, block_date) in existing_concept_dates and attempts < horizon_days:
            cursor += 1
            block_date = today + timedelta(days=cursor)
            attempts += 1
        if cursor > horizon_days:
            break

        samples = w.get("samples") or []
        # Use the lowest-scored sample as the entry point so clicking the
        # block opens the assignment most worth reviewing.
        anchor = sorted(samples, key=lambda x: x.get("pct") or 100)[0] if samples else {}
        course_color = w.get("course_color") or "#6b7280"
        course_title = w.get("course_title") or "Review"
        course_lms_id = w.get("course_lms_id") or anchor.get("course_lms_id") or ""

        # Duration: 30 min minimum, scale up to 60 for the worst gaps.
        duration_min = 30 + int(round(gap * 30))

        blocks.append({
            "id": f"remediation:{student_email_safe(concept_name)}:{block_date.isoformat()}",
            "course_lms_id": course_lms_id,
            "course_title": course_title,
            "course_color": course_color,
            "title": f"Review: {concept_name}",
            "theme": concept_name,
            "concepts": [concept_name],
            "assignment_lms_ids": [s.get("lms_id") for s in samples if s.get("lms_id")],
            "summaries": [
                f"You averaged {avg_pct:.0f}% across {w.get('asg_count')} assignments touching this. "
                f"Worst: {anchor.get('title','?')} ({anchor.get('pct',0):.0f}%)."
            ],
            "html_urls": [],
            "block_date": block_date,
            "due_date": block_date,
            "duration_min": duration_min,
            "importance": importance,
            "kind": "remediation",
        })
        existing_concept_dates.add((concept_name, block_date))
        cursor += 1
        if cursor > horizon_days:
            break

    return blocks


def student_email_safe(s: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in (s or "").lower())[:40]


def auto_populate(student_email: str,
                  lookahead_days: int = LOOKAHEAD_DAYS) -> dict:
    today = date.today()
    assignments = _fetch_assignments(student_email, lookahead_days)

    raw_blocks: list[dict] = []
    if assignments:
        max_points = max(float(a.get("points") or 0) for a in assignments) or 100.0
        for a in assignments:
            importance = _compute_importance(a, max_points, today)
            block = _build_block(a, importance, today)
            if block:
                raw_blocks.append(block)

    clustered = _cluster_blocks(raw_blocks)

    # Build a set of (concept, date) pairs already covered by assignment-prep
    # blocks so remediation doesn't double up.
    existing_concept_dates: set[tuple[str, date]] = set()
    for b in clustered:
        for c in b.get("concepts") or []:
            existing_concept_dates.add((c, b["block_date"]))

    weak_concepts = _fetch_weak_concepts(student_email)
    remediation = _build_remediation_blocks(weak_concepts, today, existing_concept_dates)

    all_blocks = clustered + remediation
    scheduled = _assign_slots(all_blocks)
    written = _replace_auto_blocks(student_email, scheduled)

    return {
        "created": written,
        "raw_assignments": len(assignments),
        "after_cluster": len(clustered),
        "remediation_blocks": len(remediation),
        "weak_concepts_in_play": len(weak_concepts),
        "lookahead_days": lookahead_days,
        "themes": sorted({b["theme"] for b in scheduled}),
    }


if __name__ == "__main__":
    import sys, json
    email = sys.argv[1] if len(sys.argv) > 1 else "joel.bertram@spartans.ut.edu"
    print(json.dumps(auto_populate(email), indent=2, default=str))
