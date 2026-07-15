"""ConceptDeepDive LangGraph — composes one concept's drill-down page.

The v5 concept thread (e.g. clicking "Circumstance Report" in the dock)
opens a view that needs: concept meta, "where it lives in your work"
pins, a textbook quote, "what to do next" nudges, and a chat panel.
This graph composes the structured fields; the chat is a separate
synchronous endpoint that fires per-message.

Keyed by (student_email, concept_key) — same student opening the same
concept twice gets the same page (the underlying scores can drift as
new chunks land, but within a session the checkpoint short-circuits).

Read-only against the student's FalkorDB graph. No Qwen on this path
(the textbook quote is the longest lead paragraph of the top-cosine
chunk; Qwen synthesis lives behind the chat endpoint).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)


class ConceptState(TypedDict, total=False):
    student_email: str
    concept_key: str
    concept: Optional[dict]
    course: Optional[dict]
    pins: list[dict]
    textbook_quote: Optional[dict]
    nudges: list[dict]
    indexed_chunks: int
    # Enrichment — same shape today_graph uses, so concept + today
    # views render the same tiles/chips with the same logic.
    learning_resources: list[dict]
    related_concepts: list[dict]
    payload: dict
    trace: list[dict]


def _trace(node: str, note: str = "") -> list[dict]:
    return [{"node": node, "at": datetime.now(timezone.utc).isoformat(), "note": note}]


async def load_concept(state: ConceptState) -> dict:
    email = state["student_email"]
    nk = state["concept_key"]
    graph = get_student_graph(email)
    res = graph.query(
        """
        MATCH (k:LMSConcept {student_email: $email, name_key: $nk})
        OPTIONAL MATCH (c:LMSCourse) WHERE c.lms_id = k.course_lms_id
        RETURN k.name, k.description, k.mention_count, k.last_seen_at,
               k.course_lms_id, c.code, c.title
        LIMIT 1
        """,
        {"email": email, "nk": nk},
    )
    if not res.result_set:
        return {
            "concept": None,
            "course": None,
            "trace": _trace("load_concept", "NOT FOUND"),
        }
    name, desc, mc, last_seen, course_lms_id, code, course_title = res.result_set[0]
    return {
        "concept": {
            "key": nk,
            "name": name,
            "tagline": (desc or "").strip(),
            "mention_count": int(mc or 0),
            "last_seen_at": str(last_seen) if last_seen else None,
        },
        "course": {"lms_id": course_lms_id, "code": code, "title": course_title},
        "trace": _trace("load_concept", f"{name}  course={code}"),
    }


async def load_pins(state: ConceptState) -> dict:
    """Pins are graded items where the concept appears in the item_name
    (string-match heuristic — there's no direct :LMSGrade → :LMSConcept
    edge today; future work can MENTIONS-link them during Qwen synthesis
    of resources)."""
    email = state["student_email"]
    concept = state.get("concept") or {}
    course = state.get("course") or {}
    if not concept or not course.get("lms_id"):
        return {"pins": [], "trace": _trace("load_pins", "skipped — no concept/course")}
    graph = get_student_graph(email)

    seed = (concept["name"] or "").split()[0]
    if not seed:
        return {"pins": [], "trace": _trace("load_pins", "skipped — no seed")}

    pins: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
            WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
            RETURN g.item_name, g.points_earned, g.points_possible, g.letter_grade
            ORDER BY g.last_crawled_at DESC LIMIT 6
            """,
            {"cid": course["lms_id"], "seed": seed},
        )
        for row in res.result_set:
            item, pe, pp, letter = row
            try:
                pct = 100.0 * float(pe) / float(pp) if pp else None
            except Exception:
                pct = None
            pins.append({
                "kind": "grade",
                "item": item,
                "earned": pe,
                "possible": pp,
                "letter": letter,
                "pct": round(pct, 1) if pct is not None else None,
                "weak": (pct is not None and pct < 80),
            })
    except Exception as e:
        logger.debug("pin lookup failed: %s", e)
    return {"pins": pins, "trace": _trace("load_pins", f"{len(pins)} pins")}


async def load_textbook_quote(state: ConceptState) -> dict:
    """Best-effort definition-style passage: the longest lead paragraph
    of any chunk linked from this concept via MENTIONS."""
    email = state["student_email"]
    nk = state["concept_key"]
    graph = get_student_graph(email)

    chunks: list[dict] = []
    try:
        res = graph.query(
            """
            MATCH (r:LMSResource)-[:MENTIONS]->(k:LMSConcept {student_email: $email, name_key: $nk})
            MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
            RETURN ch.id, ch.text, r.title
            LIMIT 24
            """,
            {"email": email, "nk": nk},
        )
        for row in res.result_set:
            chunks.append({"id": row[0], "text": row[1] or "", "source_title": row[2]})
    except Exception as e:
        logger.debug("chunk lookup failed: %s", e)

    quote = None
    if chunks:
        best = max(chunks, key=lambda c: len(c["text"] or ""))
        para = (best["text"] or "").split("\n\n")[0].strip()
        if para and len(para) > 60:
            quote = {"text": para[:600], "source_title": best.get("source_title")}

    return {
        "textbook_quote": quote,
        "indexed_chunks": len(chunks),
        "trace": _trace("load_textbook_quote",
                        f"chunks={len(chunks)} quote={bool(quote)}"),
    }


