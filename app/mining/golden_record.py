"""Write enriched entities to Neo4j golden record. Handles dedup + versioning."""

import logging
from datetime import datetime, timezone

from app.neo4j_driver import get_student_graph
from app.schema.models import (
    Deadline, ScheduleChange, FinancialEvent, GradeUpdate, ActionItem,
    EmailEnrichmentResult, EntityStatus,
)
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)



def write_enrichment(
    student_email: str,
    result: EmailEnrichmentResult,
    email_subjects: list[str],
    email_dates: list[str],
) -> dict:
    """Write enrichment results to Neo4j. Returns counts of entities written."""
    graph = get_student_graph(student_email)
    now = datetime.now(timezone.utc).isoformat()
    counts = {"deadlines": 0, "schedule_changes": 0, "financial_events": 0, "grade_updates": 0, "action_items": 0}

    # Deadlines
    for i, d in enumerate(result.deadlines):
        eid = d.entity_id(student_email)
        source_idxs = result.source_indices.get("deadlines", [])
        source_subject = email_subjects[source_idxs[i]] if i < len(source_idxs) and source_idxs[i] < len(email_subjects) else None

        written = _upsert_entity(
            graph, "Deadline", eid, student_email, now,
            {
                "title": d.title, "due_date": d.due_date, "course_code": d.course_code,
                "type": d.type.value, "confidence": d.confidence,
            },
            source_subject=source_subject,
            change_fields=["due_date"],
        )
        if written:
            counts["deadlines"] += 1

    # Schedule changes
    for i, s in enumerate(result.schedule_changes):
        eid = s.entity_id(student_email)
        source_idxs = result.source_indices.get("schedule_changes", [])
        source_subject = email_subjects[source_idxs[i]] if i < len(source_idxs) and source_idxs[i] < len(email_subjects) else None

        written = _upsert_entity(
            graph, "ScheduleChange", eid, student_email, now,
            {
                "description": s.description, "change_type": s.change_type.value,
                "old_value": s.old_value, "new_value": s.new_value,
                "effective_date": s.effective_date, "course_code": s.course_code,
                "confidence": s.confidence,
            },
            source_subject=source_subject,
        )
        if written:
            counts["schedule_changes"] += 1

    # Financial events
    for i, f in enumerate(result.financial_events):
        eid = f.entity_id(student_email)
        source_idxs = result.source_indices.get("financial_events", [])
        source_subject = email_subjects[source_idxs[i]] if i < len(source_idxs) and source_idxs[i] < len(email_subjects) else None

        written = _upsert_entity(
            graph, "FinancialEvent", eid, student_email, now,
            {
                "title": f.title, "type": f.type.value, "amount": f.amount,
                "currency": f.currency, "due_date": f.due_date,
                "action_required": f.action_required, "confidence": f.confidence,
            },
            source_subject=source_subject,
            change_fields=["amount", "due_date"],
        )
        if written:
            counts["financial_events"] += 1

    # Grade updates
    for i, g in enumerate(result.grade_updates):
        eid = g.entity_id(student_email)
        source_idxs = result.source_indices.get("grade_updates", [])
        source_subject = email_subjects[source_idxs[i]] if i < len(source_idxs) and source_idxs[i] < len(email_subjects) else None

        written = _upsert_entity(
            graph, "GradeUpdate", eid, student_email, now,
            {
                "course_code": g.course_code, "assessment": g.assessment,
                "result": g.result, "score": g.score, "date": g.date,
                "confidence": g.confidence,
            },
            source_subject=source_subject,
        )
        if written:
            counts["grade_updates"] += 1

    # Action items
    for i, a in enumerate(result.action_items):
        eid = a.entity_id(student_email)
        source_idxs = result.source_indices.get("action_items", [])
        source_subject = email_subjects[source_idxs[i]] if i < len(source_idxs) and source_idxs[i] < len(email_subjects) else None

        written = _upsert_entity(
            graph, "ActionItem", eid, student_email, now,
            {
                "description": a.description, "type": a.type.value,
                "priority": a.priority.value, "due_date": a.due_date,
                "completed": False, "confidence": a.confidence,
            },
            source_subject=source_subject,
        )
        if written:
            counts["action_items"] += 1

    return counts



def _upsert_entity(
    graph, label: str, entity_id: str, student_email: str, now: str,
    props: dict, source_subject: str | None = None, change_fields: list[str] | None = None,
) -> bool:
    """Create or update an entity. Returns True if new entity was created.

    If entity exists with same ID and a change_field differs, creates a new version
    and links with [:SUPERSEDES].
    """
    # Check if exists
    result = graph.query(
        f"MATCH (e:{label} {{id: $id}}) RETURN e",
        {"id": entity_id},
    )
    existing = first_dict(result)

    if existing:
        # Check for changes worth versioning
        if change_fields:
            old = node_props(existing[0])
            changed = [f for f in change_fields if props.get(f) and props[f] != old.get(f)]
            if changed:
                # Create new version with a modified ID
                new_id = entity_id + "_v" + now.replace(":", "").replace("-", "")[:12]
                props_set = ", ".join(f"e.{k} = ${k}" for k in props if props[k] is not None)
                graph.query(
                    f"""
                    CREATE (e:{label} {{id: $new_id}})
                    SET e.student_email = $student_email,
                        e.status = 'active',
                        e.created_at = datetime($now),
                        {props_set}
                    WITH e
                    MATCH (old:{label} {{id: $old_id}})
                    SET old.status = 'superseded'
                    CREATE (e)-[:SUPERSEDES {{changed_fields: $changed, detected_at: datetime($now)}}]->(old)
                    """,
                    {
                        "new_id": new_id, "old_id": entity_id, "student_email": student_email,
                        "now": now, "changed": changed, **{k: v for k, v in props.items() if v is not None}
                    },
                )
                logger.info(f"Versioned {label} {entity_id}: changed {changed}")
                return True
        return False  # Already exists, no changes

    # Create new and link to Student node
    rel_map = {
        "Deadline": "HAS_DEADLINE",
        "ActionItem": "HAS_ACTION",
        "FinancialEvent": "HAS_FINANCIAL",
        "GradeUpdate": "HAS_GRADE",
        "ScheduleChange": "HAS_SCHEDULE_CHANGE",
    }
    student_rel = rel_map.get(label, "HAS_ENTITY")

    props_set = ", ".join(f"e.{k} = ${k}" for k in props if props[k] is not None)
    graph.query(
        f"""
        MATCH (s:Student {{email: $student_email}})
        CREATE (e:{label} {{id: $id}})
        SET e.student_email = $student_email,
            e.status = 'active',
            e.created_at = datetime($now),
            {props_set}
        CREATE (s)-[:{student_rel}]->(e)
        """,
        {
            "id": entity_id, "student_email": student_email, "now": now,
            **{k: v for k, v in props.items() if v is not None}
        },
    )

    # Link to source email if we know which one
    if source_subject:
        graph.query(
            f"""
            MATCH (e:{label} {{id: $id}})
            MATCH (et:EmailThread {{subject: $subject, student_email: $student_email}})
            MERGE (et)-[:EXTRACTED]->(e)
            """,
            {
                "id": entity_id, "subject": source_subject, "student_email": student_email
            },
        )

    return True
