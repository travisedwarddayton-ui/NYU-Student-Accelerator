"""assignment_concepts_langgraph
================================

Assignments → concept layer. Closes the data-model gap where 25
:LMSAssignment nodes carried real distilled instructions but ZERO edges into
the concept graph, so the Coach's weak-spot view and per-concept assignment
lists read an empty relation.

Graph:  select ─▶ extract ─▶ write ─▶ audit ─▶ END

  select   assignments with a non-empty ``description_clean`` (the
           verbatim-gated distilled instruction — chrome-only assignments
           distill to '' and are skipped as absent-with-evidence, never fed
           raw submission chrome). Also gathers each course's existing
           :LMSConcept vocabulary so extraction prefers canonical names.
  extract  per assignment: content-hash tombstone (shared
           ``resource_concept_runs`` collection, id ``assignment:<lms_id>``)
           → Qwen (schema-constrained) → deterministic evidence veto: a
           concept survives only if a substantive word of its name appears
           in the assignment's own text (generic writing-mechanics words —
           essay, week, submit… — never count as evidence).
  write    the FULL chain the Coach reads, via the one shared writer
           ``material_extractor._write_concepts`` (:LMSConcept + :Concept +
           COVERS + CANONICALIZES_AS + MENTIONS); stamps
           ``a.concept_status`` / ``a.concepts_extracted_at`` for coverage
           audits, then sets the tombstone (LLM failure leaves it unset →
           retried next sync).
  audit    post-condition, fail-closed reporting: any assignment with clean
           text but still no MENTIONS edge after the run is a violation the
           result surfaces — never silently absorbed.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, StateGraph

from app.neo4j_driver import get_student_graph
from app.qwen import QwenError, chat_json
from app.sync.material_extractor import _write_concepts
# One idempotency contract with the resource extractor, not a fork.
from app.sync.resource_concept_extraction import (
    _chunks_hash,
    _tombstone_get,
    _tombstone_set,
)

logger = logging.getLogger(__name__)

_MIN_CLEAN_CHARS = 30

SYSTEM = """/no_think
You are reading a college assignment prompt and extracting the topical
concepts the assignment EXERCISES — what a student must understand to do it.

You are also given the course's existing concept vocabulary. When the
assignment genuinely exercises one of those concepts, reuse its name
EXACTLY as given instead of inventing a synonym.

Output ONLY a JSON object:
  {
    "concepts": [
      {
        "name": "<2-4 word noun phrase, Title-Cased>",
        "description": "<5-12 word phrase grounded in this assignment>"
      }
    ]
  }

Rules:
- 1 to 5 concepts. Quality over quantity.
- Only concepts EVIDENCED BY THE ASSIGNMENT TEXT. Never guess the course's
  wider subject matter from the title alone.
- Concepts name SUBJECT MATTER: doctrines, works, authors, methods, events.
- NEVER emit writing mechanics or logistics (essay length, word counts,
  citations format, due dates, discussion-post etiquette, submission steps).
- No reasoning, no preamble, no code fences."""

_SCHEMA = {
    "type": "object",
    "properties": {
        "concepts": {
            "type": "array",
            "maxItems": 5,
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["name", "description"],
            },
        }
    },
    "required": ["concepts"],
}

# Words that can never carry evidence that a concept is subject matter —
# they describe the deliverable, not the material.
_MECHANICS = {
    "essay", "paper", "papers", "discussion", "assignment", "assignments",
    "week", "weeks", "short", "final", "reading", "readings", "question",
    "questions", "response", "responses", "write", "writing", "written",
    "word", "words", "page", "pages", "submit", "submission", "post",
    "posts", "reply", "course", "student", "students", "class", "grade",
    "review", "summary", "reflection", "analysis", "introduction",
}


def _evidence_words(name: str) -> list[str]:
    """The words of a concept name that could count as evidence."""
    words = re.findall(r"[A-Za-z]{4,}", name or "")
    return [w.lower() for w in words if w.lower() not in _MECHANICS]


def _grounded(name: str, text_lower: str) -> bool:
    """Deterministic veto: keep a concept only if a substantive word of its
    name appears in the assignment's own text."""
    words = _evidence_words(name)
    if not words:
        return False  # name is pure mechanics ("Short Essay Writing")
    return any(w in text_lower for w in words)


