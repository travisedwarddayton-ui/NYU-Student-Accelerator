"""
StudyCoach — LangGraph that turns the data ContentExtractor produced
into a prioritised study plan: which concepts are weak, which materials
to study to shore them up, sorted by upcoming-due-date pressure.

Topology — sequential build-up:

    START → load_grades ─┬→ load_assignments ─┬→ load_recent_concepts ─┬→ load_upcoming ─┐
                          │                    │                         │                  │
                          └────────────────────┴─────────────────────────┘                  │
                                            (parallel data-gather)                          │
                                                                                            ↓
                                                         identify_weakness_concepts
                                                                                            ↓
                                                         find_supporting_materials
                                                            (per weakness concept, vector
                                                             search across LMSResource + LMSChunk)
                                                                                            ↓
                                                         prioritize (due-date proximity × severity)
                                                                                            ↓
                                                         persist_study_plan (write to (:Student).study_plan)
                                                                                            ↓
                                                         emit_complete → END

Reads:
  - (:LMSGrade)              for performance signal (low score = weakness)
  - (:LMSAssignment)         for which concepts are tested
  - (:LMSConcept)-[:MENTIONED_IN]->(:LMSResource) for content mapping
  - (:LMSAssignment)-[:COVERS]->(:LMSConcept) for concept-grade linkage
  - LMSResource.embedding   for semantic match of supporting materials

Writes:
  - (:Student).study_plan    JSON blob the dashboard renders
  - (:Student).study_plan_generated_at
"""

from __future__ import annotations

import json
import logging
import operator
import time
from datetime import datetime, timezone
from typing import Annotated, Any, TypedDict

from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.neo4j_driver import get_student_graph
from app.graph.embedder import embed_text

logger = logging.getLogger(__name__)


# ─── State ───────────────────────────────────────────────────────────────


class GradeSig(TypedDict):
    course_lms_id: str
    course_title: str
    item_name: str
    pct: float  # 0–100; lower = weaker


class ConceptSig(TypedDict):
    name: str
    course_lms_id: str
    weakness_score: float  # 0–1 (1 = most weak)
    avg_grade_pct: float
    n_assignments: int


class StudyItem(TypedDict):
    concept: str
    course_lms_id: str
    course_title: str
    weakness_score: float
    due_pressure: float  # 0–1 (1 = imminent)
    priority: float      # weakness × (1 + due_pressure)
    suggested_materials: list[dict[str, Any]]
    est_minutes: int
    rationale: str


class TraceEntry(TypedDict):
    node: str
    at: float
    note: str


class State(TypedDict, total=False):
    student_email: str
    invocation_id: str
    horizon_days: int

    grades: list[GradeSig]
    weakness_concepts: list[ConceptSig]
    upcoming_assignments: list[dict[str, Any]]
    plan_items: list[StudyItem]

    trace: Annotated[list[TraceEntry], operator.add]
    errors: Annotated[list[dict[str, Any]], operator.add]
    outcome: dict[str, Any]


def _trace(node: str, note: str = "") -> list[TraceEntry]:
    return [{"node": node, "at": time.time(), "note": note}]


# ─── Nodes ───────────────────────────────────────────────────────────────


async def load_grades(state: State) -> dict[str, Any]:
    """Pull every graded item with its course context.
    Computes percentage where possible (points_earned / points_possible × 100)."""
    g = get_student_graph(state["student_email"])
    r = g.query(
        """
        MATCH (st:Student {email: $email})-[:ENROLLED_IN]->(co:LMSCourse)
              -[:HAS_GRADE]->(gr:LMSGrade)
        WHERE gr.points_earned IS NOT NULL AND gr.points_possible IS NOT NULL
              AND toFloat(gr.points_possible) > 0
        RETURN co.lms_id AS cid, co.title AS title,
               gr.item_name AS item,
               toFloat(gr.points_earned) AS earned,
               toFloat(gr.points_possible) AS poss
        """,
        {"email": state["student_email"]},
    )
    grades: list[GradeSig] = []
    for row in r.result_set:
        cid, title, item, earned, poss = row
        if poss and poss > 0:
            grades.append({
                "course_lms_id": cid,
                "course_title": title or "(untitled course)",
                "item_name": item or "(item)",
                "pct": round((earned / poss) * 100.0, 1),
            })
    return {"grades": grades, "trace": _trace("load_grades", f"{len(grades)} graded items")}


