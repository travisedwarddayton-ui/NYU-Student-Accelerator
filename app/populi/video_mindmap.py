"""Concept mind map for a YouTube reading, built from the WHOLE transcript.

Transcripts run 60-75k chars against a 16k-token context, so this is
map-reduce, not one call: the full transcript is split into blocks, each
block yields a handful of concept notes (with the relation that links them),
and the merged digest drives ONE PlantUML mind map through the shared
``concept_diagram`` pipeline (sanitized wrapper, self-hosted Kroki, rendered
SVG hash-cached in Mongo ``coach_diagrams``).

The resource node caches only the condensed digest (``mindmap_json`` v1) —
it is small, survives re-renders, and the SVG rides the diagram cache, so
the reader's fetch is two cache hits after the first build. Warmed eagerly
at ingest beside the key points; the endpoint stays as lazy fallback.
Fails OPEN like the diagram pipeline — a missing map never breaks the reader.
"""
from __future__ import annotations

import json
import logging

from app.grounding.diagram import concept_diagram
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)

_V = 1
_BLOCK_CHARS = 9000          # ~2.2k tokens: comfortable per-call fit
_MAX_BLOCKS = 10             # 90k chars — the longest transcript we hold
_DIGEST_CAP = 3500           # keep the final diagram call well inside context


async def _condense_block(name: str, i: int, n: int, block: str) -> list[str]:
    from app.qwen import chat_json
    out = await chat_json([
        {"role": "system", "content":
         "/no_think You map the conceptual structure of a lecture transcript "
         "segment. Extract the 3-6 CONCEPTS this segment develops, each as a "
         "short phrase, and where the segment links two concepts, phrase the "
         "note as 'A -> B: how they connect'. Only what the transcript itself "
         "says — no outside knowledge. Return ONLY JSON: "
         "{\"concepts\": [\"...\"]}."},
        {"role": "user", "content":
         f"Video: {name}\nSegment {i + 1} of {n}:\n{block}"}],
        max_tokens=300, temperature=0.1)
    if isinstance(out, dict):
        return [str(c).strip() for c in (out.get("concepts") or [])
                if str(c).strip()][:6]
    return []


async def _build_digest(email: str, file_id: str, name: str) -> str | None:
    from app.populi.materials import open_material
    got = await open_material(email, file_id)
    if not got:
        return None
    text = got[0].decode("utf-8", "replace").strip()
    if len(text) < 200:
        return None
    blocks = [text[i:i + _BLOCK_CHARS]
              for i in range(0, len(text), _BLOCK_CHARS)][:_MAX_BLOCKS]
    notes: list[str] = []
    for i, block in enumerate(blocks):
        try:
            notes.extend(await _condense_block(name, i, len(blocks), block))
        except Exception as e:
            logger.warning("[video mindmap] block %d/%d failed for %s: %s",
                           i + 1, len(blocks), file_id, e)
    if len(notes) < 3:
        return None
    return "\n".join(f"- {c}" for c in notes)[:_DIGEST_CAP]


async def video_mindmap(email: str, file_id: str, *,
                        refresh: bool = False, mobile: bool = False) -> dict:
    """Return {ok, data_uri, cached} for the video's transcript concept map."""
    graph = get_student_graph(email)
    rows = graph.query(
        "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse)"
        "-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid}) "
        "RETURN r.name, r.video_id, r.transcript_status, r.mindmap_json",
        {"e": email, "fid": file_id})
    if not rows.result_set:
        return {"ok": False}
    name, video_id, tstatus, cached = rows.result_set[0]
    if not video_id or tstatus != "ok":
        return {"ok": False}            # no transcript → honestly no map

    digest = None
    if cached and not refresh:
        try:
            obj = json.loads(cached)
            if isinstance(obj, dict) and obj.get("v") == _V and obj.get("digest"):
                digest = obj["digest"]
        except Exception:
            pass
    if digest is None:
        digest = await _build_digest(email, file_id, name or "Video")
        if digest is None:
            return {"ok": False}
        graph.query(
            "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse)"
            "-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid}) "
            "SET r.mindmap_json = $j",
            {"e": email, "fid": file_id,
             "j": json.dumps({"v": _V, "digest": digest})})

    return await concept_diagram(digest, title=(name or "Video"), mobile=mobile)
