"""Email mining pipeline — orchestrates enrichment for all students.

Flow per cycle:
1. Find unmined emails (mined_at IS NULL)
2. Batch them (15 per LLM call)
3. Send to Claude for entity extraction
4. Write golden record entities to Neo4j
5. Run anomaly + drift detection
6. Generate alerts
7. Mark emails as mined
"""

import logging
import uuid
from datetime import datetime, timezone

from app.neo4j_driver import get_student_graph
from app.mining.enrichment import enrich_email_batch
from app.mining.golden_record import write_enrichment
from app.mining.alert_engine import generate_alerts
from app.mining.detectors import detect_anomalies, detect_drift
from app.schema.migrate import run_migrations
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)

BATCH_SIZE = 15  # emails per LLM call
MINING_VERSION = 1


async def run_mining_for_student(student_email: str) -> dict:
    """Run full mining pipeline for one student. Returns run summary."""
    run_id = str(uuid.uuid4())[:8]
    started = datetime.now(timezone.utc)
    logger.info(f"[mine:{run_id}] Starting mining for {student_email}")

    # Get unmined emails
    graph = get_student_graph(student_email)
    result = graph.query("""
        MATCH (s:Student {email: $email})-[:HAS_EMAIL]->(e:EmailThread)
        WHERE e.mined_at IS NULL
        RETURN e.subject AS subject, e.from_addr AS from_addr,
               e.snippet AS snippet, e.date AS date, e.category AS category,
               e.embedding AS embedding
        ORDER BY e.date DESC
        """, {"email": student_email})
    unmined = rows_to_dicts(result)

    if not unmined:
        logger.info(f"[mine:{run_id}] No unmined emails for {student_email}")
        return {"run_id": run_id, "processed": 0, "entities": 0, "alerts": 0}

    logger.info(f"[mine:{run_id}] Found {len(unmined)} unmined emails")

    # Filter out marketing/social emails — never extract deadlines from promotional content
    SKIP_CATEGORIES = {"marketing", "social"}
    actionable = [e for e in unmined if e.get("category") not in SKIP_CATEGORIES]
    skipped = len(unmined) - len(actionable)
    if skipped:
        logger.info(f"[mine:{run_id}] Skipping {skipped} marketing/social emails")

    # Process in batches
    for batch_start in range(0, len(actionable), BATCH_SIZE):
        batch = actionable[batch_start:batch_start + BATCH_SIZE]
        batch_subjects = [e["subject"] or "" for e in batch]
        batch_dates = [str(e.get("date", "")) for e in batch]
        batch_embeddings = [e["embedding"] for e in batch if e.get("embedding")]

        # LLM enrichment
        enrichment = await enrich_email_batch(batch)

        entity_count = (
            len(enrichment.deadlines) + len(enrichment.schedule_changes) +
            len(enrichment.financial_events) + len(enrichment.grade_updates) +
            len(enrichment.action_items)
        )

        if entity_count > 0:
            # Write to golden record
            counts = write_enrichment(student_email, enrichment, batch_subjects, batch_dates)
            total_entities += sum(counts.values())
            logger.info(f"[mine:{run_id}] Batch {batch_start//BATCH_SIZE + 1}: extracted {counts}")

        # Apply LLM-assigned categories to EmailThread nodes
        if enrichment.categories:
            for idx_str, cat in enrichment.categories.items():
                idx = int(idx_str)
                if 0 <= idx < len(batch):
                    graph.query("""
                        MATCH (e:EmailThread {subject: $subject, student_email: $email})
                        SET e.category = $category
                        """, {"subject": batch[idx].get("subject", ""), "email": student_email, "category": cat})

        # Anomaly detection (lightweight, numpy)
        if batch_embeddings:
            anomalies = detect_anomalies(student_email, batch_embeddings, batch_subjects)
            if anomalies:
                logger.info(f"[mine:{run_id}] {len(anomalies)} anomalies detected")

        # Drift detection
        if batch_embeddings:
            drift_score, is_drifting = detect_drift(student_email, batch_embeddings)
            if is_drifting:
                logger.info(f"[mine:{run_id}] Drift detected: score={drift_score}")

        # Mark batch as mined
        for e in batch:
            graph.query("""
                MATCH (e:EmailThread {subject: $subject, student_email: $email})
                WHERE e.mined_at IS NULL
                SET e.mined_at = datetime(), e.mining_version = $version
                """, {"subject": e["subject"], "email": student_email, "version": MINING_VERSION})

        total_processed += len(batch)

    # Auto-schedule any extracted items that have due dates
    scheduled_count = _auto_schedule_extracted(student_email, started)

    # Generate alerts (now creates summary alerts, not per-item)
    total_alerts = generate_alerts(student_email, {"scheduled_count": scheduled_count})

    # Publish event to agent bus — calendar agent and others can react
    if total_entities > 0:
        from app.mining.agent_bus import publish
        await publish(
            student_email=student_email,
            event_type="items_extracted",
            source_agent="email_agent",
            payload={
                "entity_count": total_entities,
                "scheduled_count": scheduled_count,
                "run_id": run_id,
            },
            target_agents=["calendar_agent", "study_coach"],
        )

    # Record mining run
    completed = datetime.now(timezone.utc)
    duration = (completed - started).total_seconds()

    graph.query("""
        CREATE (m:MiningRun {
            id: $id,
            student_email: $email,
            started_at: datetime($started),
            completed_at: datetime($completed),
            status: 'completed',
            emails_processed: $processed,
            entities_extracted: $entities,
            alerts_generated: $alerts,
            mining_version: $version,
            duration_seconds: $duration
        })
        """, {"id": run_id, "email": student_email, "started": started.isoformat(), "completed": completed.isoformat(), "processed": total_processed, "entities": total_entities, "alerts": total_alerts, "version": MINING_VERSION, "duration": duration})

    logger.info(
        f"[mine:{run_id}] Complete: {total_processed} emails, "
        f"{total_entities} entities, {total_alerts} alerts, {duration:.1f}s"
    )

    return {
        "run_id": run_id,
        "processed": total_processed,
        "entities": total_entities,
        "alerts": total_alerts,
        "duration": duration,
    }