async def load_upcoming_assignments(state: State) -> dict[str, Any]:
    """Assignments due within horizon_days days."""
    horizon = state.get("horizon_days", 14)
    g = get_student_graph(state["student_email"])
    r = g.query(
        """
        MATCH (st:Student {email: $email})-[:ENROLLED_IN]->(co:LMSCourse)
              -[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        WHERE a.due_date IS NOT NULL
              AND a.due_date >= toString(date())
              AND a.due_date <= toString(date() + duration({days: $horizon}))
        RETURN co.lms_id AS cid, co.title AS title,
               a.lms_id AS aid, a.title AS atitle,
               a.due_date AS due
        ORDER BY a.due_date ASC
        """,
        {"email": state["student_email"], "horizon": horizon},
    )
    upcoming: list[dict[str, Any]] = []
    for row in r.result_set:
        cid, title, aid, atitle, due = row
        upcoming.append({
            "course_lms_id": cid, "course_title": title,
            "assignment_lms_id": aid, "assignment_title": atitle,
            "due_date": due,
        })
    return {
        "upcoming_assignments": upcoming,
        "trace": _trace("load_upcoming_assignments", f"{len(upcoming)} in next {horizon} days"),
    }


async def identify_weakness_concepts(state: State) -> dict[str, Any]:
    """Rank concepts by average grade on assignments that COVER them.
    Lower avg = weaker. Requires :LMSConcept + :COVERS edges from
    ContentExtractor — falls back to 'no concept data' if absent."""
    g = get_student_graph(state["student_email"])
    r = g.query(
        """
        MATCH (co:LMSCourse {student_email: $email})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
              -[:COVERS]->(k:LMSConcept)
        WHERE a.points_earned IS NOT NULL AND a.points_possible IS NOT NULL
              AND toFloat(a.points_possible) > 0
        WITH k, co,
             avg(toFloat(a.points_earned) / toFloat(a.points_possible)) AS avg_ratio,
             count(a) AS n
        RETURN k.name AS concept, co.lms_id AS cid,
               avg_ratio * 100.0 AS avg_pct, n
        ORDER BY avg_pct ASC
        LIMIT 25
        """,
        {"email": state["student_email"]},
    )
    weak: list[ConceptSig] = []
    for row in r.result_set:
        concept, cid, avg_pct, n = row
        weak.append({
            "name": concept or "(unnamed concept)",
            "course_lms_id": cid,
            "weakness_score": round(max(0.0, min(1.0, (100.0 - (avg_pct or 0.0)) / 100.0)), 3),
            "avg_grade_pct": round(avg_pct or 0.0, 1),
            "n_assignments": int(n or 0),
        })
    return {
        "weakness_concepts": weak,
        "trace": _trace("identify_weakness_concepts", f"{len(weak)} weakness concept(s) ranked"),
    }