class AsgConceptState(TypedDict):
    student_email: str
    assignments: list          # selected work items
    course_vocab: dict         # course_lms_id -> [existing concept names]
    extracted: list            # per-assignment {lms_id, kept, vetoed, ...}
    written: int
    skipped: int
    vetoed: int
    llm_calls: int
    failed: list
    audit: dict
    error: Optional[str]


async def _select(state: AsgConceptState) -> dict:
    email = state["student_email"]
    graph = get_student_graph(email)
    rows = graph.query(
        """
        MATCH (a:LMSAssignment {student_email: $email})
        WHERE a.course_lms_id IS NOT NULL
        RETURN a.lms_id, a.title, a.course_lms_id,
               coalesce(a.description_clean, '') AS clean
        """,
        {"email": email},
    ).result_set

    assignments, skipped = [], 0
    now = datetime.now(timezone.utc).isoformat()
    for lms_id, title, course_id, clean in rows:
        clean = (clean or "").strip()
        if len(clean) < _MIN_CLEAN_CHARS:
            # Chrome-only prompt: distilled to honest-empty upstream.
            # Absent-with-evidence, not a failure — stamp and move on.
            graph.query(
                "MATCH (a:LMSAssignment {student_email: $email, lms_id: $id}) "
                "SET a.concept_status = 'no_text', a.concepts_extracted_at = $now",
                {"email": email, "id": str(lms_id), "now": now},
            )
            skipped += 1
            continue
        assignments.append({
            "lms_id": str(lms_id), "title": title or "",
            "course_lms_id": str(course_id), "text": clean,
        })

    vocab: dict[str, list[str]] = {}
    for course_id in {a["course_lms_id"] for a in assignments}:
        res = graph.query(
            "MATCH (:LMSCourse {student_email: $email, lms_id: $cid})"
            "-[:COVERS]->(k:LMSConcept) RETURN k.name ORDER BY k.name",
            {"email": email, "cid": course_id},
        ).result_set
        vocab[course_id] = [r[0] for r in res if r and r[0]][:60]

    logger.info("[asg-concepts] %s: %d with text, %d chrome-only skipped",
                email, len(assignments), skipped)
    return {"assignments": assignments, "course_vocab": vocab,
            "skipped": skipped}


async def _extract(state: AsgConceptState) -> dict:
    email = state["student_email"]
    extracted, failed = [], []
    llm_calls = vetoed_total = skipped = 0

    for asg in state["assignments"]:
        text = f"{asg['title']}\n\n{asg['text']}"
        content_hash = _chunks_hash([text])
        tomb_id = f"assignment:{asg['lms_id']}"
        tomb = await _tombstone_get(email, tomb_id)
        if tomb and tomb.get("chunks_hash") == content_hash:
            skipped += 1
            continue

        vocab = state["course_vocab"].get(asg["course_lms_id"]) or []
        vocab_block = ("Existing course concepts:\n- " + "\n- ".join(vocab)
                       if vocab else "Existing course concepts: (none yet)")
        try:
            out = await chat_json(
                [{"role": "system", "content": SYSTEM},
                 {"role": "user",
                  "content": f"{vocab_block}\n\nASSIGNMENT:\n{text[:6000]}"}],
                max_tokens=600, schema=_SCHEMA)
            llm_calls += 1
        except QwenError as e:
            # Tombstone stays unset → retried on the next sync.
            failed.append({"lms_id": asg["lms_id"], "error": str(e)[:200]})
            continue

        text_lower = text.lower()
        kept, vetoed = [], []
        for c in out.get("concepts") or []:
            name = (c.get("name") or "").strip()
            if not name:
                continue
            if _grounded(name, text_lower):
                kept.append({"name": name,
                             "description": (c.get("description") or "").strip()})
            else:
                vetoed.append(name)
        if vetoed:
            logger.info("[asg-concepts] %s vetoed ungrounded: %s",
                        asg["lms_id"], vetoed)
        vetoed_total += len(vetoed)
        extracted.append({**asg, "content_hash": content_hash,
                          "tomb_id": tomb_id, "kept": kept,
                          "vetoed": len(vetoed)})

    return {"extracted": extracted, "failed": failed, "llm_calls": llm_calls,
            "vetoed": vetoed_total,
            "skipped": state.get("skipped", 0) + skipped}


