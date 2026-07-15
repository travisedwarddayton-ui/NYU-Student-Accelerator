"""Ingest YouTube Reading & Material links: transcript → GridFS → embed queue.

The lessons crawl leaves video links as link-outs (``fetch_status='video'``).
This module upgrades each one into a first-class reading: the transcript text
lands in GridFS ``populi_materials`` exactly like a fetched link (so the
existing chunk/embed sweep and doc-chat need NO changes), the timestamped
segments land beside it as JSON (for the reader's synced bullets and seeks),
and the resource node carries ``video_id`` so the reader renders our own
player chrome instead of a link-out.

Idempotent and resumable: a resource is skipped once ``transcript_status`` is
set; ``retry=True`` re-attempts earlier failures. Honest absence: a video with
no obtainable transcript keeps its player (``video_id``) but is marked
``transcript_status='none'`` — the reader says so instead of pretending.

Runs during sync (sync_all_graph, after lessons persist) and as the one-shot
backfill over already-synced courses (scripts/backfill_video_transcripts.py).
"""
from __future__ import annotations

import json
import logging

from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.mongo_driver import get_db
from app.neo4j_driver import get_student_graph
from app.populi.video_transcript import (extract_video_id, fetch_transcript,
                                         transcript_text)

logger = logging.getLogger(__name__)


async def ingest_student_videos(email: str, offering_id: str | None = None,
                                retry: bool = False, limit: int | None = None) -> dict:
    """Find this student's YouTube resources lacking a transcript and ingest
    them. Returns counts: {candidates, ingested, no_transcript, failed}."""
    graph = get_student_graph(email)
    where = "WHERE (r.url CONTAINS 'youtu')"
    # retry re-attempts failures and transcript-less videos; it must never
    # re-fetch an 'ok' transcript (the nightly window would re-download every
    # video every night — caught live on the first smoke run, 2026-07-13)
    where += (" AND coalesce(r.transcript_status,'') <> 'ok'" if retry else
              " AND r.transcript_status IS NULL")
    off = " {lms_id: $off}" if offering_id else ""
    rows = graph.query(
        f"""
        MATCH (s:Student {{email: $email}})-[:ENROLLED_IN]->(c:LMSCourse{off})
              -[:HAS_RESOURCE]->(r:LMSResource)
        {where}
        RETURN r.lms_id, r.url, r.name, r.lesson_id, c.lms_id
        """,
        {"email": email, **({"off": offering_id} if offering_id else {})})
    out = {"candidates": 0, "ingested": 0, "no_transcript": 0, "failed": 0}
    todo = rows.result_set[:limit] if limit else rows.result_set
    for rid, url, name, lesson_id, course_id in todo:
        vid = extract_video_id(url or "")
        if not vid:
            continue  # youtu-ish url that isn't a video (channel page etc.)
        out["candidates"] += 1
        try:
            r = await _ingest_one(graph, email, rid, vid, name or url,
                                  lesson_id, course_id)
            out[r] += 1
            if r == "ingested":
                # Warm the key-points cache at ingest so the first viewer
                # never waits on generation; the lazy path in
                # generate_insights stays the fallback if the LLM is down.
                try:
                    from app.populi.doc_chat_graph import generate_insights
                    pts = await generate_insights(email, rid)
                    if pts:
                        out["insights_warmed"] = out.get("insights_warmed", 0) + 1
                except Exception as e:
                    logger.warning("[video ingest] insights warm failed for %s: %s",
                                   rid, e)
                try:
                    from app.populi.video_mindmap import video_mindmap
                    mm = await video_mindmap(email, rid)
                    if mm.get("ok"):
                        out["mindmaps_warmed"] = out.get("mindmaps_warmed", 0) + 1
                except Exception as e:
                    logger.warning("[video ingest] mindmap warm failed for %s: %s",
                                   rid, e)
        except Exception as e:
            logger.warning("[video ingest] %s (%s) failed: %s", rid, vid, e)
            graph.query("MATCH (r:LMSResource {lms_id: $rid}) "
                        "SET r.transcript_status = 'failed'", {"rid": rid})
            out["failed"] += 1
    if out["candidates"]:
        logger.info("[video ingest] %s: %s", email, out)
    return out


async def _ingest_one(graph, email: str, rid: str, video_id: str, name: str,
                      lesson_id: str | None, course_id: str | None) -> str:
    """One resource → 'ingested' | 'no_transcript'. Raises on hard failure."""
    # The player renders regardless of transcript success — set video_id first.
    graph.query("MATCH (r:LMSResource {lms_id: $rid}) "
                "SET r.kind = 'Video', r.video_id = $vid", {"rid": rid, "vid": video_id})
    tr = await fetch_transcript(video_id)
    if not tr or not tr.get("segments"):
        graph.query("MATCH (r:LMSResource {lms_id: $rid}) "
                    "SET r.transcript_status = 'none', "
                    "    r.fetch_status = 'video-no-transcript'", {"rid": rid})
        return "no_transcript"

    text = transcript_text(tr)
    bucket = AsyncIOMotorGridFSBucket(get_db(), bucket_name="populi_materials")
    meta = {"student_email": email, "offering_id": course_id,
            "lesson_id": lesson_id, "url": f"https://www.youtube.com/watch?v={video_id}"}
    text_id = await bucket.upload_from_stream(
        f"{name}.txt", text.encode(),
        metadata={**meta, "content_type": "text/plain",
                  "source": "youtube-transcript"})
    segs_id = await bucket.upload_from_stream(
        f"{name}.segments.json",
        json.dumps({"video_id": video_id, "source": tr["source"],
                    "language": tr.get("language") or "",
                    "duration": tr.get("duration"),
                    "segments": tr["segments"]}).encode(),
        metadata={**meta, "content_type": "application/json",
                  "source": "youtube-segments"})
    # mongo_id + content_type text/plain + embed_status null → the existing
    # embed sweep chunks/embeds the transcript like any stored reading.
    graph.query(
        "MATCH (r:LMSResource {lms_id: $rid}) "
        "SET r.mongo_id = $mid, r.segments_mongo_id = $sid, "
        "    r.content_type = 'text/plain', r.bytes = $b, "
        "    r.fetch_status = 'ok', r.embed_status = null, "
        "    r.transcript_status = 'ok', r.transcript_source = $src",
        {"rid": rid, "mid": str(text_id), "sid": str(segs_id),
         "b": len(text), "src": tr["source"]})
    logger.info("[video ingest] %s ← %s (%s, %d segs, %d chars)",
                rid, video_id, tr["source"], len(tr["segments"]), len(text))
    return "ingested"


async def load_segments(email: str, file_id: str) -> dict | None:
    """The stored segments JSON for a video resource, or None."""
    graph = get_student_graph(email)
    rows = graph.query(
        "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse)"
        "-[:HAS_RESOURCE]->(r:LMSResource {lms_id:$fid}) "
        "RETURN r.segments_mongo_id", {"e": email, "fid": file_id})
    if not rows.result_set or not rows.result_set[0][0]:
        return None
    from bson import ObjectId
    bucket = AsyncIOMotorGridFSBucket(get_db(), bucket_name="populi_materials")
    try:
        stream = await bucket.open_download_stream(ObjectId(rows.result_set[0][0]))
        return json.loads(await stream.read())
    except Exception as e:
        logger.warning("[video ingest] segments load failed for %s: %s", file_id, e)
        return None
