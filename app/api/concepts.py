"""Concept API — first-class semantic primitives.

The v5 UX treats `:LMSConcept` as a navigable thing (left rail "// concepts"
section, per-concept view, per-concept chat). These endpoints power that:

  GET  /api/concepts/list                 → dock entries (top weak/open)
  GET  /api/concepts/{name_key}           → full concept page
  POST /api/concepts/{name_key}/chat      → grounded chat over concept-relevant chunks

Identity:
  Concepts are keyed by `name_key` (lowercase normalised name) per the
  course-graph writer. `name_key` is URL-safe-ish (lowercase letters + spaces).
  The frontend URL-encodes it; routes match against it directly.

Retrieval pattern:
  We resolve "what chunks are relevant to this concept?" via two paths:
    1. MENTIONS edges from :LMSResource → :LMSConcept (built by the extractor
       when Qwen surfaced the concept while reading a resource).
    2. Substring match on chunk text — covers concepts the extractor named
       but didn't anchor with a MENTIONS edge.
  Top-K by cosine to the question embedding (MiniLM 384-d, same dim the
  chunks were embedded with).

Semantic-layer invariant (see feedback_semantic_layer_no_externals memory):
  Every concept answer must cite OUR material — never link out, never
  reference content that isn't already in :LMSChunk. The chat path falls
  back to "no indexed material yet" only when we genuinely have nothing.
"""

from __future__ import annotations

import logging
import math
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.auth_utils import get_session_email
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)
router = APIRouter()


def _student_email(request: Request) -> str:
    email = get_session_email(request)
    if not email:
        raise HTTPException(401, "Not authenticated")
    return email


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb) if na and nb else 0.0


# ─── /api/concepts/list ─────────────────────────────────────────────────────


@router.get("/concepts/list")
async def list_concepts(request: Request, limit: int = 12):
    """Top N concepts the student is exploring, sorted by a yield signal:
    (weakness × recency × breadth). The dock renders this.

    Weak heuristic: concept appears in a graded item where the student
    scored <80% — or where the item still has a feedback string. Since
    `:LMSGrade` doesn't directly link to `:LMSConcept`, we approximate
    by string-matching the concept name against graded item names. Good
    enough for v1; future iteration can extract concept→grade edges
    explicitly during Qwen synthesis.
    """
    email = _student_email(request)
    graph = get_student_graph(email)

    res = graph.query(
        """
        MATCH (k:LMSConcept {student_email: $email})
        OPTIONAL MATCH (r:LMSResource)-[:MENTIONS]->(k)
        WITH k, count(DISTINCT r) AS breadth
        RETURN k.name AS name, k.name_key AS key,
               k.description AS description,
               k.course_lms_id AS course_lms_id,
               coalesce(k.mention_count, 0) AS mention_count,
               breadth,
               k.last_seen_at AS last_seen_at
        ORDER BY (coalesce(k.mention_count, 0) + breadth) DESC,
                 k.last_seen_at DESC
        LIMIT $limit
        """,
        {"email": email, "limit": int(limit)},
    )

    # Map course_lms_id → course code for nicer dock labels
    course_map: dict[str, dict] = {}
    try:
        c_res = graph.query(
            "MATCH (c:LMSCourse) RETURN c.lms_id, c.code, c.title",
            {},
        )
        for row in c_res.result_set:
            course_map[row[0]] = {"code": row[1], "title": row[2]}
    except Exception:
        pass

    concepts: list[dict] = []
    for row in res.result_set:
        name, key, desc, course_lms_id, mc, breadth, last_seen = row
        course = course_map.get(course_lms_id, {})
        score = int(mc or 0) + int(breadth or 0)
        # Weak signal: concept matches a graded item the student lost
        # points on. Bound the scan to that course's grades for speed.
        is_weak = False
        try:
            if course_lms_id and name:
                weak_res = graph.query(
                    """
                    MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
                    WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($name)
                      AND g.points_possible IS NOT NULL
                      AND toFloat(g.points_earned) / toFloat(g.points_possible) < 0.8
                    RETURN count(g)
                    """,
                    {"cid": course_lms_id, "name": (name or "").split()[0]},
                )
                if weak_res.result_set and int(weak_res.result_set[0][0] or 0) > 0:
                    is_weak = True
        except Exception:
            pass

        concepts.append({
            "key": key,
            "name": name,
            "description": (desc or "").strip(),
            "course_code": course.get("code"),
            "course_title": course.get("title"),
            "course_lms_id": course_lms_id,
            "mention_count": int(mc or 0),
            "resource_breadth": int(breadth or 0),
            "score": score,
            "weak": is_weak,
            "last_seen_at": str(last_seen) if last_seen else None,
        })

    # Weak concepts surface first (the student is bleeding points there);
    # within each weakness bucket, keep the score+recency order from the
    # query.
    concepts.sort(key=lambda c: (0 if c["weak"] else 1, -c["score"]))
    return {"concepts": concepts, "count": len(concepts)}