async def load_learning_resources(state: ConceptState) -> dict:
    """Same shared helper today's enrichment calls — keeps the data
    shape identical across surfaces."""
    from app.concepts.enrichment import learning_resources_for_concept
    rows = await learning_resources_for_concept(
        student_email=state["student_email"],
        concept_key=state["concept_key"],
    )
    return {"learning_resources": rows,
            "trace": _trace("load_learning_resources", f"{len(rows)} resources")}


async def load_related_concepts(state: ConceptState) -> dict:
    from app.concepts.enrichment import related_concepts_of
    rows = await related_concepts_of(
        student_email=state["student_email"],
        concept_key=state["concept_key"],
    )
    return {"related_concepts": rows,
            "trace": _trace("load_related_concepts", f"{len(rows)} related")}


async def build_nudges(state: ConceptState) -> dict:
    """Three canonical nudges — same shape the v5 mockup uses. Chat
    seeds are concrete questions the chat panel can fire."""
    concept = state.get("concept") or {}
    name = concept.get("name") or "this concept"
    nudges = [
        {"kind": "drill", "name": "five clean problems",
         "frame": "Quick-drill the rule against fresh examples. ~10 min, you write the conclusion, I check.",
         "chat_seed": f"Drill me on {name} — five fresh problems, one at a time."},
        {"kind": "apply", "name": "use it where it matters",
         "frame": f"Find this in your current work. We open whatever pset / assignment / reading uses {name} next and solve through it together.",
         "chat_seed": f"Where does {name} show up in my upcoming work? Walk me through one."},
        {"kind": "differentiate", "name": "vs. the lookalike",
         "frame": "Side-by-side with the concept it's most often confused with. Once you see the difference you stop bleeding points.",
         "chat_seed": f"What concept is {name} most often confused with, and how do I tell them apart?"},
    ]
    return {"nudges": nudges, "trace": _trace("build_nudges", f"3 nudges for {name}")}


async def compose(state: ConceptState) -> dict:
    concept = state.get("concept")
    if concept is None:
        return {"payload": None,
                "trace": _trace("compose", "no concept — payload null")}
    return {
        "payload": {
            "concept": concept,
            "course": state.get("course") or {},
            "pins": state.get("pins") or [],
            "textbook_quote": state.get("textbook_quote"),
            "indexed_chunks": int(state.get("indexed_chunks") or 0),
            "nudges": state.get("nudges") or [],
            # Enrichment surfaces — same shape today's view consumes
            "learning_resources": state.get("learning_resources") or [],
            "related_concepts":   state.get("related_concepts") or [],
        },
        "trace": _trace("compose", "ok"),
    }


def build_concept_graph(checkpointer=None):
    g = StateGraph(ConceptState)
    g.add_node("load_concept",            load_concept)
    g.add_node("load_pins",               load_pins)
    g.add_node("load_textbook_quote",     load_textbook_quote)
    g.add_node("load_learning_resources", load_learning_resources)
    g.add_node("load_related_concepts",   load_related_concepts)
    g.add_node("build_nudges",            build_nudges)
    g.add_node("compose",                 compose)
    g.add_edge(START, "load_concept")
    g.add_edge("load_concept",            "load_pins")
    g.add_edge("load_pins",               "load_textbook_quote")
    g.add_edge("load_textbook_quote",     "load_learning_resources")
    g.add_edge("load_learning_resources", "load_related_concepts")
    g.add_edge("load_related_concepts",   "build_nudges")
    g.add_edge("build_nudges",            "compose")
    g.add_edge("compose",                 END)
    return g.compile(checkpointer=checkpointer) if checkpointer is not None else g.compile()


async def run_concept_graph(student_email: str, concept_key: str) -> dict | None:
    from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
    async with AsyncMongoDBSaver.from_conn_string(settings.mongo_uri, db_name="dio") as cp:
        graph = build_concept_graph(cp)
        config = {
            "configurable": {"thread_id": f"concept-{student_email}-{concept_key}"},
            "recursion_limit": 30,
        }
        out = await graph.ainvoke({
            "student_email": student_email,
            "concept_key": concept_key,
            "trace": [],
        }, config=config)
    return out.get("payload")
