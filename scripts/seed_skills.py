"""Seed the OECD Learning Compass 2030 core skill set into the graph.

Skills sit between Concepts and Knowledge — they're the *capabilities* the
student is exercising as they work on assignments.  Concepts answer "what
do I know?", Skills answer "who am I becoming?".

The list below is curated from the OECD Learning Compass 2030 framework:
- Cognitive skills: how the student thinks
- Self-regulation skills: how the student manages their own learning
- Social skills: how the student works with others
- Transformative competencies: the Compass's signature trio

Idempotent: MERGE on (name, student_email).  Safe to re-run.

Usage:
    docker exec pac-student-platform-web-1 python /app/scripts/seed_skills.py
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone

sys.path.insert(0, "/app")
from app.neo4j_driver import get_neo4j

EMAIL = "joel.bertram@spartans.ut.edu"


# OECD Learning Compass 2030 — core skills.  `category` is the bucket the
# Compass groups them in; `description` is a short explanation that helps
# Qwen reliably tag assignments later (used as part of the prompt).
SKILLS: list[dict] = [
    # --- Cognitive ---
    {"name": "Critical Thinking",         "category": "cognitive",
     "description": "Evaluating arguments, weighing evidence, identifying assumptions and bias."},
    {"name": "Creative Thinking",         "category": "cognitive",
     "description": "Generating new ideas, alternative solutions, novel framings."},
    {"name": "Problem Solving",           "category": "cognitive",
     "description": "Breaking a problem into parts, devising and executing a plan."},
    {"name": "Systems Thinking",          "category": "cognitive",
     "description": "Seeing how parts interact, tracing causes and feedback loops across a whole."},
    {"name": "Data Interpretation",       "category": "cognitive",
     "description": "Reading charts, tables, and statistics to draw defensible conclusions."},
    {"name": "Reading Comprehension",     "category": "cognitive",
     "description": "Understanding the literal and inferred meaning of written texts."},
    {"name": "Quantitative Reasoning",    "category": "cognitive",
     "description": "Applying mathematical logic, calculation, and modelling."},
    {"name": "Research Skills",           "category": "cognitive",
     "description": "Locating, evaluating, and synthesising information from sources."},

    # --- Self-regulation ---
    {"name": "Self-Directed Learning",    "category": "self_regulation",
     "description": "Setting one's own learning goals and pursuing them without prompting."},
    {"name": "Metacognition",             "category": "self_regulation",
     "description": "Reflecting on one's own thinking, knowing what one knows and doesn't."},
    {"name": "Goal Setting",              "category": "self_regulation",
     "description": "Defining specific, achievable targets and tracking progress."},
    {"name": "Time Management",           "category": "self_regulation",
     "description": "Prioritising, scheduling, and meeting deadlines."},
    {"name": "Persistence",               "category": "self_regulation",
     "description": "Sustaining effort in the face of difficulty or failure."},

    # --- Social ---
    {"name": "Written Communication",     "category": "social",
     "description": "Conveying ideas clearly and persuasively in writing."},
    {"name": "Oral Communication",        "category": "social",
     "description": "Speaking clearly, presenting, and engaging in discussion."},
    {"name": "Collaboration",             "category": "social",
     "description": "Working effectively with others toward a shared goal."},
    {"name": "Empathy",                   "category": "social",
     "description": "Recognising and responding to others' perspectives and feelings."},
    {"name": "Cross-Cultural Awareness",  "category": "social",
     "description": "Engaging respectfully with people of different backgrounds and worldviews."},

    # --- Practical / digital ---
    {"name": "Digital Literacy",          "category": "practical",
     "description": "Using digital tools effectively, navigating online information, evaluating sources."},
    {"name": "Information Literacy",      "category": "practical",
     "description": "Distinguishing reliable from unreliable information; citing sources."},

    # --- OECD Transformative Competencies (the signature trio) ---
    {"name": "Creating New Value",        "category": "transformative",
     "description": "Producing original ideas, products, or solutions that benefit others."},
    {"name": "Reconciling Tensions",      "category": "transformative",
     "description": "Holding competing perspectives or priorities in productive tension."},
    {"name": "Taking Responsibility",     "category": "transformative",
     "description": "Acting ethically; owning the consequences of one's actions."},
]


def main() -> None:
    driver = get_neo4j()
    now = datetime.now(timezone.utc).isoformat()
    inserted = 0
    updated = 0
    with driver.session() as s:
        for skill in SKILLS:
            r = s.run(
                """
                MERGE (sk:Skill {student_email: $email, name: $name})
                ON CREATE SET sk.created_at = $now,
                              sk.category = $category,
                              sk.description = $description,
                              sk.is_oecd_core = true,
                              sk.evidence_count = 0,
                              sk.last_exercised_at = null,
                              sk.updated_at = $now
                ON MATCH  SET sk.category = $category,
                              sk.description = $description,
                              sk.is_oecd_core = true,
                              sk.updated_at = $now
                RETURN sk.created_at = $now AS is_new
                """,
                email=EMAIL, name=skill["name"], category=skill["category"],
                description=skill["description"], now=now,
            ).single()
            if r and r["is_new"]:
                inserted += 1
            else:
                updated += 1

    print(f"[skills] {inserted} new, {updated} updated  (total seed list: {len(SKILLS)})")
    print(f"\nCategories:")
    by_cat: dict[str, int] = {}
    for s in SKILLS:
        by_cat[s["category"]] = by_cat.get(s["category"], 0) + 1
    for cat, n in sorted(by_cat.items()):
        print(f"  {cat}: {n}")


if __name__ == "__main__":
    main()