# ─── /api/concepts/{name_key} ─────────────────────────────────────────────


@router.get("/concepts/{name_key:path}")
async def get_concept(name_key: str, request: Request):
    """Concept page payload via the ConceptDeepDive LangGraph.

    Idempotent: keyed by (student_email, concept_key). Re-opening the
    same concept hits the Mongo checkpoint and returns the same payload
    without re-querying. Read-only against the student's FalkorDB graph.

    The procedural composer that used to live here is parked at
    /api/concepts/{name_key}/_legacy as a rollback. Don't call from
    the dashboard.
    """
    email = _student_email(request)
    nk = (name_key or "").strip()
    if not nk:
        raise HTTPException(400, "Empty concept key")
    # /_legacy carved off below — anything with a `/_legacy` suffix
    # falls through to the inline composer for rollback testing.
    if nk.endswith("/_legacy"):
        nk = nk[: -len("/_legacy")]
        return await _get_concept_legacy(nk, email)
    from app.concepts.concept_deepdive_graph import run_concept_graph
    payload = await run_concept_graph(email, nk)
    if not payload:
        raise HTTPException(404, "Concept not found")
    return payload


async def _get_concept_legacy(name_key: str, email: str) -> dict:
    """LEGACY inline composer — kept ONLY as one-step rollback."""
    nk = name_key
    graph = get_student_graph(email)

    # Resolve the concept node + its course.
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
        raise HTTPException(404, "Concept not found")
    name, desc, mc, last_seen, course_lms_id, code, course_title = res.result_set[0]

    # Pins — graded items whose item_name contains the concept name (best
    # we can do without a direct LMSGrade → LMSConcept edge). Use just the
    # first significant word of the concept so we don't miss matches like
    # "Modus Tollens" vs "modus_tollens" vs "Modus Tollens (mt)".
    pin_seed = (name or "").split()[0] if name else ""
    pins: list[dict] = []
    if pin_seed:
        try:
            pin_res = graph.query(
                """
                MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
                WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
                RETURN g.item_name, g.points_earned, g.points_possible, g.letter_grade
                ORDER BY g.last_crawled_at DESC LIMIT 6
                """,
                {"cid": course_lms_id, "seed": pin_seed},
            )
            for row in pin_res.result_set:
                item, pe, pp, letter = row
                try:
                    pct = 100.0 * float(pe) / float(pp) if pp else None
                except Exception:
                    pct = None
                pins.append({
                    "kind": "grade",
                    "item": item,
                    "earned": pe, "possible": pp,
                    "letter": letter,
                    "pct": round(pct, 1) if pct is not None else None,
                    "weak": (pct is not None and pct < 80),
                })
        except Exception as e:
            logger.debug("pin lookup failed for %s: %s", name, e)

    # Pull top chunks mentioning the concept — same shape syllabus/course
    # chat uses. Returns at most 12 to keep the page tight; chat uses its
    # own retrieval against a wider pool.
    chunks: list[dict] = []
    try:
        ch_res = graph.query(
            """
            MATCH (r:LMSResource)-[:MENTIONS]->(k:LMSConcept {student_email: $email, name_key: $nk})
            MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
            RETURN ch.id, ch.text, r.title, r.url
            LIMIT 24
            """,
            {"email": email, "nk": nk},
        )
        for row in ch_res.result_set:
            chunks.append({
                "id": row[0],
                "text": row[1] or "",
                "source_title": row[2],
                "source_url": row[3],
            })
    except Exception as e:
        logger.debug("chunk lookup failed for %s: %s", name, e)

    # Textbook quote — pick the longest single chunk's lead paragraph as
    # a best-effort "from the textbook" surface. Future iteration: route
    # through Qwen to extract the cleanest definition-style passage.
    textbook_quote = None
    if chunks:
        best = max(chunks, key=lambda c: len(c["text"] or ""))
        para = (best["text"] or "").split("\n\n")[0].strip()
        if para and len(para) > 60:
            textbook_quote = {
                "text": para[:600],
                "source_title": best.get("source_title"),
            }

    return {
        "concept": {
            "key": nk,
            "name": name,
            "tagline": (desc or "").strip(),
            "mention_count": int(mc or 0),
            "last_seen_at": str(last_seen) if last_seen else None,
        },
        "course": {
            "lms_id": course_lms_id,
            "code": code,
            "title": course_title,
        },
        "pins": pins,
        "textbook_quote": textbook_quote,
        "indexed_chunks": len(chunks),
        # "what to do next" — three canonical nudges. The student picks
        # one and the corresponding chat suggestion fires.
        "nudges": [
            {"kind": "drill",         "name": "five clean problems",
             "frame": "Quick-drill the rule against fresh examples. ~10 min, you write the conclusion, I check.",
             "chat_seed": f"Drill me on {name} — five fresh problems, one at a time."},
            {"kind": "apply",         "name": f"use it where it matters",
             "frame": f"Find this in your current work. We open whatever pset / assignment / reading uses {name} next and solve through it together.",
             "chat_seed": f"Where does {name} show up in my upcoming work? Walk me through one."},
            {"kind": "differentiate", "name": "vs. the lookalike",
             "frame": "Side-by-side with the concept it's most often confused with. Once you see the difference you stop bleeding points.",
             "chat_seed": f"What concept is {name} most often confused with, and how do I tell them apart?"},
        ],
    }


