"""populi_doc_chat_langgraph
===========================

Grounded chat over **one** downloaded course document. The LLM sees only
excerpts retrieved from that single ``:LMSResource``'s ``:LMSChunk`` set — it
cannot pull from other documents, other courses, or its own weights for facts.

Graph:  retrieve ─▶ generate ─▶ END

  retrieve   If the local Qwen3-Embedding-8B (:8002) is resident, embed the
             question (4096-d, query-instruct) and KNN-search the chunk index,
             then filter to *this* resource under *this* student (belt: the
             match is anchored at the Student root). If the embedder is not
             resident (single-4090: it may be swapped out for the chat model),
             fall back to the document's leading chunks so the feature still
             answers small docs — flagged honestly as ``lexical`` grounding.
  generate   Answer strictly from the retrieved excerpts, with [#idx] citations;
             if the answer isn't in them, say so — never fabricate.

Student isolation (schema hard rule) holds two ways: the physical per-student
FalkorDB graph, and every query here starting from ``(:Student {email})``.
"""
from __future__ import annotations

import logging
import re as _re
from typing import Optional, TypedDict

from langgraph.graph import END, StateGraph

from app.populi.embed_materials import EMBED_DIM, embed_texts, embedder_ready
from app.populi.gpu_swap import ensure_mode
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)

TOP_K = 6
KNN_FETCH = 80          # over-fetch, then filter to the one resource
LEX_K = 8               # keyword-fallback matches to keep
FULL_DOC_CHARS = 27000  # docs at/under this are passed whole (no retrieval miss)

_STOP = {
    "the", "and", "for", "are", "but", "not", "you", "all", "any", "can", "her",
    "was", "one", "our", "out", "his", "has", "had", "how", "what", "why", "who",
    "does", "did", "this", "that", "with", "from", "have", "them", "they", "will",
    "into", "than", "then", "when", "were", "been", "being", "about", "which",
    "mean", "meant", "means", "explain", "define", "definition", "document",
}


def _terms(question: str) -> tuple[list[str], list[str]]:
    """Content unigrams + adjacent bigrams from the question (for keyword rank)."""
    words = _re.findall(r"[a-z0-9]+", (question or "").lower())
    content = [w for w in words if len(w) >= 3 and w not in _STOP]
    uni = list(dict.fromkeys(content))
    bi = [f"{content[i]} {content[i+1]}" for i in range(len(content) - 1)]
    return uni, list(dict.fromkeys(bi))


class DocChatState(TypedDict):
    student_email: str
    file_id: str
    question: str
    history: list         # prior turns [{role:'user'|'assistant', content}]
    deep: bool            # True → swap the card to the embedder for semantic KNN
    doc_name: str
    passages: list        # [{idx, text, score}]
    grounding: str        # full-document | semantic | lexical | none
    answer: str
    error: Optional[str]


def _retrieval_text(question: str, history: list) -> str:
    """What to retrieve on. A contentless follow-up ("can you explain?",
    "why?", "tell me more") carries no terms of its own — borrow the topic
    from the last real user question so it retrieves the SAME passages the
    conversation is about, instead of falling back to the doc's opening."""
    uni, _ = _terms(question)
    if len(uni) >= 2:
        return question
    prev = ""
    for m in reversed(history or []):
        if m.get("role") == "user" and (m.get("content") or "").strip() != question.strip():
            u2, _ = _terms(m.get("content") or "")
            if u2:
                prev = m["content"]
                break
    return (prev + " " + question).strip() if prev else question


def _anchor(email):
    return ("MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)"
            "-[:HAS_RESOURCE]->(:LMSResource {lms_id:$fid})-[:HAS_CHUNK]->")


