"""Build semantic knowledge graph from email + calendar.

Pipeline per email:
1. spaCy extracts entities (people, orgs, dates, money, courses)
2. sentence-transformers creates vector embedding
3. Everything written to FalkorDB as nodes + edges + vectors
"""

import logging

from app.neo4j_driver import get_student_graph, initialize_student_graph
from app.graph.embedder import embed_email, embed_calendar_event, VECTOR_DIMENSIONS
from app.graph.extractor import extract_entities
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props

logger = logging.getLogger(__name__)


# Removed: ensure_vector_indexes()
# Now handled by initialize_student_graph(student_email) in build_graph_from_sync


def build_graph_from_sync(
    student_email: str,
    university_domain: str,
    emails: list[dict],
    calendar_events: list[dict],
):
    """Build semantic knowledge graph from raw data."""
    # Initialize student graph (creates vector indexes if needed)
    initialize_student_graph(student_email)
    
    # Get the student graph instance
    graph = get_student_graph(student_email)

    graph.query("""
        MERGE (u:University {domain: $domain})
        MERGE (s:Student {email: $email})
        MERGE (s)-[:ATTENDS]->(u)
        """, {"domain": university_domain, "email": student_email})

    logger.info(f"Processing {len(emails)} emails...")
    for i, email in enumerate(emails):
        _process_email(graph, student_email, email)
        if (i + 1) % 10 == 0:
            logger.info(f"  {i+1}/{len(emails)} emails processed")

    logger.info(f"Processing {len(calendar_events)} calendar events...")
    for event in calendar_events:
        _process_calendar_event(graph, student_email, event)

    logger.info(f"Graph built for {student_email}")


def _process_email(graph, student_email: str, email: dict):
    """Process one email: extract entities, embed, write to graph."""
    subject = _extract_email_subject(email)
    if not subject:
        return

    from_addr = _extract_email_from(email)
    date = _extract_email_date(email)
    snippet = email.get("snippet", "")
    gmail_id = email.get("id")  # Gmail API message ID for deep linking

    # 1. Entity extraction (spaCy)
    extraction = extract_entities(subject, from_addr, snippet)

    # 2. Embedding (sentence-transformers)
    embedding = embed_email(subject, from_addr, snippet)

    # 3. Write email node with embedding + category
    graph.query("""
        MATCH (s:Student {email: $student_email})
        MERGE (et:EmailThread {subject: $subject, date: $date, student_email: $student_email})
        ON CREATE SET et.from_addr = $from_addr,
                      et.snippet = $snippet,
                      et.embedding = $embedding,
                      et.category = $category,
                      et.gmail_id = $gmail_id
        MERGE (s)-[:HAS_EMAIL]->(et)
        """, {"student_email": student_email, "subject": subject, "date": date, "gmail_id": gmail_id, "from_addr": from_addr, "snippet": snippet, "embedding": embedding, "category": extraction.category})

    # 4. Write contact node — linked to both Student and EmailThread
    if from_addr:
        domain = from_addr.split("@")[-1] if "@" in from_addr else ""
        graph.query("""
            MATCH (s:Student {email: $student_email})
            MERGE (c:Contact {email: $from_addr})
            ON CREATE SET c.domain = $domain
            MERGE (s)-[:HAS_CONTACT]->(c)
            WITH c
            MATCH (et:EmailThread {subject: $subject, date: $date, student_email: $student_email})
            MERGE (c)-[:SENT]->(et)
            """, {"from_addr": from_addr, "domain": domain, "subject": subject, "date": date, "student_email": student_email})

    # 5. Write extracted entity nodes + edges
    for entity in extraction.entities:
        # Create entity node with its type as the label
        props_set = ""
        params = {
            "name": entity.name,
            "subject": subject,
            "date": date,
            "student_email": student_email,
        }

        if entity.properties:
            for k, v in entity.properties.items():
                props_set += f", e.{k} = ${k}"
                params[k] = v

        graph.query(f"""
            MERGE (e:{entity.type} {{name: $name}})
            ON CREATE SET e.created_at = datetime(){props_set}
            WITH e
            MATCH (et:EmailThread {{subject: $subject, date: $date, student_email: $student_email}})
            MERGE (et)-[:MENTIONS]->(e)
            """, {**params})


def _process_calendar_event(graph, student_email: str, event: dict):
    """Process one calendar event: embed and write to graph."""
    title = event.get("subject") or event.get("summary") or ""
    if not title:
        return

    start = _extract_time(event.get("start"))
    end = _extract_time(event.get("end"))
    location = _extract_location(event)
    recurring = bool(event.get("recurrence") or event.get("recurringEventId"))

    embedding = embed_calendar_event(title, location)

    graph.query("""
        MATCH (s:Student {email: $student_email})
        MERGE (ev:CalendarEvent {title: $title, start: $start, student_email: $student_email})
        ON CREATE SET ev.end = $end, ev.location = $location,
                      ev.recurring = $recurring, ev.embedding = $embedding
        MERGE (s)-[:HAS_EVENT]->(ev)
        """, {"student_email": student_email, "title": title, "start": start, "end": end, "location": location, "recurring": recurring, "embedding": embedding})


# --- Helpers ---


def _extract_time(t) -> str | None:
    if isinstance(t, dict):
        return t.get("dateTime") or t.get("date")
    return t


def _extract_location(event: dict) -> str | None:
    loc = event.get("location")
    if isinstance(loc, dict):
        return loc.get("displayName")
    return loc


def _extract_email_subject(email: dict) -> str | None:
    if "subject" in email:
        return email["subject"]
    for header in email.get("payload", {}).get("headers", []):
        if header["name"].lower() == "subject":
            return header["value"]
    return None


def _extract_email_from(email: dict) -> str | None:
    from_field = email.get("from")
    if isinstance(from_field, dict) and "emailAddress" in from_field:
        return from_field["emailAddress"].get("address")
    for header in email.get("payload", {}).get("headers", []):
        if header["name"].lower() == "from":
            raw = header["value"]
            if "<" in raw and ">" in raw:
                return raw.split("<")[1].split(">")[0]
            return raw
    return None


def _extract_email_date(email: dict) -> str | None:
    return email.get("receivedDateTime") or email.get("internalDate")
