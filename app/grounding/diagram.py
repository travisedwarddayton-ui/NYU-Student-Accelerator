"""Concept-diagram service — turn any grounded explanation into a mind map.

Parameterised + reusable: the Coach and the document reader both call
``concept_diagram(text, title)``. Qwen emits only the mind-map *branch lines* (we own
the ``@startmindmap``/style/root/``@endmindmap`` wrapper, so the LLM can't break it);
we render via Kroki (PlantUML mind-map engine), validate, retry once on a syntax
error, and fail OPEN (no diagram) so a bad model output never breaks the explanation.

Why a mind map and not C4: these explanations are almost always a *decomposition*
("a concept and its facets") or a *comparison* ("East view vs West view") — both are
trees. A mind map matches that shape exactly, so there are no mis-routed relationship
arrows, and the pipeline is simpler/more robust (indented bullets, no macros).

The diagram re-represents ALREADY-grounded text (a faithfulness-gated answer), so it
introduces no new claims. Results are cached by content hash (Mongo coach_diagrams);
identical explanations reuse the render. Output is a self-contained SVG data-URI the
frontend drops into an <img> (sandboxed — no script execution).
"""
from __future__ import annotations

import base64
import hashlib
import logging
import re

import httpx

from app.config import settings
from app.qwen import chat_json, QwenError

logger = logging.getLogger(__name__)

_CACHE = "coach_diagrams"


def _style(extra: str = "") -> str:
    return (
        "<style>\n"
        "mindmapDiagram {\n"
        "  node { BackgroundColor #FFF8E7; LineColor #8B6B2E;" + extra + " }\n"
        "  :depth(0) { BackgroundColor #E7D8B0; }\n"
        "  :depth(1) { BackgroundColor #F3E9D2; }\n"
        "}\n"
        "</style>\n"
    )


# Desktop = wide (landscape). Mobile = a portrait-optimised variant: MaximumWidth
# wraps node text into narrow, tall boxes so the whole map is taller-than-wide and
# fits a phone screen fitted to its width (no horizontal scroll, no tap to reveal).
_HEADER = "@startmindmap\n" + _style()
_HEADER_M = "@startmindmap\n" + _style(" MaximumWidth 120; FontSize 15;")
_FOOTER = "@endmindmap"

_SYSTEM = (
    "You convert a grounded explanation into a PlantUML MIND MAP that shows the "
    "concept and its parts as a tree, so a student can see how the idea breaks down.\n\n"
    "Output ONLY a JSON object: {\"mindmap\": \"<branch lines>\"}.\n"
    "Format — OrgMode bullets, depth = number of leading asterisks:\n"
    "  ** Major aspect or tradition\n"
    "  *** supporting point\n"
    "  *** supporting point\n"
    "The single-'*' ROOT line is added for you — do NOT emit it. Start every line at "
    "'**' (a top-level branch) or deeper.\n"
    "Rules:\n"
    "- If the explanation contrasts two views/traditions, make each a '**' branch and "
    "hang its points beneath it as '***'.\n"
    "- If it covers a single view, use '**' branches for its facets and '***' for their "
    "details.\n"
    "- Node text: <= 6 words, plain text, NO markup, NO line breaks, no surrounding "
    "quotes.\n"
    "- 2 to 4 top-level branches; 2 to 5 points under each. 8 to 16 nodes total.\n"
    "- Ground STRICTLY in the explanation — never invent aspects or claims.\n"
    "- Diagram ONLY the traditions/views the explanation actually discusses; never add a "
    "tradition it does not mention (the explanation already reflects the reader's chosen "
    "sources).\n"
    "- Do NOT include @startmindmap, @endmindmap, <style>, title, or code fences.\n"
    "Return ONLY the JSON object."
)


def _key(text: str, mobile: bool = False, title: str = "") -> str:
    """Cache key. The TITLE is part of the key because it is part of the render —
    it becomes the mind map's root node in _wrap(). Keying on text alone meant two
    answers with identical bodies collided and the second one got the first one's
    root. That is not hypothetical: coach_graph.downgrade() hands back a CONSTANT
    refusal string, so every "could not fully ground" answer in the app, on every
    surface, for every question, hashed to one entry and served the mind map built
    from the first downgrade ever recorded — rooted on that first question's title
    and branching into a document the current answer never cited."""
    style = "mind_m" if mobile else "mind"
    norm = re.sub(r"\s+", " ", (text or "").strip().lower())
    tnorm = re.sub(r"\s+", " ", (title or "").strip().lower())
    return hashlib.sha256(f"{style}|{tnorm}|{norm}".encode("utf-8")).hexdigest()


