"""Cypher queries for the semantic knowledge graph.

Uses FalkorDB vector indexes for semantic similarity search.
"""

from app.neo4j_driver import get_student_graph
from app.graph.embedder import embed_text
from app.falkordb_helpers import rows_to_dicts, first_dict, node_props


def semantic_search(email: str, query: str, limit: int = 10) -> list[dict]:
    """Search emails by meaning using vector similarity."""
    query_embedding = embed_text(query)
    graph = get_student_graph(email)
    result = graph.query("""
        CALL db.idx.vector.queryNodes('EmailThread', 'embedding', $limit, $embedding)
        YIELD node, score
        WHERE node.student_email = $email
        RETURN node.subject AS subject, node.from_addr AS from_addr,
               node.snippet AS snippet, node.date AS date, score
        ORDER BY score DESC
        """, {"email": email, "embedding": query_embedding, "limit": limit})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]


def find_similar_emails(email: str, subject: str, limit: int = 5) -> list[dict]:
    """Find emails semantically similar to a given email."""
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (et:EmailThread {subject: $subject, student_email: $email})
        WHERE et.embedding IS NOT NULL
        CALL db.idx.vector.queryNodes('EmailThread', 'embedding', $limit + 1, et.embedding)
        YIELD node, score
        WHERE node <> et AND node.student_email = $email
        RETURN node.subject AS subject, node.from_addr AS from_addr,
               node.snippet AS snippet, score
        ORDER BY score DESC
        LIMIT $limit
        """, {"email": email, "subject": subject, "limit": limit})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]


def get_student_dag(email: str) -> dict:
    """Get the full knowledge graph for a student."""
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (s:Student {email: $email})-[r1]->(n)
        OPTIONAL MATCH (n)<-[r2]-(m)
        WHERE m <> s
        WITH collect(DISTINCT {
                id: elementId(n),
                labels: labels(n),
                props: {
                    subject: n.subject, title: n.title, name: n.name,
                    email: n.email, domain: n.domain, from_addr: n.from_addr,
                    snippet: n.snippet, start: n.start, location: n.location
                }
            }) AS nodes1,
            collect(DISTINCT {
                id: elementId(m),
                labels: labels(m),
                props: {name: m.name, email: m.email, domain: m.domain}
            }) AS nodes2,
            collect(DISTINCT {
                type: type(r1),
                source: elementId(startNode(r1)),
                target: elementId(endNode(r1))
            }) AS edges1,
            collect(DISTINCT {
                type: type(r2),
                source: elementId(startNode(r2)),
                target: elementId(endNode(r2))
            }) AS edges2
        RETURN nodes1 + nodes2 AS nodes, edges1 + edges2 AS edges
        """, {"email": email})
    record = first_dict(result)
    if not record:
        return {"nodes": [], "edges": []}
    return {
        "nodes": [n for n in record[0] if n["id"] is not None],
        "edges": [e for e in record[1] if e.get("source") is not None],
    }


def get_graph_stats(email: str) -> dict:
    """Get summary stats of the knowledge graph."""
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (s:Student {email: $email})
        OPTIONAL MATCH (s)-[:HAS_EMAIL]->(et:EmailThread)
        OPTIONAL MATCH (s)-[:HAS_EVENT]->(ev:CalendarEvent)
        OPTIONAL MATCH (c:Contact)-[:SENT]->(et)
        WITH count(DISTINCT et) AS emails,
             count(DISTINCT ev) AS events,
             count(DISTINCT c) AS contacts
        RETURN emails, events, contacts
        """, {"email": email})
    # first_dict already returns a {header: value} dict; the old code was
    # zipping headers against the dict (which iterates its keys), producing
    # {emails: "emails", events: "events", contacts: "contacts"}.
    return first_dict(result) or {}


def get_top_contacts(email: str, limit: int = 10) -> list[dict]:
    """Get most frequent contacts."""
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (c:Contact)-[:SENT]->(et:EmailThread)<-[:HAS_EMAIL]-(s:Student {email: $email})
        WITH c, count(et) AS emails_sent
        RETURN c.email AS contact, c.domain AS domain, emails_sent
        ORDER BY emails_sent DESC
        LIMIT $limit
        """, {"email": email, "limit": limit})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]


def get_courses(email: str) -> list[dict]:
    """Get courses populated by the CourseAgent LangGraph.

    Reads :LMSCourse (and counts :LMSAssignment children) — the labels
    written by agents/src/course-graph. The legacy :Course / :Assignment
    labels are not written by the current sync path.
    """
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse)
        OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        OPTIONAL MATCH (c)-[:HAS_MODULE]->(m:LMSModule)
        WITH c, count(DISTINCT a) AS assignments, count(DISTINCT m) AS modules
        RETURN {
            code: c.code, name: c.title,
            assignments: assignments, exams: 0, modules: modules
        } AS course
        ORDER BY c.code
        """, {"email": email})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]


def get_upcoming_deadlines(email: str, days: int = 7) -> list[dict]:
    """Get upcoming calendar events."""
    graph = get_student_graph(email)
    result = graph.query("""
        MATCH (s:Student {email: $email})-[:HAS_EVENT]->(ev:CalendarEvent)
        WHERE ev.start IS NOT NULL
        RETURN {title: ev.title, start: ev.start, end: ev.end, location: ev.location} AS event
        ORDER BY ev.start ASC
        LIMIT 20
        """, {"email": email})
    return [dict(zip([h[1] for h in result.header], row)) for row in result.result_set]