async def _auto_schedule_extracted(student_email: str, since: datetime) -> int:
    """Mark all freshly-extracted dated items as scheduled.

    Anything created in this mining run with a due_date is automatically
    'scheduled' — no manual action needed. The student's calendar will show it.
    Returns count of items scheduled.
    """
    graph = get_student_graph(student_email)
    cutoff = since.isoformat()
    scheduled = 0

    # Deadlines with due_date — mark as auto-scheduled
    result = graph.query("""
        MATCH (d:Deadline {student_email: $email})
        WHERE d.created_at >= datetime($cutoff)
          AND d.due_date IS NOT NULL AND d.due_date <> ''
          AND d.status = 'active'
          AND d.scheduled IS NULL
        SET d.scheduled = true, d.scheduled_at = datetime()
        RETURN count(d) AS cnt
        """, {"email": student_email, "cutoff": cutoff})
    scheduled += first_dict(result)["cnt"]

    result = graph.query("""
        MATCH (a:ActionItem {student_email: $email})
        WHERE a.created_at >= datetime($cutoff)
          AND a.due_date IS NOT NULL AND a.due_date <> ''
          AND a.status = 'active'
          AND a.scheduled IS NULL
        SET a.scheduled = true, a.scheduled_at = datetime()
        RETURN count(a) AS cnt
        """, {"email": student_email, "cutoff": cutoff})
    scheduled += first_dict(result)["cnt"]

    result = graph.query("""
        MATCH (f:FinancialEvent {student_email: $email})
        WHERE f.created_at >= datetime($cutoff)
          AND f.due_date IS NOT NULL AND f.due_date <> ''
          AND f.status = 'active'
          AND f.scheduled IS NULL
        SET f.scheduled = true, f.scheduled_at = datetime()
        RETURN count(f) AS cnt
        """, {"email": student_email, "cutoff": cutoff})
    scheduled += first_dict(result)["cnt"]

    if scheduled > 0:
        logger.info(f"Auto-scheduled {scheduled} items for {student_email}")
    return scheduled


async def run_mining_all_students():
    """Run mining for all students with synced emails."""
    # Ensure schema
    await run_migrations()

    # Get all students with refresh tokens
    from app.mongo_driver import get_students_collection
    students = get_students_collection()
    cursor = students.find({'refresh_token': {'$ne': None}}, {'email': 1})
    emails = [doc['email'] async for doc in cursor]

    for email in emails:
        try:
            await run_mining_for_student(email)
        except Exception:
            logger.exception(f"Mining failed for {email}")