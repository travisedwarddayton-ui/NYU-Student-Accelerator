"""Capture each Populi course's cover art (the ``.course_thumbnail`` image on
the course *show* page) into GridFS, so the Courses UI can render real art.

Populi stores a per-course image as ``<div class="course_thumbnail"><img
alt="course image" ...>`` (a ~600px CloudFront asset) — but only when the
institution set one (e.g. COMP I has one, DT I doesn't). We download it through
the authenticated session and stamp ``image_mongo_id`` / ``image_content_type``
on the :LMSCourse node. Idempotent: a course that already has an image is
skipped. Courses without art fall back to a themed cover in the template.

Reused two ways: a node in ``sync_all_graph`` (same logged-in session) and a
standalone backfill runner.
"""
from __future__ import annotations

import logging
from urllib.parse import urljoin, urlparse

from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.mongo_driver import get_db
from app.neo4j_driver import get_student_graph

logger = logging.getLogger(__name__)

BUCKET = "populi_course_images"

# Prefer the real course thumbnail; require a non-trivial size so we never grab
# the tiny school logo / UI icons.
_THUMB_JS = r"""
() => {
  const cands = [
    document.querySelector('.course_thumbnail img'),
    document.querySelector('img[alt="course image" i]'),
  ].filter(Boolean);
  for (const im of cands) {
    const s = im.currentSrc || im.src || '';
    if (s && !s.startsWith('data:') && (im.naturalWidth || 0) >= 200) return s;
  }
  return null;
}
"""


async def capture_one(page, context, base: str, email: str, offering_id: str) -> dict:
    """Grab + store one course's cover art. Returns a small status dict."""
    graph = get_student_graph(email)
    # idempotent: skip if already captured
    ex = graph.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
        RETURN c.image_mongo_id
        """, {"email": email, "off": offering_id})
    if ex.result_set and ex.result_set[0][0]:
        return {"offering_id": offering_id, "skipped": True}

    await page.goto(f"{base}/router/courseofferings/{offering_id}/show",
                    wait_until="domcontentloaded", timeout=30000)
    try:
        await page.wait_for_timeout(1200)
    except Exception:
        pass
    src = await page.evaluate(_THUMB_JS)
    if not src:
        graph.query(
            "MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off}) "
            "SET c.image_status='none'", {"email": email, "off": offering_id})
        return {"offering_id": offering_id, "image": False}

    src = urljoin(base, src)
    try:
        resp = await context.request.get(src)
        if resp.status != 200:
            logger.warning("[course img] %s HTTP %s", offering_id, resp.status)
            return {"offering_id": offering_id, "image": False, "http": resp.status}
        data = await resp.body()
        ctype = resp.headers.get("content-type") or "image/png"
    except Exception as e:
        logger.warning("[course img] %s download failed: %s", offering_id, e)
        return {"offering_id": offering_id, "image": False, "error": str(e)[:120]}

    bucket = AsyncIOMotorGridFSBucket(get_db(), bucket_name=BUCKET)
    grid_id = await bucket.upload_from_stream(
        f"course-{offering_id}", data,
        metadata={"student_email": email, "offering_id": offering_id,
                  "content_type": ctype, "source_url": src[:300], "source": "populi"})
    graph.query(
        "MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off}) "
        "SET c.image_mongo_id=$mid, c.image_content_type=$ct, c.image_status='captured'",
        {"email": email, "off": offering_id, "mid": str(grid_id), "ct": ctype})
    logger.info("[course img] stored %s (%s, %d bytes)", offering_id, ctype, len(data))
    return {"offering_id": offering_id, "image": True, "bytes": len(data)}


async def open_course_image(email: str, offering_id: str):
    """(bytes, content_type) for a course cover, or None. Student-anchored."""
    from bson import ObjectId
    graph = get_student_graph(email)
    rows = graph.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
        RETURN c.image_mongo_id, c.image_content_type
        """, {"email": email, "off": offering_id})
    if not rows.result_set or not rows.result_set[0][0]:
        return None
    mid, ctype = rows.result_set[0]
    bucket = AsyncIOMotorGridFSBucket(get_db(), bucket_name=BUCKET)
    try:
        stream = await bucket.open_download_stream(ObjectId(mid))
        return await stream.read(), (ctype or "image/png")
    except Exception:
        return None


async def run_capture_course_images(email: str, username=None, password=None) -> dict:
    """Standalone backfill: log in, capture art for every current course."""
    from playwright.async_api import async_playwright
    from app.populi.get_current_courses_graph import _cdp_endpoint, _login
    from app.populi.ingest import _portal_url, _resolve_credentials

    user, pwd = _resolve_credentials(email, username, password)
    if not user or not pwd:
        return {"status": "no_credentials"}
    graph = get_student_graph(email)
    offs = [r[0] for r in graph.query(
        "MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse) "
        "WHERE coalesce(c.is_current,false)=true RETURN c.lms_id", {"email": email}).result_set]
    portal = _portal_url(email)
    base = f"{urlparse(portal).scheme}://{urlparse(portal).netloc}"
    results = []
    async with async_playwright() as pw:
        b = await pw.chromium.connect_over_cdp(_cdp_endpoint())
        ctx = None
        try:
            ctx = await b.new_context(); await ctx.clear_cookies()
            page = await ctx.new_page()
            await _login({"portal_url": portal},
                         {"configurable": {"ctx": {"page": page, "username": user, "password": pwd}}})
            for off in offs:
                results.append(await capture_one(page, ctx, base, email, off))
        finally:
            if ctx is not None:
                try: await ctx.close()
                except Exception: pass
    return {"status": "ok", "results": results}
