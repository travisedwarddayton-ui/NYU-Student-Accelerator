"""Accelerator ⇄ Populi reconciliation — find and close the gap, per course.

The sync passes are MERGE-idempotent, so *running* them heals most drift; what
was missing (Travis, 2026-07-11) is the ability to SEE the gap and to close
the cheap parts without a full browser crawl:

  course_gaps(email)   — graph-side audit, no crawling: what Accelerator knows it
                         is missing for each course (unfetched links, pending
                         embeds, prose-less lessons, unclassified/unmapped
                         assignments, never-crawled courses, staleness).
  heal_gaps(email)     — closes what needs no Populi session: retries FAILED
                         external link fetches over plain HTTP (link targets
                         live on the open web, not behind Populi auth) and
                         refreshes classification + lesson mapping (cached, so
                         no-ops when nothing changed). Populi-side gaps (new
                         lessons, new files) are healed by the next sync run —
                         the audit tells you it's needed.

Honesty rule: the report never guesses Populi's state; it reports what the
graph provably lacks. A course can be "clean" here and still be behind Populi
— that is what `stale_hours` and the next login sync are for.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.mongo_driver import get_db
from app.neo4j_driver import get_student_graph
from app.populi.readable import extract_readable, is_video_url

logger = logging.getLogger(__name__)

_FETCH_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.8",
}
MAX_LINK_BYTES = 8 * 1024 * 1024


def _hours_since(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return round((datetime.now(timezone.utc) - dt).total_seconds() / 3600, 1)
    except (ValueError, TypeError):
        return None


def course_gaps(email: str) -> list[dict]:
    """Per-course gap report between what Accelerator stores and what it knows
    it should have. Pure graph reads — cheap enough for every page load."""
    graph = get_student_graph(email)
    out = []
    for cid, code, title in graph.query(
            "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse) "
            "WHERE coalesce(c.is_current, true) "
            "RETURN c.lms_id, coalesce(c.code,''), coalesce(c.title,'')",
            {"e": email}).result_set:
        row = {"offering_id": cid, "code": code or title, "gaps": {}, "gap_count": 0}

        n_lessons, last_lesson = (graph.query(
            "MATCH (:LMSCourse {lms_id:$c})-[:HAS_LESSON]->(l:LMSLesson) "
            "RETURN count(l), max(l.updated_at)", {"c": cid}).result_set or [[0, None]])[0]
        idx_lessons, idx_asgs, n_asgs = (graph.query(
            "MATCH (c:LMSCourse {lms_id:$c}) "
            "OPTIONAL MATCH (c)-[:HAS_ASSIGNMENT]->(a:LMSAssignment) "
            "RETURN c.lessons_index_count, c.assignments_index_count, count(a)",
            {"c": cid}).result_set or [[None, None, 0]])[0]
        # capture verification: the index's own count is ground truth for
        # what a sync should have produced (the DT I silent-loss class)
        if idx_lessons is not None and n_lessons < idx_lessons:
            row["gaps"]["lessons_capture_loss"] = f"{n_lessons} stored of {idx_lessons} on index"
        if idx_lessons is not None and idx_lessons < n_lessons:
            # never delete on shrink (professor may have unpublished) — flag it
            row["gaps"]["lessons_index_shrunk"] = f"index {idx_lessons} < stored {n_lessons}"
        if idx_asgs is not None and n_asgs < idx_asgs:
            row["gaps"]["assignments_capture_loss"] = f"{n_asgs} stored of {idx_asgs} on index"
        if not n_lessons:
            row["gaps"]["lessons_never_crawled"] = True
        else:
            no_sum = graph.query(
                "MATCH (:LMSCourse {lms_id:$c})-[:HAS_LESSON]->(l:LMSLesson) "
                "WHERE size(coalesce(l.summary,'')) < 40 RETURN count(l)",
                {"c": cid}).result_set[0][0]
            if no_sum:
                row["gaps"]["lessons_without_summary"] = no_sum
            row["stale_hours"] = _hours_since(last_lesson)

        links_failed = graph.query(
            "MATCH (:LMSCourse {lms_id:$c})-[:HAS_RESOURCE]->(r:LMSResource {kind:'Link'}) "
            "WHERE r.mongo_id IS NULL RETURN count(r)", {"c": cid}).result_set[0][0]
        if links_failed:
            row["gaps"]["links_not_captured"] = links_failed

        unembedded = graph.query(
            "MATCH (:LMSCourse {lms_id:$c})-[:HAS_RESOURCE]->(r:LMSResource) "
            "WHERE r.mongo_id IS NOT NULL AND coalesce(r.embed_status,'') <> 'done' "
            "RETURN count(r)", {"c": cid}).result_set[0][0]
        if unembedded:
            row["gaps"]["resources_awaiting_embed"] = unembedded

        a_noreq, a_nokind = (graph.query(
            "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse {lms_id:$c})"
            "-[:HAS_ASSIGNMENT]->(a:LMSAssignment) "
            "RETURN sum(CASE WHEN size(coalesce(a.description,'')) < 20 THEN 1 ELSE 0 END), "
            "       sum(CASE WHEN coalesce(a.deliverable_kind,'') = '' THEN 1 ELSE 0 END)",
            {"e": email, "c": cid}).result_set or [[0, 0]])[0]
        if a_noreq:
            row["gaps"]["assignments_without_requirements"] = a_noreq
        if a_nokind:
            row["gaps"]["assignments_unclassified"] = a_nokind

        has_map = graph.query(
            "MATCH (c:LMSCourse {lms_id:$c}) RETURN c.asg_map_json IS NOT NULL",
            {"c": cid}).result_set[0][0]
        if n_lessons and not has_map:
            row["gaps"]["assignment_map_missing"] = True

        row["gap_count"] = sum(v if isinstance(v, int) else 1
                               for v in row["gaps"].values())
        out.append(row)
    return out


async def heal_gaps(email: str) -> dict:
    """Close every gap that doesn't need a Populi browser session:
    - re-fetch failed/unfetched external links over plain HTTP,
    - rebuild missing classification + assignment→lesson maps (cached calls).
    Embeds stay honest: they wait for an embed window (fail-closed rule)."""
    import httpx
    from app.populi.lessons import (classify_assignments, distill_requirements,
                                    map_assignments_to_lessons)
    graph = get_student_graph(email)
    bucket = AsyncIOMotorGridFSBucket(get_db(), bucket_name="populi_materials")
    now = datetime.now(timezone.utc).isoformat()
    healed = {"links_recovered": 0, "links_still_failed": 0,
              "maps_refreshed": 0, "classified": 0}

    rows = graph.query(
        "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse)"
        "-[:HAS_RESOURCE]->(r:LMSResource {kind:'Link'}) "
        "WHERE r.mongo_id IS NULL AND r.url STARTS WITH 'http' "
        "AND coalesce(r.fetch_status,'') <> 'video' "
        "RETURN r.lms_id, r.name, r.url, c.lms_id", {"e": email}).result_set
    async with httpx.AsyncClient(headers=_FETCH_HEADERS, timeout=25.0,
                                 follow_redirects=True) as client:
        for rid, name, url, cid in rows:
            tls_verified = True
            try:
                resp = await client.get(url)
                body = resp.content
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip()
                ok = resp.status_code == 200 and body and len(body) <= MAX_LINK_BYTES
            except Exception as e:
                ok = False
                if "CERTIFICATE_VERIFY_FAILED" in str(e):
                    # public reading material behind a broken cert chain
                    # (missing intermediate — browsers tolerate it via AIA).
                    # Fetch unverified but mark the resource so the
                    # compromise stays visible, never silent.
                    try:
                        async with httpx.AsyncClient(
                                headers=_FETCH_HEADERS, timeout=25.0,
                                follow_redirects=True, verify=False) as c2:
                            resp = await c2.get(url)
                        body = resp.content
                        ctype = (resp.headers.get("content-type") or "").split(";")[0].strip()
                        ok = resp.status_code == 200 and body and len(body) <= MAX_LINK_BYTES
                        tls_verified = False
                    except Exception as e2:
                        logger.info("[populi gap] link retry failed %s: %s", url, e2)
                else:
                    logger.info("[populi gap] link retry failed %s: %s", url, e)
            if not ok:
                healed["links_still_failed"] += 1
                continue
            if "html" in ctype:
                body = extract_readable(body, url).encode()
                ctype = "text/plain"
            grid_id = await bucket.upload_from_stream(
                f"{name}.txt" if ctype == "text/plain" else (name or url), body,
                metadata={"student_email": email, "offering_id": cid,
                          "content_type": ctype, "url": url,
                          "source": "populi-link-heal"})
            graph.query(
                "MATCH (r:LMSResource {lms_id:$rid}) "
                "SET r.mongo_id=$mid, r.content_type=$ct, r.bytes=$b, "
                "    r.fetch_status='ok', r.tls_verified=$tls, "
                "    r.embed_status=null, r.updated_at=$now",
                {"rid": rid, "mid": str(grid_id), "ct": ctype,
                 "b": len(body), "tls": tls_verified, "now": now})
            healed["links_recovered"] += 1

    for g in course_gaps(email):
        if g["gaps"].get("assignments_unclassified"):
            healed["classified"] += await classify_assignments(email, g["offering_id"])
            healed["distilled"] = healed.get("distilled", 0) + await distill_requirements(email, g["offering_id"])
        if g["gaps"].get("assignment_map_missing"):
            if await map_assignments_to_lessons(email, g["offering_id"]):
                healed["maps_refreshed"] += 1
    return healed


async def reheal_link_readability(email: str) -> dict:
    """Repair sweep for link readings captured before the readability
    extractor: every stored copy was a whole-page text dump, so the source
    site's nav rendered as if it were the reading. Re-fetch each one through
    ``extract_readable`` and repoint the resource at the clean copy; video
    links (player chrome, no reading) drop their junk text and chunks and
    become plain link-outs. Old GridFS blobs stay in place — pointers move,
    nothing already stored is deleted. Re-embedding happens on the next embed
    pass (embed_status is nulled), keeping the fail-closed embed window rule."""
    import httpx
    graph = get_student_graph(email)
    bucket = AsyncIOMotorGridFSBucket(get_db(), bucket_name="populi_materials")
    now = datetime.now(timezone.utc).isoformat()
    out = {"cleaned": 0, "videos_unlinked": 0, "fetch_failed": 0}
    rows = graph.query(
        "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse)"
        "-[:HAS_RESOURCE]->(r:LMSResource {kind:'Link'}) "
        "WHERE r.mongo_id IS NOT NULL AND r.content_type = 'text/plain' "
        "  AND r.url STARTS WITH 'http' "
        "RETURN r.lms_id, r.name, r.url, c.lms_id, r.lesson_id",
        {"e": email}).result_set
    async with httpx.AsyncClient(headers=_FETCH_HEADERS, timeout=25.0,
                                 follow_redirects=True) as client:
        for rid, name, url, cid, lid in rows:
            if is_video_url(url):
                graph.query(
                    "MATCH (r:LMSResource {lms_id:$rid})-[:HAS_CHUNK]->(ch:LMSChunk) "
                    "DETACH DELETE ch", {"rid": rid})
                graph.query(
                    "MATCH (r:LMSResource {lms_id:$rid}) "
                    "SET r.mongo_id = null, r.fetch_status = 'video', "
                    "    r.embed_status = null, r.chunk_count = 0, "
                    "    r.updated_at = $now", {"rid": rid, "now": now})
                out["videos_unlinked"] += 1
                continue
            tls_verified = True
            try:
                resp = await client.get(url)
                body = resp.content
                ok = (resp.status_code == 200 and body
                      and len(body) <= MAX_LINK_BYTES)
            except Exception as e:
                ok = False
                if "CERTIFICATE_VERIFY_FAILED" in str(e):
                    try:
                        async with httpx.AsyncClient(
                                headers=_FETCH_HEADERS, timeout=25.0,
                                follow_redirects=True, verify=False) as c2:
                            resp = await c2.get(url)
                        body = resp.content
                        ok = (resp.status_code == 200 and body
                              and len(body) <= MAX_LINK_BYTES)
                        tls_verified = False
                    except Exception as e2:
                        logger.info("[populi reheal] retry failed %s: %s", url, e2)
                else:
                    logger.info("[populi reheal] fetch failed %s: %s", url, e)
            text = extract_readable(body, url) if ok else ""
            if len(text) < 200:
                # old copy stays — noisy beats missing
                out["fetch_failed"] += 1
                continue
            grid_id = await bucket.upload_from_stream(
                f"{name}.txt", text.encode(),
                metadata={"student_email": email, "offering_id": cid,
                          "lesson_id": lid, "content_type": "text/plain",
                          "url": url, "source": "populi-link-heal"})
            graph.query(
                "MATCH (r:LMSResource {lms_id:$rid}) "
                "SET r.mongo_id = $mid, r.bytes = $b, r.fetch_status = 'ok', "
                "    r.tls_verified = $tls, r.embed_status = null, "
                "    r.updated_at = $now",
                {"rid": rid, "mid": str(grid_id), "b": len(text.encode()),
                 "tls": tls_verified, "now": now})
            out["cleaned"] += 1
            logger.info("[populi reheal] cleaned %s (%d chars)", name, len(text))
    return out
