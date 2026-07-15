"""Nudge engine: knowledge graph → recommendations."""

from app.graph.queries import get_graph_stats


def generate_nudges(email: str) -> list[dict]:
    """Generate nudges from the semantic knowledge graph."""
    nudges = []
    stats = get_graph_stats(email)

    emails_count = int(stats.get("emails") or 0)
    contacts_count = int(stats.get("contacts") or 0)
    events_count = int(stats.get("events") or 0)

    if emails_count > 0:
        nudges.append({
            "type": "info",
            "priority": "normal",
            "title": f"Graph: {emails_count} emails, {contacts_count} contacts, {events_count} events",
            "body": "Try semantic search to explore your data by meaning.",
        })

    return nudges