def _db():
    from app.mongo_driver import get_db
    return get_db()


def _sanitize_body(body: str) -> str:
    """Keep only mind-map bullet lines; drop boilerplate/style/fences. Normalise every
    bullet to '*'-depth (folding +/- left/right variants) and force depth >= 2 so the
    model can never emit a second root that collides with ours."""
    out = []
    for ln in (body or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("```"):
            continue
        if re.match(r"^(@start|@end|<style|</style|title\b|LAYOUT_|!include)", s, re.I):
            continue
        m = re.match(r"^([*+-]+)\s*(.+)$", s)      # bullet line: N markers + text
        if not m:
            continue                               # drop stray style props / prose
        depth = max(2, len(m.group(1)))            # single-'*' root → demote to branch
        out.append("*" * depth + " " + m.group(2).strip())
    return "\n".join(out).strip()


def _wrap(title: str, body: str, mobile: bool = False) -> str:
    t = re.sub(r"\s+", " ", (title or "Concept")).strip()[:60] or "Concept"
    header = _HEADER_M if mobile else _HEADER
    return f"{header}* {t}\n{body}\n{_FOOTER}"


async def _gen_body(title: str, text: str, fix_error: str | None = None) -> str:
    user = (f"Concept (mind-map root): {title}\n\n"
            f"Explanation to model (ground the diagram ONLY in this):\n{text[:4000]}\n")
    if fix_error:
        user += (f"\nYour previous mind map FAILED to render with this error:\n{fix_error}\n"
                 "Fix the PlantUML mind-map syntax (every line starts with '**' or deeper, "
                 "no blank labels, no markup). Return ONLY the JSON object.")
    try:
        bundle = await chat_json(
            [{"role": "system", "content": _SYSTEM},
             {"role": "user", "content": user}],
            max_tokens=900, temperature=0.2)
    except QwenError as e:
        logger.warning("[diagram] qwen unavailable: %s", e)
        return ""
    raw = ""
    if isinstance(bundle, dict):
        raw = bundle.get("mindmap") or bundle.get("puml") or ""
    return _sanitize_body(raw or "")


async def _render_kroki(puml: str) -> tuple[bool, str]:
    """(ok, svg) on success; (False, error_text) otherwise. Never raises."""
    url = settings.kroki_url.rstrip("/") + "/plantuml/svg"
    try:
        async with httpx.AsyncClient(timeout=40) as c:
            r = await c.post(url, content=puml.encode("utf-8"))
    except Exception as e:
        return False, f"render transport error: {e}"
    ctype = r.headers.get("content-type", "")
    if r.status_code == 200 and ctype.startswith("image/svg"):
        return True, r.text
    return False, (r.text or "")[:300]


async def concept_diagram(text: str, title: str = "Concept", mobile: bool = False) -> dict:
    """Return {ok, data_uri, cached} for a mind map of the explanation. ``mobile`` picks
    the portrait-optimised (tall/narrow) variant. Fails OPEN ({ok: False}) — a diagram is
    never allowed to break an explanation."""
    if not settings.diagrams_enabled:
        return {"ok": False, "disabled": True}
    text = (text or "").strip()
    if len(text) < 40:                       # too little to model meaningfully
        return {"ok": False}

    key = _key(text, mobile, title)
    try:
        hit = await _db()[_CACHE].find_one({"_id": key})
    except Exception:
        hit = None
    if hit and hit.get("payload", {}).get("ok"):
        return {**hit["payload"], "cached": True}

    body = await _gen_body(title, text)
    if not body:
        return {"ok": False}
    ok, out = await _render_kroki(_wrap(title, body, mobile))
    if not ok:                                # one repair pass with the error
        body = await _gen_body(title, text, fix_error=out)
        if body:
            ok, out = await _render_kroki(_wrap(title, body, mobile))
    if not ok:
        logger.warning("[diagram] render failed after retry: %s", out[:140])
        return {"ok": False}

    data_uri = "data:image/svg+xml;base64," + base64.b64encode(out.encode("utf-8")).decode()
    payload = {"ok": True, "data_uri": data_uri}
    try:
        from datetime import datetime, timezone
        await _db()[_CACHE].update_one(
            {"_id": key}, {"$set": {"payload": payload, "title": title[:120],
                                    "at": datetime.now(timezone.utc)},
                           "$inc": {"stores": 1}}, upsert=True)
    except Exception as e:
        logger.warning("[diagram] cache put failed: %s", e)
    return {**payload, "cached": False}
