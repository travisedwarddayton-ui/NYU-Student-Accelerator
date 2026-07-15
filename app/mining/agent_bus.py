"""Agent Message Bus — lightweight pub/sub stored in Neo4j as AgentEvent nodes."""

import json
import logging
import uuid
from datetime import datetime, timezone, timedelta

from app.neo4j_driver import get_student_graph
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)


async def publish(student_email: str, event_type: str, source_agent: str,
                  payload: dict, target_agents: list[str] | None = None) -> str:
    event_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    graph = get_student_graph(student_email)
    graph.query("""
        CREATE (ae:AgentEvent {
            id: $id,
            student_email: $email,
            event_type: $event_type,
            source_agent: $source_agent,
            target_agents: $target_agents,
            payload_json: $payload_json,
            created_at: $now,
            consumed_by: [],
            status: 'pending'
        })
        """, {"id": event_id, "email": student_email, "event_type": event_type, "source_agent": source_agent, "target_agents": target_agents or [], "payload_json": json.dumps(payload), "now": now})
    logger.info(f"[bus] {source_agent} → {event_type} (event {event_id[:8]})")
    return event_id


async def consume(student_email: str, agent_name: str,
                  event_type: str | None = None, limit: int = 50) -> list[dict]:
    graph = get_student_graph(student_email)
    where = (
        "ae.student_email = $email "
        "AND NOT $agent_name IN ae.consumed_by "
        "AND (size(ae.target_agents) = 0 OR $agent_name IN ae.target_agents)"
    )
    params: dict = {"email": student_email, "agent_name": agent_name, "limit": limit}
    if event_type:
        where += " AND ae.event_type = $event_type"
        params["event_type"] = event_type

    result = graph.query(f"""
        MATCH (ae:AgentEvent)
        WHERE {where}
        RETURN ae.id AS id, ae.event_type AS event_type,
               ae.source_agent AS source_agent,
               ae.target_agents AS target_agents,
               ae.payload_json AS payload_json,
               ae.created_at AS created_at,
               ae.consumed_by AS consumed_by,
               ae.status AS status
        ORDER BY ae.created_at ASC LIMIT $limit
        """, {**params})
    events = []
    ids = []
    for row in result.result_set:
        ev = {}
        for i, col in enumerate(result.header):
            if col[1] == "payload_json":
                ev["payload"] = json.loads(row[i])
            else:
                ev[col[1]] = row[i]
        events.append(ev)
        ids.append(ev["id"])

    if ids:
        graph.query("MATCH (ae:AgentEvent) WHERE ae.id IN $ids SET ae.consumed_by = ae.consumed_by + [$agent_name]", {"ids": ids, "agent_name": agent_name})

    return events


async def prune_old_events(days: int = 7):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    graph = get_student_graph("system")  # Use system graph for pruning
    result = graph.query("MATCH (ae:AgentEvent) WHERE ae.created_at < $cutoff DETACH DELETE ae RETURN count(*) AS deleted", {"cutoff": cutoff})
    r = first_dict(result)
    deleted = r[0] if r else 0
    if deleted > 0:
        logger.info(f"[bus] pruned {deleted} old events")