async def _retrieve(state: DocChatState, config) -> dict:
    email, fid = state["student_email"], state["file_id"]
    graph = get_student_graph(email)
    # Prove the resource belongs to this student + resolve name/size.
    meta = graph.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)
              -[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid})
        RETURN r.name, coalesce(r.chunk_count,0)
        """, {"email": email, "fid": fid})
    if not meta.result_set:
        return {"passages": [], "grounding": "none", "doc_name": "",
                "error": "Document not found for this student."}
    doc_name = meta.result_set[0][0] or "this document"

    # All chunks for this doc (ordered) — one Student-anchored read.
    allc = graph.query(
        _anchor(email) + "(k:LMSChunk) WHERE coalesce(k.quality,'') <> 'unreadable' "
        "RETURN k.idx AS idx, k.text AS text ORDER BY k.idx ASC",
        {"email": email, "fid": fid})
    chunks = [{"idx": i, "text": t or "", "score": None} for i, t in allc.result_set]
    if not chunks:
        return {"passages": [], "grounding": "none", "doc_name": doc_name,
                "error": "This document has no embedded text yet."}

    # (1) Small doc → pass the WHOLE thing. No retrieval, nothing can be missed,
    #     and no GPU swap (generation model can answer directly).
    total = sum(len(c["text"]) for c in chunks)
    if total <= FULL_DOC_CHARS:
        return {"passages": chunks, "grounding": "full-document", "doc_name": doc_name}

    # Conversation-aware retrieval query (follow-ups inherit the prior topic).
    rtext = _retrieval_text(state["question"], state.get("history"))

    # (2) Big doc + explicit "deep search" → semantic. Swap the card to the
    #     embedder on demand (~90s), embed the query (4096-d), KNN over THIS
    #     doc's chunks. Only on demand — every-query auto-swap is too slow.
    if state.get("deep"):
      swap = await ensure_mode("embed")
      if swap.get("ready") and await embedder_ready():
        try:
            qv = (await embed_texts([rtext], is_query=True))[0]
            res = graph.query(
                """
                CALL db.idx.vector.queryNodes('LMSChunk','embedding',$fetch, vecf32($qv))
                     YIELD node, score
                MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(:LMSCourse)
                      -[:HAS_RESOURCE]->(:LMSResource {lms_id:$fid})-[:HAS_CHUNK]->(node)
                WHERE coalesce(node.quality,'') <> 'unreadable'
                RETURN node.idx AS idx, node.text AS text, score
                ORDER BY score ASC LIMIT $k
                """,
                {"email": email, "fid": fid, "qv": qv, "fetch": KNN_FETCH, "k": TOP_K})
            passages = [{"idx": i, "text": t, "score": s} for i, t, s in res.result_set]
            if passages:
                return {"passages": passages, "grounding": "semantic", "doc_name": doc_name}
        except Exception as e:
            logger.warning("[doc chat] semantic retrieve failed, keyword fallback: %s", e)

    # (3) Embedder unavailable → keyword search over ALL chunks (not leading ones).
    uni, bi = _terms(rtext)
    if uni:
        res = graph.query(
            _anchor(email) + """(k:LMSChunk)
            WHERE coalesce(k.quality,'') <> 'unreadable'
            WITH k, toLower(k.text) AS lt
            WITH k, size([t IN $uni WHERE lt CONTAINS t]) AS u,
                    size([b IN $bi  WHERE lt CONTAINS b]) AS b2
            WITH k, u + 3*b2 AS score WHERE score > 0
            RETURN k.idx AS idx, k.text AS text, score ORDER BY score DESC LIMIT $k
            """, {"email": email, "fid": fid, "uni": uni, "bi": bi, "k": LEX_K})
        passages = [{"idx": i, "text": t, "score": s} for i, t, s in res.result_set]
        if passages:
            return {"passages": passages, "grounding": "lexical", "doc_name": doc_name}

    # (4) Nothing matched → leading chunks so the model still has context.
    return {"passages": chunks[:LEX_K], "grounding": "lexical", "doc_name": doc_name}


async def _generate(state: DocChatState, config) -> dict:
    from app.qwen import chat, QwenError
    passages = state.get("passages") or []
    if not passages:
        return {"answer": "I don't have this document's text embedded yet, so I "
                          "can't answer from it. Try re-syncing the course materials.",
                "grounding": state.get("grounding", "none")}
    # Swap the card back to the chat model on demand (no-op if already resident).
    await ensure_mode("chat")
    context = "\n\n".join(f"[#{p['idx']}] {p['text']}" for p in passages)
    whole = state.get("grounding") == "full-document"
    scope = ("the FULL text of" if whole else "excerpts from")
    # Enrichment overlay — off in secular deployments (PATRISTICS_ENABLED=0), so
    # the assistant stays agnostic to the material.
    from app.patristics.context import patristic_overlay
    pat_block, _pat = await patristic_overlay(state.get("question") or "", k=4)
    pat_clause = (
        "You MAY draw on the SHARED PATRISTICS CONTEXT to connect the reading to the "
        "Church Fathers, citing any you use with its exact label; never fabricate a "
        "Father or quote. " if pat_block else "")
    system = (
        f"You are Accelerator, a study companion in an ongoing conversation about the "
        f"document \"{state.get('doc_name') or 'this document'}\". The numbered "
        f"passages below (from {scope} the document) are your authoritative source "
        f"for facts ABOUT THIS DOCUMENT — do not invent details about it. Use the "
        f"prior conversation only to understand what the current question refers to "
        f"(e.g. 'explain that', 'why?'). When the question asks you to explain or "
        f"expand on your last answer, do so using these passages — do NOT refuse for "
        f"lack of a new keyword. Cite document passages as [#idx]. "
        f"{pat_clause}"
        f"Only if the passages genuinely lack the answer, say so plainly. Be concise.\n\n"
        f"PASSAGES:\n{context}"
        + (f"\n\n{pat_block}" if pat_block else "")
    )
    msgs = [{"role": "system", "content": system}]
    for m in (state.get("history") or [])[-6:]:
        role, content = m.get("role"), (m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            msgs.append({"role": role, "content": content[:2000]})
    msgs.append({"role": "user", "content": state["question"]})
    try:
        answer = await chat(msgs, max_tokens=700, temperature=0.2)
    except QwenError as e:
        logger.warning("[doc chat] generation LLM unavailable: %s", e)
        return {"answer": "", "error": "generation_model_down",
                "grounding": state.get("grounding")}
    return {"answer": (answer or "").strip(), "grounding": state.get("grounding")}


async def _video_insights(graph, student_email: str, file_id: str,
                          name: str | None, video_id: str) -> list[dict]:
    """Key points for a YouTube reading, each anchored to a REAL timestamp
    (``t`` seconds) copied from the transcript markers — the reader's bullets
    highlight in sync with playback and seek on tap. Cached v3 on the node.
    No transcript → [] (the reader says so; nothing is invented)."""
    import json as _json
    from app.populi.video_ingest import load_segments
    segs_doc = await load_segments(student_email, file_id)
    segments = (segs_doc or {}).get("segments") or []
    if not segments:
        return []
    duration = segs_doc.get("duration") or (
        segments[-1]["start"] + segments[-1].get("dur", 0))
    # ~12 windows sampled across the whole video, each excerpt time-stamped so
    # the model can only cite moments that exist.
    n = max(1, len(segments) // 12)
    text = ""
    for i in range(0, len(segments), n):
        window = segments[i:i + n]
        start = window[0]["start"]
        stamp = f"[{int(start // 60):02d}:{int(start % 60):02d} = t {int(start)}]"
        body = " ".join(s["text"] for s in window)[:900]
        if len(text) >= 8000:
            break
        text += f"\n\n{stamp} {body}"
    from app.patristics.context import patristic_overlay
    pat_block, _ = await patristic_overlay(text[:1000], k=3)
    from app.qwen import chat_json, QwenError
    sys = ('/no_think Output ONLY {"points":[{"label":"...","question":"...","t":<int>}]}. '
           "Extract the 5 KEY POINTS of THIS video lecture, in the order it makes them. "
           "label: the point as one short assertive sentence (6-12 words) in the "
           'speaker\'s own terms — a claim or fact, never a topic ("X causes Y", not '
           '"About X"). question: what a student who taps that point wants opened up — '
           "answerable from the transcript alone. t: the second the video makes this "
           "point — COPY the t value from the nearest [mm:ss = t N] marker; never "
           "invent a number. If a point genuinely echoes the Fathers in the shared "
           "context, fold that echo into its question. No generic points.")
    user = (f'VIDEO: {name or video_id}\n\n'
            f'TRANSCRIPT (sampled across the whole video, with time markers):{text}\n\n'
            f'SHARED PATRISTICS CONTEXT:\n{pat_block or "(none available)"}\n\n'
            f'Produce the points JSON.')
    try:
        out = await chat_json([{"role": "system", "content": sys},
                               {"role": "user", "content": user}],
                              max_tokens=800, temperature=0.3)
    except QwenError as e:
        logger.warning("[video key points] model unavailable: %s", e)
        return []
    marker_ts = {int(s["start"]) for s in segments}
    pts = []
    for x in (out.get("points") or []):
        q = (x.get("question") or "").strip()
        if not q:
            continue
        try:
            t = max(0, min(int(x.get("t") or 0), int(duration)))
        except (TypeError, ValueError):
            t = 0
        # Snap to the nearest real segment start — grounded seeks only.
        t = min(marker_ts, key=lambda m: abs(m - t)) if marker_ts else 0
        pts.append({"label": (x.get("label") or "").strip(), "question": q, "t": t})
    pts = pts[:5]
    if pts:
        try:
            graph.query(
                "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse)"
                "-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid}) SET r.insights_json=$j",
                {"e": student_email, "fid": file_id,
                 "j": _json.dumps({"v": 3, "points": pts})})
        except Exception:
            pass
    return pts


async def generate_insights(student_email: str, file_id: str, refresh: bool = False) -> list[dict]:
    """The document's KEY POINTS as clickable drill-ins. Each label states a real
    claim the paper makes (in the paper's own terms, in the paper's order); its
    question sends the student into that point's reasoning and evidence. Chunks
    are sampled across the WHOLE document — papers land their points in the body
    and conclusion, not the intro. Cached (versioned) on the resource node; a v1
    prompt-style cache regenerates as key points on next view."""
    import json as _json
    graph = get_student_graph(student_email)
    meta = graph.query(
        "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse)"
        "-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid}) "
        "RETURN r.name, r.insights_json, r.video_id",
        {"e": student_email, "fid": file_id})
    if not meta.result_set:
        return []
    name, cached, video_id = meta.result_set[0]
    want_v = 3 if video_id else 2  # video points carry a timestamp
    if cached and not refresh:
        try:
            obj = _json.loads(cached)
            if isinstance(obj, dict) and obj.get("v") == want_v and obj.get("points"):
                return obj["points"]
        except Exception:
            pass
    if video_id:
        return await _video_insights(graph, student_email, file_id, name, video_id)
    rows = graph.query(
        _anchor(student_email) + "(k:LMSChunk) RETURN k.text AS t ORDER BY k.idx ASC",
        {"email": student_email, "fid": file_id})
    texts = [t or "" for (t,) in rows.result_set]
    if not any(t.strip() for t in texts):
        # Not embedded yet (fresh link readings, new files) — key points must
        # not wait for the embed window: extract straight from the stored bytes.
        try:
            from app.populi.embed_materials import chunk_text, extract_text
            from app.populi.materials import open_material
            got = await open_material(student_email, file_id)
            if got:
                data, gname, ctype = got
                texts = chunk_text(extract_text(data, gname or "", ctype or ""))
        except Exception as e:
            logger.warning("[doc key points] byte-extract fallback failed: %s", e)
    if not any(t.strip() for t in texts):
        return []
    picks = (texts if len(texts) <= 10
             else [texts[round(i * (len(texts) - 1) / 9)] for i in range(10)])
    text = ""
    for t in picks:
        if len(text) >= 8000:
            break
        text += ("\n\n" if text else "") + t[:1200]
    from app.patristics.context import patristic_overlay
    pat_block, _ = await patristic_overlay(text[:1000], k=3)
    from app.qwen import chat_json, QwenError
    sys = ('/no_think Output ONLY {"points":[{"label":"...","question":"..."}]}. '
           "Extract the 5 KEY POINTS of THIS document — the main claims or steps of its "
           "argument, in the order the paper makes them. label: the point itself as one short "
           "assertive sentence (6-12 words) in the paper's own terms — a claim, never a topic "
           '("X causes Y", not "About X"). question: what a student who taps that point wants '
           "opened up — where the paper argues it, the evidence or reasoning it gives, and what "
           "follows from it; answerable from the document alone. If a point genuinely echoes "
           "the Fathers in the shared context, fold that echo into its question. No generic "
           "points.")
    user = (f'DOCUMENT: {name or "this document"}\n\n'
            f'EXCERPTS (sampled across the whole document):\n{text}\n\n'
            f'SHARED PATRISTICS CONTEXT:\n{pat_block or "(none available)"}\n\n'
            f'Produce the points JSON.')
    try:
        out = await chat_json([{"role": "system", "content": sys},
                               {"role": "user", "content": user}],
                              max_tokens=700, temperature=0.3)
    except QwenError as e:
        logger.warning("[doc key points] model unavailable: %s", e)
        return []
    pts = [{"label": (x.get("label") or "").strip(), "question": (x.get("question") or "").strip()}
           for x in (out.get("points") or []) if (x.get("question") or "").strip()][:5]
    if pts:
        try:
            graph.query(
                "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse)"
                "-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid}) SET r.insights_json=$j",
                {"e": student_email, "fid": file_id, "j": _json.dumps({"v": 2, "points": pts})})
        except Exception:
            pass
    return pts


def build_graph():
    g = StateGraph(DocChatState)
    g.add_node("retrieve", _retrieve)
    g.add_node("generate", _generate)
    g.set_entry_point("retrieve")
    g.add_edge("retrieve", "generate")
    g.add_edge("generate", END)
    return g.compile()


async def run_doc_chat(student_email: str, file_id: str, question: str,
                       deep: bool = False, history: list | None = None) -> dict:
    """Answer a question grounded strictly on one document, conversation-aware.
    ``history`` (prior turns) lets follow-ups ('explain that', 'why?') retrieve
    on the established topic and be understood. ``deep=True`` swaps the GPU to
    the 4096-d embedder for semantic retrieval (slow, on demand); otherwise fast
    keyword / whole-document grounding. Returns ``{answer, passages, grounding, …}``."""
    final = await build_graph().ainvoke(
        {"student_email": student_email, "file_id": file_id, "question": question,
         "history": history or [], "deep": deep, "doc_name": "", "passages": [],
         "grounding": "none", "answer": "", "error": None})
    grounding = final.get("grounding", "none")
    passages = final.get("passages") or []
    # full-document grounding used every chunk — don't spray hundreds of chips;
    # show a small sample. Retrieval modes show exactly what was matched.
    show = passages[:12] if grounding == "full-document" else passages
    return {
        "answer": final.get("answer", ""),
        "passages": [{"idx": p["idx"], "text": p["text"], "score": p.get("score")} for p in show],
        "passage_count": len(passages),
        "grounding": grounding,
        "doc_name": final.get("doc_name", ""),
        "embed_dim": EMBED_DIM,
        "error": final.get("error"),
    }
