"""Quizlet decks — flip-tile multiple-choice study cards, per course.

A deck is written by Qwen ONLY from the course's own ingested material
(:LMSChunk sets under the student's :LMSCourse) — never from model weights.
Excerpts are sampled across every document in the course so the deck covers
the material, not just the first reading.

Caching follows the insights_json pattern: the deck is stored on the course
node (``c.quizlets_json``, versioned + content-hashed) so it regenerates only
when the material actually changes or the student asks for a fresh set.

Answers never leave the server: ``deal()`` hands the client question tiles
without the key; ``grade()`` settles an attempt server-side, which is what
makes the recorded attempt data trustworthy.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random

from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)

DECK_VERSION = 1
DECK_CARDS = 10          # what we ask for; thin material may yield fewer
MAX_CONTEXT = 9000       # char budget for the excerpts block
SNIPPET = 900            # per-chunk excerpt cap
PER_DOC = 4              # chunks sampled per document (spread, not leading)

CARDS_SCHEMA = {
    "type": "object",
    "properties": {
        "cards": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "q": {"type": "string"},
                    "choices": {"type": "array", "items": {"type": "string"},
                                "minItems": 4, "maxItems": 4},
                    "answer": {"type": "integer", "minimum": 0, "maximum": 3},
                    "why": {"type": "string"},
                    "source": {"type": "string"},
                },
                "required": ["q", "choices", "answer", "why", "source"],
            },
        }
    },
    "required": ["cards"],
}


def _qid(question: str) -> str:
    return hashlib.sha1(question.strip().lower().encode()).hexdigest()[:12]


def _sample_material(email: str, offering_id: str,
                     cursor: int = 0, lesson_id: str | None = None) -> tuple[str, list[str]]:
    """Excerpts sampled across the course's documents. The context budget
    only fits a handful of documents per deck, so ``cursor`` ROTATES the
    starting document (and the within-document pick offsets) — each "New
    set" walks a different stretch of the corpus until, over successive
    decks, every document has been in scope. No silent fixed cap."""
    graph = get_student_graph(email)
    lesson_filter = "AND r.lesson_id = $lid " if lesson_id else ""
    rows = graph.query(
        "MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})"
        "-[:HAS_RESOURCE]->(r:LMSResource)-[:HAS_CHUNK]->(k:LMSChunk) "
        "WHERE true " + lesson_filter +
        "RETURN r.name AS rn, k.idx AS idx, k.text AS t ORDER BY rn, idx",
        {"email": email, "off": offering_id, "lid": lesson_id or ""})
    by_doc: dict[str, list[str]] = {}
    for rn, _idx, t in rows.result_set:
        if (t or "").strip():
            by_doc.setdefault(rn or "course material", []).append(t)
    if not by_doc:
        return "", []
    doc_names = list(by_doc.keys())
    start = cursor % len(doc_names)
    rotated = doc_names[start:] + doc_names[:start]
    block, names = "", []
    for rn in rotated:
        chunks = by_doc[rn]
        if len(chunks) <= PER_DOC:
            picks = chunks
        else:
            # slide the sampling window with the cursor so repeat visits to a
            # long document quiz different passages, not the same four
            span = len(chunks) - 1
            offs = (cursor * PER_DOC) % max(len(chunks) - PER_DOC + 1, 1)
            picks = [chunks[min(offs + round(i * span / (PER_DOC - 1)), span)]
                     for i in range(PER_DOC)]
            picks = list(dict.fromkeys(picks))
        part = "\n".join(p[:SNIPPET] for p in picks)
        if len(block) + len(part) > MAX_CONTEXT and names:
            break
        names.append(rn)
        block += f"\n\n=== {rn} ===\n{part}"
    return block.strip(), names


def _cache_anchor(lesson_id: str | None) -> str:
    """Cypher anchor for where a deck lives: the course node for the whole-
    course deck, the LMSLesson node for a week/lesson deck. Same shape,
    same student-rooted path — one machine, scope is a parameter."""
    if lesson_id:
        return ("MATCH (s:Student {email:$email})-[:ENROLLED_IN]->"
                "(c:LMSCourse {lms_id:$off})-[:HAS_LESSON]->(n:LMSLesson {lms_id:$lid}) ")
    return ("MATCH (s:Student {email:$email})-[:ENROLLED_IN]->"
            "(n:LMSCourse {lms_id:$off}) ")


def _read_cached(graph, email: str, offering_id: str,
                 lesson_id: str | None = None) -> dict | None:
    rows = graph.query(
        _cache_anchor(lesson_id) + "RETURN n.quizlets_json",
        {"email": email, "off": offering_id, "lid": lesson_id or ""})
    if not rows.result_set or not rows.result_set[0][0]:
        return None
    try:
        obj = json.loads(rows.result_set[0][0])
        if isinstance(obj, dict) and obj.get("v") == DECK_VERSION and obj.get("cards"):
            return obj
    except Exception:
        pass
    return None


def read_cached_deck(email: str, offering_id: str,
                     lesson_id: str | None = None) -> dict | None:
    """Cached deck or None — never generates (used by the decks listing)."""
    return _read_cached(get_student_graph(email), email, offering_id, lesson_id)


async def get_deck(email: str, offering_id: str, refresh: bool = False,
                   lesson_id: str | None = None) -> dict:
    """The course's deck, generating (and caching) if the material changed,
    the cache is missing, or the student asked for a fresh set.

    Returns {"cards": [...], "hash": str} — cards INCLUDE answers; strip with
    deal() before sending to a client. Raises QwenError if the generation
    model is unavailable (caller reports it honestly — no fabricated deck).
    No material → {"cards": [], "reason": "no_material"}: fail closed.
    """
    graph = get_student_graph(email)
    params = {"email": email, "off": offering_id, "lid": lesson_id or ""}
    crow = graph.query(_cache_anchor(lesson_id) + "RETURN coalesce(n.quiz_cursor, 0)",
                       params).result_set
    cursor = int(crow[0][0]) if crow else 0
    material, doc_names = _sample_material(email, offering_id, cursor=cursor,
                                           lesson_id=lesson_id)
    if not material:
        return {"cards": [], "reason": "no_material"}
    mhash = hashlib.sha1(material.encode()).hexdigest()[:16]

    cached = _read_cached(graph, email, offering_id, lesson_id)
    if cached and cached.get("hash") == mhash and not refresh:
        return cached

    # a fresh deck is being generated — advance the rotation so the NEXT
    # set covers the next stretch of the corpus
    graph.query(_cache_anchor(lesson_id) + "SET n.quiz_cursor = $n",
                {**params, "n": cursor + 1})

    meta = graph.query(
        "MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off}) "
        "RETURN c.title", {"email": email, "off": offering_id})
    title = meta.result_set[0][0] if meta.result_set else "this course"

    from app.qwen import chat_json  # QwenError propagates to the API layer
    sys = ('/no_think Output ONLY {"cards":[{"q":"...","choices":["...","...","...","..."],'
           '"answer":0,"why":"...","source":"..."}]}. '
           f"Write EXACTLY {DECK_CARDS} multiple-choice study questions on THIS course's "
           "material. HARD RULES: every question must be answerable from the excerpts "
           "alone — never from outside knowledge; exactly 4 choices with exactly one "
           "correct; distractors plausible but clearly wrong per the material; no two "
           "questions on the same point. q: the question, plain and specific. answer: the "
           "0-based index of the correct choice. why: one sentence stating where the "
           "material settles it, in the material's own terms. source: the document name "
           "the question comes from — one of the === names given. Mix recall and "
           "understanding. Never ask about formatting, page numbers, file names, or "
           "syllabus mechanics.")
    user = (f"COURSE: {title}\n\nMATERIAL EXCERPTS (grouped by document):\n{material}\n\n"
            f"Produce the cards JSON.")
    out = await chat_json([{"role": "system", "content": sys},
                           {"role": "user", "content": user}],
                          max_tokens=2400, temperature=0.4, schema=CARDS_SCHEMA)

    cards = []
    for c in (out.get("cards") or [])[:DECK_CARDS + 2]:
        q = (c.get("q") or "").strip()
        choices = [str(x).strip() for x in (c.get("choices") or []) if str(x).strip()]
        ans = c.get("answer")
        if not q or len(choices) != 4 or not isinstance(ans, int) or not 0 <= ans <= 3:
            continue
        qid = _qid(q)
        correct_text = choices[ans]
        # deterministic per-question shuffle so the key isn't always sitting at A
        random.Random(qid).shuffle(choices)
        cards.append({
            "qid": qid, "q": q, "choices": choices,
            "answer": choices.index(correct_text),
            "why": (c.get("why") or "").strip(),
            "source": (c.get("source") or "").strip() or (doc_names[0] if doc_names else ""),
        })
    if len(cards) < 4:
        logger.warning("[quizlets] deck for %s came back thin (%d cards) — not caching",
                       offering_id, len(cards))
        return {"cards": [], "reason": "generation_thin"}

    deck = {"v": DECK_VERSION, "hash": mhash, "cards": cards}
    try:
        graph.query(
            _cache_anchor(lesson_id) + "SET n.quizlets_json=$j",
            {**params, "j": json.dumps(deck)})
    except Exception as e:
        logger.warning("[quizlets] deck cache write failed: %s", e)
    return deck


def deal(deck: dict) -> list[dict]:
    """Client-safe tiles: the key (answer/why) stays server-side until graded."""
    return [{"qid": c["qid"], "q": c["q"], "choices": c["choices"],
             "source": c.get("source", "")} for c in deck.get("cards", [])]


def grade(email: str, offering_id: str, qid: str, choice: int,
          lesson_id: str | None = None) -> dict | None:
    """Settle an attempt against the cached deck. None → unknown card
    (deck was regenerated since it was dealt); caller fails closed."""
    deck = read_cached_deck(email, offering_id, lesson_id)
    if not deck:
        return None
    card = next((c for c in deck["cards"] if c["qid"] == qid), None)
    if card is None or not isinstance(choice, int) or not 0 <= choice < len(card["choices"]):
        return None
    return {"correct": choice == card["answer"], "answer": card["answer"],
            "why": card.get("why", ""), "source": card.get("source", ""),
            "question": card["q"], "chosen_text": card["choices"][choice]}
