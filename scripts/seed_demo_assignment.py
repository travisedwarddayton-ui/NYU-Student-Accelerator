"""Seed ONE demo assignment for the NYU Accelerator demo (test@nyu.edu).

Course: CCEA-UH-1009X "A Thousand and One Nights" (Paulo Horta's core course).
Writes the same LMSAssignment shape persist_course_assignments() +
classify_assignments() produce, so every read surface (assignments page,
course page Course-wide group, /paper Socratic builder) works unchanged.
Grounded ONLY in the course's three ingested readings (Haddawy I, Haddawy II
Sindbad, Said Orientalism). Idempotent by lms_id.

Run inside the nyu-web-demo container (NYU env baked in).
"""
import hashlib
from datetime import datetime, timezone

from app.neo4j_driver import get_student_graph

EMAIL = "test@nyu.edu"
OFF = "CCEA-UH-1009X"
AID = "nyu-demo-ccea1009x-essay1"

TITLE = "Essay 1: Storytelling for Survival — The Frame Tale of the Nights"

DESC = """In the Haddawy translation, Shahrazad tells stories under a death sentence, and each dawn defers it. For this essay, analyze how the frame tale shapes the meaning of the stories it contains.

Choose ONE embedded tale from the Haddawy Arabian Nights (for example, The Merchant and the Demon, The Fisherman and the Demon, or one of the voyages of Sindbad from the second volume) and make an argument about how the frame changes the way we read it. Ask: who tells stories to whom inside your chosen tale, and what does the teller hope the story will do?

In your final section, bring your reading into conversation with Edward Said's Orientalism. Does the European reception of the Nights, as Said describes the Orientalist tradition, read these tales differently than the frame itself asks us to?

Requirements: 1,500 to 1,800 words. Quote and cite at least three passages from the Haddawy translation and at least one passage from Orientalism, with page numbers. State a clear, arguable thesis in your first paragraph. You must write every word yourself; the Accelerator will coach your argument, not draft it."""

PTYPE = "Essay"
DUE = "2026-08-04T23:59:00"
POINTS = "100"
WEIGHT = "25"

graph = get_student_graph(EMAIL)
now = datetime.now(timezone.utc).isoformat()
kind_hash = hashlib.sha256(f"{TITLE}|{DESC}|{PTYPE}".encode()).hexdigest()[:16]

graph.query(
    """
    MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
    MERGE (c)-[:HAS_ASSIGNMENT]->(x:LMSAssignment {lms_id:$aid})
    SET x.title = $title, x.student_email = $email,
        x.description = $desc, x.description_clean = $desc,
        x.requirements_source = 'nyu-demo-seed',
        x.due_date = $due, x.populi_type = $ptype,
        x.points = $points, x.weight_pct = $weight,
        x.deliverable_kind = 'essay', x.kind_hash = $kh,
        x.updated_at = $now
    """,
    {"email": EMAIL, "off": OFF, "aid": AID, "title": TITLE, "desc": DESC,
     "due": DUE, "ptype": PTYPE, "points": POINTS, "weight": WEIGHT,
     "kh": kind_hash, "now": now})

graph.query(
    "MATCH (c:LMSCourse {lms_id:$off}) "
    "SET c.assignments_index_count = 1, c.assignments_synced_at = $now",
    {"off": OFF, "now": now})

chk = graph.query(
    "MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})"
    "-[:HAS_ASSIGNMENT]->(a:LMSAssignment {lms_id:$aid}) "
    "RETURN a.title, a.deliverable_kind, a.due_date, size(a.description)",
    {"email": EMAIL, "off": OFF, "aid": AID}).result_set
print("SEEDED:", chk)