async def _write(state: AsgConceptState) -> dict:
    email = state["student_email"]
    graph = get_student_graph(email)
    written = 0
    now = datetime.now(timezone.utc).isoformat()

    for item in state["extracted"]:
        status = "ok" if item["kept"] else "vetoed_all"
        if item["kept"]:
            _write_concepts(
                course_lms_id=item["course_lms_id"],
                material_id=item["lms_id"],
                student_email=email,
                summary=item["text"][:400],
                concepts=item["kept"],
                prerequisites=[],
                learning_objectives=[],
                material_kind="assignment",
            )
            written += len(item["kept"])
        graph.query(
            "MATCH (a:LMSAssignment {student_email: $email, lms_id: $id}) "
            "SET a.concept_status = $st, a.concepts_extracted_at = $now",
            {"email": email, "id": item["lms_id"], "st": status, "now": now},
        )
        await _tombstone_set(email, item["tomb_id"], item["content_hash"],
                             [c["name"] for c in item["kept"]])

    return {"written": written}


async def _audit(state: AsgConceptState) -> dict:
    """Post-condition: every assignment with real clean text must now carry
    MENTIONS edges (or an explicit vetoed_all/failed status). Violations are
    surfaced in the result, never swallowed."""
    email = state["student_email"]
    graph = get_student_graph(email)
    unlinked = graph.query(
        """
        MATCH (a:LMSAssignment {student_email: $email})
        WHERE size(coalesce(a.description_clean, '')) >= $min
          AND NOT (a)-[:MENTIONS]->(:LMSConcept)
          AND coalesce(a.concept_status, '') <> 'vetoed_all'
        RETURN a.lms_id, a.title
        """,
        {"email": email, "min": _MIN_CLEAN_CHARS},
    ).result_set
    chain = graph.query(
        """
        MATCH (a:LMSAssignment {student_email: $email})-[:MENTIONS]->
              (:LMSConcept)-[:CANONICALIZES_AS]->(g:Concept {student_email: $email})
        RETURN count(DISTINCT a), count(DISTINCT g)
        """,
        {"email": email},
    ).result_set
    linked_assignments, linked_concepts = (chain[0] if chain else (0, 0))

    failed_ids = {f["lms_id"] for f in state.get("failed", [])}
    violations = [{"lms_id": str(r[0]), "title": r[1]}
                  for r in unlinked if str(r[0]) not in failed_ids]
    audit = {
        "status": "violation" if violations else "ok",
        "unlinked_with_text": violations,
        "linked_assignments": int(linked_assignments),
        "linked_concepts": int(linked_concepts),
    }
    if violations:
        logger.warning("[asg-concepts] AUDIT VIOLATION %s: %s", email, violations)
    return {"audit": audit}


def build_graph():
    g = StateGraph(AsgConceptState)
    g.add_node("select", _select)
    g.add_node("extract", _extract)
    g.add_node("write", _write)
    g.add_node("audit_step", _audit)  # "audit" itself is a state key
    g.set_entry_point("select")
    g.add_edge("select", "extract")
    g.add_edge("extract", "write")
    g.add_edge("write", "audit_step")
    g.add_edge("audit_step", END)
    return g.compile()


async def extract_assignment_concepts(student_email: str) -> dict:
    """Run the graph for one student. Safe on every sync (content-hash
    idempotent); an LLM outage leaves failures retryable."""
    graph = build_graph()
    final = await graph.ainvoke({
        "student_email": student_email,
        "assignments": [], "course_vocab": {}, "extracted": [],
        "written": 0, "skipped": 0, "vetoed": 0, "llm_calls": 0,
        "failed": [], "audit": {}, "error": None,
    })
    return {
        "status": final.get("audit", {}).get("status", "unknown"),
        "written": final.get("written", 0),
        "skipped": final.get("skipped", 0),
        "vetoed": final.get("vetoed", 0),
        "llm_calls": final.get("llm_calls", 0),
        "failed": final.get("failed", []),
        "audit": final.get("audit", {}),
    }