# ─── POST /api/concepts/{name_key}/chat ───────────────────────────────────


class ConceptChatRequest(BaseModel):
    question: str
    history: list[dict] | None = None
    top_k: int = 8


@router.post("/concepts/{name_key:path}/chat")
async def chat_concept(name_key: str, body: ConceptChatRequest, request: Request):
    """Grounded chat scoped to a concept. Retrieval pool = chunks of any
    resource that MENTIONS this concept, across the student's whole
    enrolled-course graph (a concept that spans courses still answers
    from all of them).

    Embedding: local MiniLM 384-d (matches chunk dims — same fix as the
    syllabus chat).
    """
    from app.graph.embedder import embed_text
    from app.qwen import chat_json, QwenError

    email = _student_email(request)
    question = (body.question or "").strip()
    if not question:
        raise HTTPException(400, "Empty question")
    graph = get_student_graph(email)

    # Resolve concept (case-sensitive on name_key; the dock sends what the
    # graph wrote so it matches).
    meta = graph.query(
        """
        MATCH (k:LMSConcept {student_email: $email, name_key: $nk})
        OPTIONAL MATCH (c:LMSCourse) WHERE c.lms_id = k.course_lms_id
        RETURN k.name, c.code, c.title
        LIMIT 1
        """,
        {"email": email, "nk": name_key},
    )
    if not meta.result_set:
        raise HTTPException(404, "Concept not found")
    concept_name, course_code, course_title = meta.result_set[0]

    chunks_res = graph.query(
        """
        MATCH (r:LMSResource)-[:MENTIONS]->(k:LMSConcept {student_email: $email, name_key: $nk})
        MATCH (r)-[:HAS_CHUNK]->(ch:LMSChunk)
        WHERE ch.embedding IS NOT NULL
        RETURN ch.id, ch.text, ch.embedding, r.title
        """,
        {"email": email, "nk": name_key},
    )
    candidates = [
        {"id": x[0], "text": x[1] or "", "embedding": x[2] or [],
         "source_title": x[3]}
        for x in chunks_res.result_set
    ]

    # Side-loaded context: signals that don't live in chunks but still
    # belong to this concept's story — graded items whose name matches
    # the concept seed, related concepts that cluster with it, and any
    # announcement that mentions it by name. Without this the concept
    # chat dead-ends on chunk-only retrieval for early-term concepts.
    aux_blocks: list[str] = []
    seed = (concept_name or "").split()[0] if concept_name else ""

    # Graded items matching the concept seed (in this concept's course)
    if seed:
        try:
            # Resolve the concept's course_lms_id for grade scoping
            cs = graph.query(
                "MATCH (k:LMSConcept {student_email: $email, name_key: $nk}) "
                "RETURN k.course_lms_id LIMIT 1",
                {"email": email, "nk": name_key},
            ).result_set
            course_lms_id = cs[0][0] if cs and cs[0][0] else None
        except Exception:
            course_lms_id = None
        if course_lms_id:
            try:
                g_rows = graph.query(
                    """
                    MATCH (c:LMSCourse {lms_id: $cid})-[:HAS_GRADE]->(g:LMSGrade)
                    WHERE toLower(coalesce(g.item_name, "")) CONTAINS toLower($seed)
                      AND g.points_possible IS NOT NULL
                    RETURN g.item_name, g.points_earned, g.points_possible, g.letter_grade
                    ORDER BY g.last_crawled_at DESC LIMIT 6
                    """,
                    {"cid": course_lms_id, "seed": seed},
                ).result_set
                if g_rows:
                    lines = []
                    for item, pe, pp, letter in g_rows:
                        try:
                            pct = f"{round(100.0 * float(pe) / float(pp), 1)}%" if pp else "—"
                        except Exception:
                            pct = "—"
                        lines.append(f"- {item or '(item)'}: {pe}/{pp} ({pct})"
                                     + (f" [{letter}]" if letter else ""))
                    aux_blocks.append(
                        f"[Graded items tied to {concept_name!r}]\n"
                        + "\n".join(lines)
                    )
            except Exception:
                pass

    # Cluster: related concepts that share MENTIONING resources.
    try:
        rc_rows = graph.query(
            """
            MATCH (r:LMSResource)-[:MENTIONS]->(k:LMSConcept {student_email: $email, name_key: $nk})
            MATCH (r)-[:MENTIONS]->(other:LMSConcept)
            WHERE other.name_key <> $nk
              AND other.student_email = $email
            WITH other, count(DISTINCT r) AS shared
            RETURN other.name, shared
            ORDER BY shared DESC LIMIT 6
            """,
            {"email": email, "nk": name_key},
        ).result_set
        if rc_rows:
            lines = [f"- {nm} (shares {s} material{'s' if s != 1 else ''} with {concept_name})"
                     for nm, s in rc_rows if nm]
            if lines:
                aux_blocks.append(
                    "[Concepts that cluster with this one]\n" + "\n".join(lines)
                )
    except Exception:
        pass

    # Announcements that name the concept by its seed
    if seed:
        try:
            a_rows = graph.query(
                """
                MATCH (c:LMSCourse)-[:HAS_ANNOUNCEMENT]->(an:LMSAnnouncement)
                WHERE toLower(coalesce(an.title, "")) CONTAINS toLower($seed)
                   OR toLower(coalesce(an.body, "")) CONTAINS toLower($seed)
                RETURN c.code, an.title, an.body, an.posted_at
                ORDER BY an.posted_at DESC LIMIT 4
                """,
                {"seed": seed},
            ).result_set
            if a_rows:
                lines = []
                for code, t, b, d in a_rows:
                    snip = ((b or "").replace("\n", " ").strip())[:240]
                    lines.append(f"- [{code or '?'}] ({d or '?'}) {t or '(untitled)'}"
                                 + (f": {snip}" if snip else ""))
                aux_blocks.append(
                    "[Announcements that mention this concept]\n" + "\n".join(lines)
                )
        except Exception:
            pass

    aux_context = "\n\n".join(aux_blocks)

    if not candidates and not aux_blocks:
        from app.chat.fallback_synthesis import synthesize_fallback_answer
        synth = await synthesize_fallback_answer(
            student_email=email, surface="concept", question=question,
            signals={
                "chunks_count": 0, "announcements_count": 0,
                "grades_count": 0, "upcoming_count": 0,
                "course_title": course_title, "course_code": course_code,
                "concept_name": concept_name,
                "all_zero": True,
            },
        )
        return {
            "answer": synth or "",
            "citations": [],
            "context_used": 0,
            "concept": {"name": concept_name, "key": name_key,
                        "course_code": course_code, "course_title": course_title},
        }

    from app.chat.retrieval_query import compose_retrieval_query
    qvec = embed_text(compose_retrieval_query(question, body.history))
    if candidates:
        for c in candidates:
            c["score"] = _cosine(qvec, c["embedding"])
        candidates.sort(key=lambda x: x["score"], reverse=True)
        top = candidates[: body.top_k]
    else:
        top = []  # answer purely from aux signals

    chunk_context = "\n\n".join(
        f"[Source: {c['source_title'] or 'resource'}]\n{c['text'][:1800]}"
        for c in top if c["text"]
    )
    context = "\n\n".join(s for s in [chunk_context, aux_context] if s)
    system = (
        "/no_think\n"
        "You are a study coach focused on ONE concept. The context "
        "below may include reading/lecture passages, graded items tied "
        "to this concept, related concepts that cluster with it, and "
        "professor announcements that mention it — use ALL of them. "
        "Cite the source / item / announcement where it adds meaning. "
        "If the context truly doesn't cover the question, say so "
        "plainly and suggest what to look up next.\n\n"
        "FORMATTING (critical for readability):\n"
        "- Break the answer into 2-4 short paragraphs separated by a "
        "  blank line.  No paragraph longer than ~3 sentences.\n"
        "- Lead with the direct answer, then ground it in the context, "
        "  then end with a concrete next step.\n"
        "- Use a markdown bullet list when enumerating 3+ items.\n"
        "- Use **bold** sparingly for the 1-2 phrases that matter most.\n"
        "- Use \\n\\n (literal blank lines in the JSON string) between "
        "  paragraphs.\n\n"
        "Output ONLY a JSON object: {\"answer\": \"...\"}."
    )
    user_payload = (
        f"Concept: {concept_name}\n"
        f"Course: {course_code or '?'} ({course_title or '?'})\n\n"
        f"Retrieved context:\n---\n{context}\n---\n\n"
        f"Student question: {question}\n\n"
        "Reply with: {\"answer\": \"...\"}"
    )
    messages = [{"role": "system", "content": system}]
    for h in (body.history or [])[-6:]:
        if h.get("role") in ("user", "assistant") and h.get("content"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": user_payload})

    try:
        result = await chat_json(messages, max_tokens=700)
        answer = (result.get("answer") or "(empty)").strip()
    except QwenError as e:
        raise HTTPException(503, f"Qwen error: {e}")
    except Exception as e:
        logger.exception("concept chat generation failed")
        raise HTTPException(500, f"Generation failed: {e}")

    return {
        "answer": answer,
        "citations": [
            {"chunk_id": c["id"], "title": c["source_title"],
             "preview": (c["text"] or "")[:240], "score": round(c["score"], 4)}
            for c in top
        ],
        "context_used": len(top) + len(aux_blocks),
        "concept": {"name": concept_name, "key": name_key,
                    "course_code": course_code, "course_title": course_title},
    }
