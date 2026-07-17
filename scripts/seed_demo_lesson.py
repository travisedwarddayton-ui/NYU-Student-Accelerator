"""Seed ONE demo lesson (week) for the NYU Accelerator demo (test@nyu.edu).

Course: CCEA-UH-1009X "A Thousand and One Nights". Writes the same LMSLesson
shape the Populi lessons sync produces, attaches the Haddawy vol I reading to
the week (r.lesson_id), maps the seeded Essay 1 into the week via the course's
asg_map (with the cache hash computed exactly as map_assignments_to_lessons
does, so a later rebuild is a no-op), and stamps lessons_index_count for the
coverage audit. AI key points are NOT pre-written: the week page's live route
(/api → lesson_key_points → local Qwen) generates and caches them for real.

Idempotent by lms_id. Run inside the nyu-web-demo container.
"""
import hashlib
import json
from datetime import datetime, timezone

from app.neo4j_driver import get_student_graph

EMAIL = "test@nyu.edu"
OFF = "CCEA-UH-1009X"
LID = "nyu-demo-ccea1009x-week1"
AID = "nyu-demo-ccea1009x-essay1"
READING = "CCEA-UH-1009X__Haddawy_Arabian-Nights"

TITLE = "Week 1: The Frame Tale — Storytelling for Survival"

SUMMARY = """We begin where the Nights begins: with a king who has stopped trusting stories and a storyteller who bets her life that he can be taught to listen again. Read Husain Haddawy's Prologue closely — the betrayals of Shahrayar and Shahzaman, the demon and the woman who collects the rings, and the vizier's daughter Shahrazad, who volunteers for a marriage that has become a death sentence. Haddawy translates Muhsin Mahdi's edition of the oldest substantial manuscript of the Nights, a fourteenth-century Syrian text, so the voice you hear this week is about as close as English gets to the medieval work.

Then read the first two story cycles: The Merchant and the Demon, in which three old men each ransom a portion of the merchant's blood with a tale, and The Fisherman and the Demon. As you read, keep a running list of every scene in which one character tells a story to another. Who tells? Who listens? What is the story meant to buy? These are ransom tales — narrative offered in exchange for a life — and the frame teaches us to read every tale in the book that way.

Two questions to carry into seminar. First, why does Shahrazad's plan work: what exactly does a story do to Shahrayar, night after night, that argument, wealth, or pleading could not? Second, notice that the tales are nested — tellers inside tales inside tales. What does that structure claim about where stories come from and who owns them?

Essay 1 grows directly out of this week's reading, so annotate as you go: every passage you mark now is a quotation you will not have to hunt for later."""

graph = get_student_graph(EMAIL)
now = datetime.now(timezone.utc).isoformat()

graph.query(
    """
    MATCH (c:LMSCourse {lms_id:$off})
    MERGE (c)-[:HAS_LESSON]->(l:LMSLesson {lms_id:$lid})
    SET l.title = $title, l.position = 1, l.summary = $summary,
        l.updated_at = $now
    """,
    {"off": OFF, "lid": LID, "title": TITLE, "summary": SUMMARY, "now": now})

graph.query(
    "MATCH (:LMSCourse {lms_id:$off})-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$rid}) "
    "SET r.lesson_id = $lid",
    {"off": OFF, "rid": READING, "lid": LID})

# assignment -> lesson map, hashed exactly as map_assignments_to_lessons does
lessons = [(r[0], r[1] or "") for r in graph.query(
    "MATCH (c:LMSCourse {lms_id:$off})-[:HAS_LESSON]->(l:LMSLesson) "
    "RETURN l.lms_id, l.title ORDER BY l.position", {"off": OFF}).result_set]
asgs = [(r[0], r[1] or "") for r in graph.query(
    "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})"
    "-[:HAS_ASSIGNMENT]->(a:LMSAssignment) RETURN a.lms_id, a.title",
    {"e": EMAIL, "off": OFF}).result_set]
digest = hashlib.sha256(json.dumps([lessons, asgs]).encode()).hexdigest()[:16]
graph.query(
    "MATCH (c:LMSCourse {lms_id:$off}) "
    "SET c.asg_map_json = $j, c.asg_map_hash = $h, c.lessons_index_count = 1",
    {"off": OFF, "j": json.dumps({AID: LID}), "h": digest})

chk = graph.query(
    """
    MATCH (c:LMSCourse {lms_id:$off})-[:HAS_LESSON]->(l:LMSLesson {lms_id:$lid})
    OPTIONAL MATCH (c)-[:HAS_RESOURCE]->(r:LMSResource {lesson_id:$lid})
    RETURN l.title, size(l.summary), collect(r.name), c.asg_map_json
    """, {"off": OFF, "lid": LID}).result_set
print("SEEDED:", chk)
