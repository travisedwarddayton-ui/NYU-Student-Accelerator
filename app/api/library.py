"""Library API — browse the canon, read a work, explain/translate a passage.

Read surface for the shared patristic corpus. Every endpoint is scoped to the
logged-in student's entitled corpora (``library.entitled_graph_for_key`` is the
fail-closed gate: an unentitled work is never read). Explain + translate reuse
the app's grounded LLM path (Barnabas voice, patristic overlay) — the same
highlight-to-clarify affordance as the coursework reader, never inventing a
Father or a quotation.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.patristics import library

logger = logging.getLogger(__name__)
router = APIRouter()


def _email(request: Request) -> str | None:
    return request.session.get("student_email")


@router.get("/library/data")
async def library_data(request: Request):
    email = _email(request)
    if not email:
        return JSONResponse({"error": "auth"}, status_code=401)
    shelves = await library.library_view(email)
    total = sum(g["n_works"] for g in shelves)
    return {"shelves": shelves, "total_works": total}


async def _entitled(email: str, source_key: str):
    """(graph_name) if the student is entitled to this corpus, else None."""
    graph_name, _src = await library.entitled_graph_for_key(email, source_key)
    return graph_name


# ── reader data API — SAME shapes as /api/populi/file/<id>/{view,insights,chat},
#    so material.html serves patristic works unchanged. ──────────────────────

@router.get("/library/work/{source_key}/{work_slug}/view")
async def library_view_doc(source_key: str, work_slug: str, request: Request):
    email = _email(request)
    if not email:
        return JSONResponse({"error": "auth"}, status_code=401)
    graph_name = await _entitled(email, source_key)
    if not graph_name:
        return JSONResponse({"error": "not_entitled"}, status_code=403)
    html = library.read_work_html(graph_name, work_slug)
    if not html:
        return {"mode": "text", "text": "This work has no readable text yet."}
    return {"mode": "html", "html": html}


@router.get("/library/work/{source_key}/{work_slug}/insights")
async def library_insights(source_key: str, work_slug: str, request: Request):
    """5 clickable key points of the work (Travis, 2026-07-11: every reading
    gets them) — same shape as coursework insights, entitlement-gated."""
    email = _email(request)
    if not email:
        return JSONResponse({"error": "auth"}, status_code=401)
    graph_name = await _entitled(email, source_key)
    if not graph_name:
        return JSONResponse({"error": "not_entitled"}, status_code=403)
    return {"insights": await library.work_key_points(graph_name, work_slug)}


@router.post("/library/work/{source_key}/{work_slug}/translate")
async def library_translate(source_key: str, work_slug: str, request: Request):
    """Bilingual reader support — same body/shape as the coursework route
    (/api/populi/file/<id>/translate) so material.html serves both unchanged.
    Entitlement-gated like every library read, even though the shared
    translation cache itself is student-free."""
    email = _email(request)
    if not email:
        return JSONResponse({"error": "auth"}, status_code=401)
    if not await _entitled(email, source_key):
        return JSONResponse({"error": "not_entitled"}, status_code=403)
    body = await request.json()
    from app.populi.translate import MAX_BLOCKS, probe_language, translate_blocks
    if body.get("probe"):
        return await probe_language(str(body["probe"]))
    blocks = body.get("blocks") or []
    if not isinstance(blocks, list) or not blocks or len(blocks) > MAX_BLOCKS:
        return JSONResponse({"error": f"1..{MAX_BLOCKS} blocks required"}, status_code=400)
    return {"en": await translate_blocks([str(b) for b in blocks],
                                         str(body.get("lang") or ""))}


class WorkChatReq(BaseModel):
    message: str
    deep: bool = False
    history: list[dict] = []


_READER_SYS = (
    "You are Barnabas, a warm, precise study companion for a theology student who is "
    "reading a work of the Church Fathers. Answer the student's request about the "
    "passage they are reading. Ground your answer ONLY in the GROUNDED EXCERPTS from "
    "this work (and any SHARED PATRISTICS CONTEXT provided) — quote and refer to them. "
    "If a Greek or Latin phrase appears, translate it. Explain plainly and faithfully; "
    "if something is uncertain or not in the text, say so. NEVER invent a Father, a "
    "work, a quotation, or a citation. Encourage the student; do not give spiritual "
    "counsel or pastoral direction — that belongs to their campus ministry."
)


@router.post("/library/work/{source_key}/{work_slug}/chat")
async def library_work_chat(source_key: str, work_slug: str, req: WorkChatReq, request: Request):
    email = _email(request)
    if not email:
        return JSONResponse({"error": "auth"}, status_code=401)
    graph_name = await _entitled(email, source_key)
    if not graph_name:
        return JSONResponse({"error": "not_entitled"}, status_code=403)
    q = (req.message or "").strip()
    if not q:
        return JSONResponse({"error": "empty"}, status_code=400)

    # Ground on THIS work's own chunks (keyword rank — always available, no GPU
    # swap), plus the shared patristic overlay for cross-corpus connections.
    grounded = library.search_work(graph_name, work_slug, q, k=6)
    excerpts = "\n\n".join(f"[{c['ref'] or 'passage'}]\n{c['text']}" for c in grounded)
    block = ""
    try:
        from app.patristics.context import patristic_overlay
        block, _p = await patristic_overlay(q[:1200], k=3)
    except Exception:
        pass

    user = f"GROUNDED EXCERPTS (from the work being read):\n{excerpts[:6000]}"
    if block:
        user += f"\n\n{block}"
    user += f"\n\nSTUDENT REQUEST:\n{q}"

    msgs = [{"role": "system", "content": _READER_SYS}]
    for h in (req.history or [])[-6:]:
        role = h.get("role"); content = h.get("content")
        if role in ("user", "assistant") and content:
            msgs.append({"role": role, "content": str(content)[:4000]})
    msgs.append({"role": "user", "content": user})

    from app.qwen import chat
    try:
        answer = await chat(msgs, max_tokens=800, temperature=0.3)
    except Exception as e:
        logger.warning("[library] work chat failed: %s", e)
        return {"error": "generation_model_down",
                "passages": [{"ref": c["ref"], "text": c["text"][:400]} for c in grounded]}
    return {"answer": (answer or "").strip(), "grounding": "lexical",
            "passages": [{"ref": c["ref"], "text": c["text"][:400]} for c in grounded]}