async def find_supporting_materials(state: State) -> dict[str, Any]:
    """For each weakness concept, do a recall→precision pass over the
    student's :LMSResource corpus:

      1. embedding recall: bi-encoder vector search returns top-30
         candidates (broad, cheap, all-MiniLM-L6-v2)
      2. cross-encoder rerank: BGE-Reranker-v2-m3 scores each
         (concept_name, candidate_text) pair jointly and re-orders by
         true relevance — this is where "ABOUT X" wins over "MENTIONS X"
      3. keep top-5 for the study plan

    Falls back to embedding-only order if the reranker isn't available.
    """
    weak = state.get("weakness_concepts") or []
    if not weak:
        return {"plan_items": [], "trace": _trace("find_supporting_materials", "no weakness concepts to work with")}

    from app.rerank import rerank as cross_rerank

    g = get_student_graph(state["student_email"])
    upcoming = state.get("upcoming_assignments") or []
    by_course_pressure = _build_course_pressure_map(upcoming)

    RECALL_K = 30   # broad embedding net
    FINAL_K  = 5    # precision-filtered output per concept

    plan_items: list[StudyItem] = []
    n_reranked = 0
    for concept in weak[:10]:  # top-10 weakest only — focus
        recalled: list[dict[str, Any]] = []
        try:
            v = embed_text(concept["name"])
            rs = g.query(
                f"CALL db.idx.vector.queryNodes('LMSResource', 'embedding', {RECALL_K}, vecf32({v})) "
                "YIELD node, score "
                "RETURN node.resource_id AS rid, node.title AS title, "
                "       node.summary AS summary, node.url AS url, "
                "       node.resource_type AS rtype, score "
                "ORDER BY score DESC",
            )
            for row in rs.result_set:
                recalled.append({
                    "resource_id": row[0], "title": row[1] or "(untitled)",
                    "summary": row[2] or "",
                    "url": row[3], "resource_type": row[4] or "file",
                    "similarity": round(float(row[5] or 0.0), 3),
                })
        except Exception as e:
            logger.warning("[study-coach] vector search failed for %s: %s", concept["name"], e)

        # Cross-encoder rerank — query is the concept name; doc text
        # blends summary + title so the reranker has something concrete
        # to score even on resources that haven't been chunked yet.
        ranked = await cross_rerank(
            concept["name"],
            [{**r, "text": (r.get("summary") or r.get("title") or "")}
             for r in recalled],
            top_k=FINAL_K,
        )
        # Strip the helper "text" field we injected for the reranker.
        materials = [{k: v for k, v in m.items() if k != "text"} for m in ranked]
        if any("rerank_score" in m for m in materials):
            n_reranked += 1

        due_pressure = by_course_pressure.get(concept["course_lms_id"], 0.0)
        priority = concept["weakness_score"] * (1.0 + due_pressure)
        plan_items.append({
            "concept": concept["name"],
            "course_lms_id": concept["course_lms_id"],
            "course_title": next((m["course_title"] for m in upcoming if m["course_lms_id"] == concept["course_lms_id"]), ""),
            "weakness_score": concept["weakness_score"],
            "due_pressure": due_pressure,
            "priority": round(priority, 3),
            "suggested_materials": materials,
            "est_minutes": _estimate_minutes(concept, materials),
            "rationale": _explain(concept, due_pressure, materials),
        })

    return {
        "plan_items": plan_items,
        "trace": _trace(
            "find_supporting_materials",
            f"{len(plan_items)} item(s); {n_reranked} reranked (recall={RECALL_K} → top {FINAL_K})",
        ),
    }


async def prioritize_and_persist(state: State) -> dict[str, Any]:
    """Sort by priority DESC; persist to (:Student).study_plan."""
    items = sorted(state.get("plan_items") or [], key=lambda x: x.get("priority", 0.0), reverse=True)
    g = get_student_graph(state["student_email"])
    now = datetime.now(timezone.utc).isoformat()
    plan_json = json.dumps({"items": items, "generated_at": now}, default=str)
    g.query(
        "MERGE (st:Student {email: $email}) "
        "SET st.study_plan = $plan, st.study_plan_generated_at = $now",
        {"email": state["student_email"], "plan": plan_json, "now": now},
    )
    summary = {
        "items": len(items),
        "top_concept": items[0]["concept"] if items else None,
        "top_priority": items[0]["priority"] if items else 0.0,
    }
    return {
        "outcome": {
            "kind": "ok" if items else "no_plan_possible",
            "completed_at": now,
            "summary": summary,
        },
        "trace": _trace("prioritize_and_persist", f"persisted {len(items)} item(s); top={summary.get('top_concept')}"),
    }


# ─── Helpers ─────────────────────────────────────────────────────────────


def _build_course_pressure_map(upcoming: list[dict[str, Any]]) -> dict[str, float]:
    """Course → due_pressure score in [0,1], higher = more imminent assignments."""
    from datetime import date
    today = date.today()
    pressure: dict[str, list[float]] = {}
    for a in upcoming:
        cid = a["course_lms_id"]
        due_str = (a.get("due_date") or "")[:10]
        try:
            d = date.fromisoformat(due_str)
            days = max(0, (d - today).days)
            score = max(0.0, 1.0 - days / 14.0)
        except Exception:
            score = 0.0
        pressure.setdefault(cid, []).append(score)
    return {cid: max(scores) for cid, scores in pressure.items()}


def _estimate_minutes(concept: ConceptSig, materials: list[dict[str, Any]]) -> int:
    """Rough estimate — high weakness + multiple materials = more time."""
    base = 20
    return int(base + concept["weakness_score"] * 60 + min(len(materials), 5) * 5)


def _explain(concept: ConceptSig, due_pressure: float, materials: list[dict[str, Any]]) -> str:
    pct = concept["avg_grade_pct"]
    n = concept["n_assignments"]
    parts = [f"Average grade on {n} assignment(s) covering this concept: {pct:.0f}%."]
    if due_pressure > 0.5:
        parts.append("Upcoming assignment in this course makes this urgent.")
    if materials:
        parts.append(f"{len(materials)} relevant material(s) found via semantic search.")
    return " ".join(parts)


# ─── Build ───────────────────────────────────────────────────────────────


def build_study_coach_graph(checkpointer: AsyncMongoDBSaver | None = None):
    g = StateGraph(State)
    g.add_node("load_grades", load_grades)
    g.add_node("load_upcoming_assignments", load_upcoming_assignments)
    g.add_node("identify_weakness_concepts", identify_weakness_concepts)
    g.add_node("find_supporting_materials", find_supporting_materials)
    g.add_node("prioritize_and_persist", prioritize_and_persist)

    g.add_edge(START, "load_grades")
    g.add_edge(START, "load_upcoming_assignments")
    g.add_edge(START, "identify_weakness_concepts")
    # All three converge into find_supporting_materials
    g.add_edge("load_grades", "find_supporting_materials")
    g.add_edge("load_upcoming_assignments", "find_supporting_materials")
    g.add_edge("identify_weakness_concepts", "find_supporting_materials")
    g.add_edge("find_supporting_materials", "prioritize_and_persist")
    g.add_edge("prioritize_and_persist", END)

    if checkpointer is not None:
        return g.compile(checkpointer=checkpointer)
    return g.compile()


async def run_study_coach(student_email: str, horizon_days: int = 14) -> dict[str, Any]:
    invocation_id = f"{int(time.time() * 1000)}"
    async with AsyncMongoDBSaver.from_conn_string(settings.mongo_uri, db_name="dio") as checkpointer:
        graph = build_study_coach_graph(checkpointer)
        config = {"configurable": {"thread_id": f"coach-{student_email}-{invocation_id}"}}
        result = await graph.ainvoke({
            "student_email": student_email,
            "invocation_id": invocation_id,
            "horizon_days": horizon_days,
            "trace": [],
            "errors": [],
        }, config=config)
    logger.info("[study-coach] %s outcome=%s", student_email, (result or {}).get("outcome"))
    return result


async def enqueue_study_coach(student_email: str, horizon_days: int = 14):
    try:
        await run_study_coach(student_email, horizon_days=horizon_days)
    except Exception as e:
        logger.exception("[study-coach] crashed for %s: %s", student_email, e)
