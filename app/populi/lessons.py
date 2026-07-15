"""Populi Lessons ingestion — the course's real structure.

A Populi course is taught week by week through **Lessons**: each lesson page
carries the professor's own summary prose, the week's files, and external
LINKS to primary sources. The files-only sync missed the links and the
professor's voice entirely — both are core student material (Travis,
2026-07-11). This module crawls the lessons, stores the structure, and feeds
every piece of content into the SAME GridFS → embed_materials pipeline the
files use, so retrieval, key points, and concepts all see it with zero new
plumbing:

  (:LMSCourse)-[:HAS_LESSON]->(:LMSLesson {lms_id, title, position, summary})
  (:LMSCourse)-[:HAS_RESOURCE]->(:LMSResource ...)
      kind='Link'            — fetched target text (or raw PDF bytes) in GridFS
      kind='Lesson Summary'  — the professor's prose as text/plain in GridFS
      both carry lesson_id, so the course page can group by week.

Lesson pages are composed of ``.lesson-section`` blocks:
  -heading   the week title            -content  professor prose (in an IFRAME)
  -file      an attached file          -link     an external URL + label
Confirmed live on GME PAT I (offering 10735104), 2026-07-11.

Idempotent: lessons MERGE on lms_id; link/summary resources skip refetch when
they already carry mongo_id (summaries refetch when the prose hash changes).
"""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timezone

from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from app.mongo_driver import get_db
from app.neo4j_driver import get_student_graph
from app.populi.readable import extract_readable, is_video_url

logger = logging.getLogger(__name__)

MAX_LINK_BYTES = 8 * 1024 * 1024   # match material_extractor's cap
FETCH_TIMEOUT_MS = 25_000

LESSONS_INDEX_JS = r"""
() => {
  const out = []; const seen = {};
  document.querySelectorAll('a[href*="/lessons/"]').forEach(a => {
    const m = (a.getAttribute('href') || '').match(/\/lessons\/(\d+)\/show/);
    const t = (a.textContent || '').trim();
    if (m && t && !seen[m[1]]) { seen[m[1]] = 1; out.push({ id: m[1], title: t }); }
  });
  return out;
}
"""

LESSON_SECTIONS_JS = r"""
() => {
  const secs = [];
  document.querySelectorAll('.lesson-section').forEach(s => {
    const cls = (s.className || '').toString();
    if (cls.includes('lesson-section-link')) {
      const a = [...s.querySelectorAll('a[href]')].find(x => /^https?:/i.test(x.getAttribute('href') || ''));
      if (a) secs.push({ type: 'link', label: (a.textContent || '').trim(),
                         url: a.getAttribute('href') });
    } else if (cls.includes('lesson-section-file')) {
      const a = [...s.querySelectorAll('a[href*="/files/"]')].find(x => (x.textContent || '').trim());
      const m = a ? (a.getAttribute('href') || '').match(/\/files\/(\d+)/) : null;
      if (m) secs.push({ type: 'file', file_id: m[1] });
    } else if (cls.includes('lesson-section-content')) {
      const fr = s.querySelector('iframe');
      secs.push({ type: 'content', src: fr ? fr.getAttribute('src') : null,
                  text: fr ? '' : (s.innerText || '').trim() });
    } else if (cls.includes('lesson-section-heading')) {
      secs.push({ type: 'heading', text: (s.innerText || '').trim() });
    }
  });
  return secs;
}
"""


async def _stable_eval(page, js: str, *, settle_ms: int = 700,
                       timeout_ms: int = 9000) -> list:
    """Evaluate a list-extractor until its length is stable across two polls.
    Populi renders index rows asynchronously AFTER navigation completes — a
    single evaluate races the render and silently under-captures (DT I: 1 of
    7 lessons). Generic fix: poll until the count stops growing."""
    import asyncio as _aio
    prev, out, waited = -1, [], 0
    while waited <= timeout_ms:
        out = await page.evaluate(js) or []
        if len(out) == prev and out:
            return out
        prev = len(out)
        await _aio.sleep(settle_ms / 1000)
        waited += settle_ms
    return out


def _html_to_text(body: bytes) -> str:
    # Populi's own content iframes: bare prose, no chrome — full sweep is right
    from app.populi.readable import full_page_text
    return full_page_text(body)


async def crawl_course_lessons(page, base: str, offering_id: str) -> list[dict]:
    """Walk the lessons index + each lesson page in the authenticated browser.
    Returns [{id, title, position, summary, links[], file_ids[]}]."""
    await page.goto(f"{base}/router/courseofferings/{offering_id}/lessons/index",
                    wait_until="domcontentloaded", timeout=30000)
    try:
        # row anchors specifically — the sidebar 'Lessons' nav link also
        # matches a bare /lessons/ selector and satisfies the wait before
        # the rows have rendered (the DT I 1-of-7 bug)
        await page.wait_for_selector('a[href*="/lessons/"][href*="/show"]', timeout=12000)
    except Exception:
        return []
    lessons = await _stable_eval(page, LESSONS_INDEX_JS)
    out = []
    for pos, les in enumerate(lessons):
        lid = les["id"]
        try:
            await page.goto(f"{base}/router/courseofferings/{offering_id}/lessons/{lid}/show",
                            wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_selector(".lesson-section", timeout=10000)
            try:
                # the professor-prose iframe is injected AND navigated by JS —
                # it never carries a src attribute, so give it a beat to attach
                await page.wait_for_selector(".lesson-section-content iframe", timeout=6000)
                await page.wait_for_timeout(1200)
            except Exception:
                pass
            secs = await page.evaluate(LESSON_SECTIONS_JS) or []
        except Exception as e:
            # store the shell rather than silently dropping the lesson — the
            # gap report then shows it as prose-less instead of nonexistent
            logger.warning("[populi lessons] lesson %s failed: %s", lid, e)
            out.append({"id": lid, "title": les["title"], "position": pos,
                        "summary_inline": [], "content_srcs": [],
                        "links": [], "file_ids": []})
            continue
        summary_parts, content_srcs, links, file_ids = [], [], [], []
        # content frames are only visible on page.frames (no src attribute)
        for fr in page.frames:
            u = fr.url or ""
            if f"/lessons/{lid}/" in u and u.rstrip("/").endswith("/content"):
                content_srcs.append(u)
        for sec in secs:
            if sec["type"] == "content":
                if sec.get("src"):
                    src = sec["src"]
                    src = src if src.startswith("http") else base + src
                    if src not in content_srcs:
                        content_srcs.append(src)
                elif sec.get("text"):
                    summary_parts.append(sec["text"])
            elif sec["type"] == "link" and sec.get("url"):
                links.append({"label": sec.get("label") or sec["url"], "url": sec["url"]})
            elif sec["type"] == "file" and sec.get("file_id"):
                file_ids.append(sec["file_id"])
        out.append({"id": lid, "title": les["title"], "position": pos,
                    "summary_inline": summary_parts, "content_srcs": content_srcs,
                    "links": links, "file_ids": file_ids})
    return out


async def persist_course_lessons(context, email: str, offering_id: str,
                                 base: str, lessons: list[dict]) -> dict:
    """Store lesson structure + fetch link targets + park the professor's
    prose — everything content-bearing lands in GridFS so embed_materials
    picks it up exactly like a file."""
    graph = get_student_graph(email)
    bucket = AsyncIOMotorGridFSBucket(get_db(), bucket_name="populi_materials")
    now = datetime.now(timezone.utc).isoformat()
    # capture-verification contract: what the index CLAIMED vs what we hold.
    # course_gaps compares this against stored :LMSLesson count — the check
    # that would have caught the DT I 1-of-7 silent loss immediately.
    graph.query(
        "MATCH (c:LMSCourse {lms_id:$off}) "
        "SET c.lessons_index_count = $n, c.lessons_synced_at = $now",
        {"off": offering_id, "n": len(lessons or []), "now": now})
    n_links = n_sums = 0
    for les in lessons or []:
        lid = les["id"]
        # assemble the professor's prose: inline text + iframe content pages
        # fetched through the authenticated session (reliable, no frame races)
        parts = list(les.get("summary_inline") or [])
        for src in les.get("content_srcs") or []:
            try:
                resp = await context.request.get(src, timeout=FETCH_TIMEOUT_MS)
                if resp.status == 200:
                    txt = _html_to_text(await resp.body())
                    if txt:
                        parts.append(txt)
            except Exception as e:
                logger.warning("[populi lessons] content fetch failed %s: %s", src, e)
        les["summary"] = "\n\n".join(parts).strip()
        graph.query(
            """
            MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $off})
            MERGE (c)-[:HAS_LESSON]->(l:LMSLesson {lms_id: $lid})
            SET l.title = $title, l.position = $pos, l.summary = $summary,
                l.student_email = $email, l.url = $url, l.updated_at = $now
            """,
            {"email": email, "off": offering_id, "lid": lid, "title": les["title"],
             "pos": les["position"], "summary": les.get("summary") or "",
             "url": f"{base}/router/courseofferings/{offering_id}/lessons/{lid}/show",
             "now": now})
        # tag the week's files with their lesson (files themselves synced already)
        for fid in les.get("file_ids") or []:
            graph.query("MATCH (r:LMSResource {lms_id: $fid}) SET r.lesson_id = $lid",
                        {"fid": fid, "lid": lid})

        # ── the professor's prose → a text/plain resource ──
        summary = (les.get("summary") or "").strip()
        if len(summary) >= 80:
            rid = f"lesson-{lid}"
            digest = hashlib.sha256(summary.encode()).hexdigest()[:16]
            row = graph.query(
                "MATCH (r:LMSResource {lms_id: $rid}) RETURN r.summary_hash, r.mongo_id",
                {"rid": rid}).result_set
            if not (row and row[0][0] == digest and row[0][1]):
                grid_id = await bucket.upload_from_stream(
                    f"{les['title']} — professor's notes.txt", summary.encode(),
                    metadata={"student_email": email, "offering_id": offering_id,
                              "lesson_id": lid, "content_type": "text/plain",
                              "source": "populi-lesson"})
                graph.query(
                    """
                    MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $off})
                    MERGE (c)-[:HAS_RESOURCE]->(r:LMSResource {lms_id: $rid})
                    SET r.name = $name, r.kind = 'Lesson Summary', r.lesson_id = $lid,
                        r.mongo_id = $mid, r.content_type = 'text/plain',
                        r.bytes = $b, r.summary_hash = $h, r.platform = 'populi',
                        r.embed_status = null, r.updated_at = $now
                    """,
                    {"email": email, "off": offering_id, "rid": rid, "lid": lid,
                     "name": f"{les['title']} — professor's notes",
                     "mid": str(grid_id), "b": len(summary.encode()),
                     "h": digest, "now": now})
                n_sums += 1

        # ── external links → fetch target, store readable content ──
        for link in les.get("links") or []:
            url = link["url"]
            rid = "link-" + hashlib.sha256(url.encode()).hexdigest()[:12]
            graph.query(
                """
                MATCH (s:Student {email: $email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id: $off})
                MERGE (c)-[:HAS_RESOURCE]->(r:LMSResource {lms_id: $rid})
                SET r.name = $name, r.kind = 'Link', r.url = $url,
                    r.lesson_id = $lid, r.platform = 'populi', r.updated_at = $now
                """,
                {"email": email, "off": offering_id, "rid": rid,
                 "name": link["label"], "url": url, "lid": lid, "now": now})
            row = graph.query("MATCH (r:LMSResource {lms_id: $rid}) RETURN r.mongo_id",
                              {"rid": rid}).result_set
            if row and row[0][0]:
                continue                                   # already fetched
            if is_video_url(url):
                # video pages are player chrome, not a reading — leave the
                # resource as a link-out instead of storing junk text
                graph.query("MATCH (r:LMSResource {lms_id: $rid}) "
                            "SET r.fetch_status = 'video'", {"rid": rid})
                continue
            try:
                resp = await context.request.get(url, timeout=FETCH_TIMEOUT_MS)
                body = await resp.body()
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip()
                ok = resp.status == 200 and body and len(body) <= MAX_LINK_BYTES
            except Exception as e:
                logger.warning("[populi lessons] link fetch failed %s: %s", url, e)
                ok, body, ctype = False, b"", ""
            if not ok:
                graph.query("MATCH (r:LMSResource {lms_id: $rid}) "
                            "SET r.fetch_status = 'failed'", {"rid": rid})
                continue
            if "html" in ctype:
                body = extract_readable(body, url).encode()
                ctype = "text/plain"
            grid_id = await bucket.upload_from_stream(
                f"{link['label']}.txt" if ctype == "text/plain" else link["label"], body,
                metadata={"student_email": email, "offering_id": offering_id,
                          "lesson_id": lid, "content_type": ctype, "url": url,
                          "source": "populi-link"})
            graph.query(
                "MATCH (r:LMSResource {lms_id: $rid}) "
                "SET r.mongo_id = $mid, r.content_type = $ct, r.bytes = $b, "
                "    r.fetch_status = 'ok', r.embed_status = null",
                {"rid": rid, "mid": str(grid_id), "ct": ctype, "b": len(body)})
            n_links += 1
            logger.info("[populi lessons] stored link %s (%d bytes)", link["label"], len(body))
    return {"lessons": len(lessons or []), "links_stored": n_links,
            "summaries_stored": n_sums}


_WEEK_RE = re.compile(r"week\s*(\d+)", re.I)
_NUM_RE = re.compile(r"\d+")


def _title_nums(t: str) -> set[int]:
    """Every unit number a title claims, range-aware: 'Weeks 1 and 2' → {1,2},
    'Lesson 3' → {3}, 'Weeks 5-6' → {5,6}. Week/lesson/module/unit share one
    numbering in practice (COMP I: assignment 'Week 3' ↔ lesson 'Lesson 3')."""
    return {int(n) for n in _NUM_RE.findall(t or "") if int(n) < 200}


async def map_assignments_to_lessons(email: str, offering_id: str) -> dict:
    """One LLM-built map per course: assignment_id → lesson_id (or null for
    course-wide work). Professors name things every way imaginable — Week N,
    Lesson N, 'Weeks 1 and 2', topic-only — so the model does the matching
    (agentic, not rules; validated across 3 differently-named courses).
    Cached on the course node, keyed by the hash of both title lists."""
    import json as _json
    from app.qwen import QwenError, chat_json
    graph = get_student_graph(email)
    lessons = [(r[0], r[1] or "") for r in graph.query(
        "MATCH (c:LMSCourse {lms_id:$off})-[:HAS_LESSON]->(l:LMSLesson) "
        "RETURN l.lms_id, l.title ORDER BY l.position",
        {"off": offering_id}).result_set]
    asgs = [(r[0], r[1] or "") for r in graph.query(
        "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})"
        "-[:HAS_ASSIGNMENT]->(a:LMSAssignment) RETURN a.lms_id, a.title",
        {"e": email, "off": offering_id}).result_set]
    if not lessons or not asgs:
        return {}
    digest = hashlib.sha256(_json.dumps([lessons, asgs]).encode()).hexdigest()[:16]
    row = graph.query(
        "MATCH (c:LMSCourse {lms_id:$off}) RETURN c.asg_map_json, c.asg_map_hash",
        {"off": offering_id}).result_set
    if row and row[0][0] and row[0][1] == digest:
        try:
            return _json.loads(row[0][0])
        except Exception:
            pass
    mapping: dict = {}
    try:
        out = await chat_json(
            [{"role": "system", "content":
                '/no_think Output ONLY {"map":{"<assignment_id>":"<lesson_id or null>"}}. '
                "Assign each assignment to the lesson it belongs to. Match by unit "
                "number (week/lesson/module/unit share one numbering: assignment "
                "'Week 3' belongs to lesson 'Lesson 3'), by ranges ('Weeks 1 and 2' "
                "covers 1 and 2), and by topic when titles share a subject. "
                "Course-wide work (finals, projects with no unit) → null. Map EVERY "
                "assignment id; never invent lesson ids."},
             {"role": "user", "content":
                "LESSONS:\n" + "\n".join(f"  {i} :: {t}" for i, t in lessons)
                + "\n\nASSIGNMENTS:\n" + "\n".join(f"  {i} :: {t}" for i, t in asgs)}],
            max_tokens=900, temperature=0.0)
        raw = (out or {}).get("map") or {}
        lesson_ids = {i for i, _ in lessons}
        lesson_titles = dict(lessons)
        asg_titles = dict(asgs)
        mapping = {}
        for a, l in raw.items():
            if not l or str(l) not in lesson_ids:
                continue
            # deterministic veto: when both titles carry unit numbers and they
            # don't intersect, the model force-mapped (e.g. 'Weeks 3 and 4' →
            # lesson 'Weeks 1 and 2' because it was the only lesson). Drop it —
            # course-wide is more honest than the wrong week.
            an = _title_nums(asg_titles.get(str(a), ""))
            ln = _title_nums(lesson_titles.get(str(l), ""))
            if an and ln and not (an & ln):
                continue
            mapping[str(a)] = str(l)
    except QwenError as e:
        logger.warning("[populi map] model unavailable, number fallback: %s", e)
    if not mapping:
        # fallback: number-set intersection (range-aware)
        lnums = [(lid, _title_nums(t)) for lid, t in lessons]
        for aid, at in asgs:
            an = _title_nums(at)
            best = max(((lid, len(an & ln)) for lid, ln in lnums if an & ln),
                       key=lambda x: x[1], default=None)
            if best:
                mapping[aid] = best[0]
    graph.query(
        "MATCH (c:LMSCourse {lms_id:$off}) "
        "SET c.asg_map_json = $j, c.asg_map_hash = $h",
        {"off": offering_id, "j": _json.dumps(mapping), "h": digest})
    return mapping


ASSIGNMENTS_INDEX_JS = r"""
() => {
  // The index TABLE is part of the master record: Populi states each
  // assignment's Type / Points / Due / Availability / % of Course there.
  // Columns are resolved BY HEADER NAME (never position) so any course's
  // table shape works; rows outside a recognized table still fall back to
  // bare link harvesting.
  const out = []; const seen = {};
  for (const tb of document.querySelectorAll('table')) {
    const rows = [...tb.querySelectorAll('tr')];
    let idx = null;
    for (const tr of rows) {
      const cells = [...tr.children].filter(c => /^(TD|TH)$/.test(c.tagName));
      // Populi duplicates some cell content in a hidden responsive node —
      // textContent then doubles ("…11:59pmJun 12…"); halve exact doublings
      const texts = cells.map(c => {
        const t = (c.textContent || '').trim().replace(/\s+/g, ' ');
        const h = t.length / 2;
        return (t.length % 2 === 0 && t.slice(0, h) === t.slice(h)) ? t.slice(0, h) : t;
      });
      if (!idx) {
        const low = texts.map(t => t.toLowerCase());
        if (low.includes('name')) {
          idx = {};
          low.forEach((h, i) => { if (h) idx[h] = i; });
        }
        continue;
      }
      const a = tr.querySelector('a[href*="/assignments/"]');
      const m = a && (a.getAttribute('href') || '').match(/\/assignments\/(\d+)\/show/);
      if (!m || seen[m[1]]) continue;
      const get = k => idx[k] !== undefined ? (texts[idx[k]] || '') : '';
      seen[m[1]] = 1;
      out.push({ id: m[1], title: (a.textContent || '').trim(),
                 type: get('type'), points: get('points'), due: get('due'),
                 window: get('availability'), weight: get('% of course'),
                 group: get('group') });
    }
  }
  document.querySelectorAll('a[href*="/assignments/"]').forEach(a => {
    const m = (a.getAttribute('href') || '').match(/\/assignments\/(\d+)\/show/);
    const t = (a.textContent || '').trim();
    if (m && t && !seen[m[1]]) { seen[m[1]] = 1; out.push({ id: m[1], title: t }); }
  });
  return out;
}
"""


async def crawl_course_assignments(page, base: str, offering_id: str) -> list[dict]:
    """The assignments index is the MASTER RECORD of what the essays are and
    their requirements (Travis, 2026-07-11). Walk it and capture each
    assignment's full prompt text from its show page."""
    await page.goto(f"{base}/router/courseofferings/{offering_id}/assignments/index",
                    wait_until="domcontentloaded", timeout=30000)
    try:
        await page.wait_for_selector('a[href*="/assignments/"][href*="/show"]', timeout=12000)
    except Exception:
        return []
    rows = await _stable_eval(page, ASSIGNMENTS_INDEX_JS)
    out = []
    for a in rows:
        aid = a["id"]
        try:
            await page.goto(f"{base}/router/courseofferings/{offering_id}/assignments/{aid}/show",
                            wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_selector(".course_offering_singlecol", timeout=10000)
            text = await page.evaluate(
                "() => (document.querySelector('.course_offering_singlecol')||{}).innerText || ''")
        except Exception as e:
            logger.warning("[populi assignments] %s failed: %s", aid, e)
            continue
        text = (text or "").strip()
        # the container leads with the assignment title — drop that line
        if text.startswith(a["title"]):
            text = text[len(a["title"]):].strip()
        out.append({"id": aid, "title": a["title"], "requirements": text,
                    "type": a.get("type") or "", "points": a.get("points") or "",
                    "due": a.get("due") or "", "window": a.get("window") or "",
                    "weight": a.get("weight") or ""})
    return out


def _populi_dt_to_iso(text: str) -> str:
    """'Aug 21, 2026 11:59pm' → '2026-08-21T23:59:00'. For availability
    windows ('Jun 12, ... to Aug 21, ...') the END is the deadline. Returns
    '' when unparseable — never guesses."""
    t = (text or "").strip()
    if not t or t == "--":
        return ""
    if " to " in t:
        t = t.rsplit(" to ", 1)[-1].strip()
    for fmt in ("%b %d, %Y %I:%M%p", "%b %d, %Y", "%m/%d/%Y %I:%M%p", "%m/%d/%Y"):
        try:
            return datetime.strptime(t, fmt).isoformat()
        except ValueError:
            continue
    return ""


def persist_course_assignments(email: str, offering_id: str, assignments: list[dict]) -> int:
    """Write the crawled requirements as the assignment's authoritative
    description. MERGE so an assignment the API sync hasn't seen yet still
    lands under the course."""
    graph = get_student_graph(email)
    now = datetime.now(timezone.utc).isoformat()
    graph.query(
        "MATCH (c:LMSCourse {lms_id:$off}) "
        "SET c.assignments_index_count = $n, c.assignments_synced_at = $now",
        {"off": offering_id, "n": len(assignments or []), "now": now})
    n = 0
    for a in assignments or []:
        if not a.get("requirements"):
            continue
        graph.query(
            """
            MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
            MERGE (c)-[:HAS_ASSIGNMENT]->(x:LMSAssignment {lms_id:$aid})
            SET x.title = coalesce(x.title, $title), x.student_email = $email,
                x.description = $req, x.requirements_source = 'populi-assignments-index',
                x.due_date = CASE WHEN $due_iso <> '' THEN $due_iso ELSE x.due_date END,
                x.populi_type = CASE WHEN $ptype <> '' THEN $ptype ELSE x.populi_type END,
                x.points = CASE WHEN $points <> '' THEN $points ELSE x.points END,
                x.due_window = CASE WHEN $window <> '' THEN $window ELSE x.due_window END,
                x.weight_pct = CASE WHEN $weight <> '' THEN $weight ELSE x.weight_pct END,
                x.updated_at = $now
            """,
            {"email": email, "off": offering_id, "aid": a["id"],
             "title": a["title"], "req": a["requirements"],
             "due_iso": (_populi_dt_to_iso(a.get("due") or "")
                         or _populi_dt_to_iso(a.get("window") or "")),
             "ptype": a.get("type") or "", "points": a.get("points") or "",
             "window": a.get("window") or "", "weight": a.get("weight") or "",
             "now": now})
        n += 1
    return n


_PAPERISH = re.compile(r"\b(essay|paper|report|research|thesis|exegesis)\b", re.I)
_DISCUSSish = re.compile(r"\bdiscussion\b", re.I)


def _kind_fallback(title: str, req: str) -> str:
    t = f"{title} {req[:400]}"
    if _PAPERISH.search(t):
        return "essay"
    if _DISCUSSish.search(t):
        return "discussion"
    return "other"


_CHROME_LINE = re.compile(
    r"^(?:\d+px|\d+\s*WORDS?|Save|Submit|Post|Comment|Comments|File|Video|Audio|"
    r"Photo|Grade|Grade-only|Essay|Discussion|Test|\||\d+ points?|"
    r"\d+\s*/\s*\d+ points?|There are no comments about this assignment)$", re.I)


def _fold(t: str) -> str:
    """Normalization for verbatim comparison: curly quotes/dashes folded,
    whitespace collapsed, case dropped."""
    t = (t.replace("\u2019", "'").replace("\u2018", "'")
          .replace("\u201c", '"').replace("\u201d", '"')
          .replace("\u2013", "-").replace("\u2014", "-").replace("\u2026", "..."))
    return re.sub(r"\s+", " ", t).strip().lower()


def _is_verbatim(clean: str, raw: str) -> bool:
    """Every sentence/line fragment of `clean` must appear literally in `raw`.
    This is the fail-closed gate that makes hallucinated requirements
    structurally impossible: output ⊆ input, or the output is discarded."""
    nraw = _fold(raw)
    for line in clean.splitlines():
        for frag in re.split(r"(?<=[.!?])\s+", line):
            f = _fold(frag)
            if len(f) > 3 and f not in nraw:
                return False
    return True


def _strip_chrome(raw: str) -> str:
    """Deterministic fallback: drop the obvious Populi submission-UI lines
    (word counters, Save/Submit, comment widgets) from a /show capture."""
    keep = []
    for ln in (raw or "").splitlines():
        t = ln.strip()
        if not t or _CHROME_LINE.match(t):
            continue
        if t.startswith("Your grade for this assignment"):
            continue
        keep.append(t)
    return "\n".join(keep).strip()


async def distill_requirements(email: str, offering_id: str) -> int:
    """The assignments /show capture includes Populi's own submission UI
    (font sizes, word counters, Save/Submit, comment tools). Distill the
    instructor's actual instruction into a.description_clean — VERBATIM
    sentences only, model never paraphrases; cached by description hash.
    a.description stays raw: the master record is never rewritten."""
    from app.qwen import QwenError, chat_json
    graph = get_student_graph(email)
    rows = graph.query(
        """
        MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
              -[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        RETURN a.lms_id, coalesce(a.title,''), coalesce(a.description,''),
               a.desc_clean_hash
        """, {"e": email, "off": offering_id}).result_set
    n = 0
    for aid, title, desc, dhash in rows:
        if not (desc or "").strip():
            continue
        digest = hashlib.sha256(b"v2|" + desc.encode()).hexdigest()[:16]
        if dhash == digest:
            continue
        clean = ""
        try:
            out = await chat_json(
                [{"role": "system", "content":
                    '/no_think Output ONLY {"instruction":"..."}. The user pastes a '
                    "raw scrape of an LMS assignment page. Extract the instructor's "
                    "instruction text — every sentence that tells the student what to "
                    "do, requirements, word counts, topics, due details — COPIED "
                    "VERBATIM, in order. Drop interface chrome: buttons (Save/Submit/"
                    "Post), grade widgets, comment/file/video tools, font sizes, word "
                    "counters, type labels. Never paraphrase, never add words."},
                 {"role": "user", "content": f"Title: {title}\n\n{desc[:4000]}"}],
                max_tokens=900, temperature=0.0)
            clean = str((out or {}).get("instruction") or "").strip()
        except QwenError:
            pass
        if clean and not _is_verbatim(clean, desc):
            # the model added words that are not in the capture — a
            # fabricated requirement is worse than a raw one. Discard.
            logger.warning("[populi distill] %s: model output failed the "
                           "verbatim gate — falling back to chrome-strip", aid)
            clean = ""
        if not clean:
            clean = _strip_chrome(desc)
        graph.query(
            "MATCH (a:LMSAssignment {lms_id:$aid}) "
            "SET a.description_clean = $c, a.desc_clean_hash = $h",
            {"aid": aid, "c": clean, "h": digest})
        n += 1
    return n


async def classify_assignments(email: str, offering_id: str) -> int:
    """Type each assignment (essay | discussion | other) so the UI only offers
    the Socratic paper builder where a paper is actually asked for (Travis,
    2026-07-11: Week 1 is discussion-only — no builder there). Qwen decides
    from the master-record requirements; keyword fallback if the model is
    away. Cached by requirements hash."""
    from app.qwen import QwenError, chat_json
    graph = get_student_graph(email)
    rows = graph.query(
        """
        MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
              -[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        RETURN a.lms_id, a.title, coalesce(a.description,''),
               a.deliverable_kind, a.kind_hash, coalesce(a.populi_type,'')
        """, {"e": email, "off": offering_id}).result_set
    n = 0
    for aid, title, desc, kind, khash, ptype in rows:
        digest = hashlib.sha256(f"{title}|{desc}|{ptype}".encode()).hexdigest()[:16]
        if kind and khash == digest:
            continue
        # the index's own Type column is the master record — never ask the
        # model something Populi states outright. Ambiguous types (Grade-only,
        # Other…) still go to the model with the requirements text.
        _pt = ptype.strip().lower()
        decided = ("essay" if _pt in ("essay", "paper") else
                   "discussion" if _pt == "discussion" else "")
        try:
            if not decided:
                out = await chat_json(
                    [{"role": "system", "content":
                        '/no_think Output ONLY {"kind":"essay|discussion|other"}. '
                        "Classify what this assignment asks the student to PRODUCE: "
                        "essay = a written paper/essay/report the student authors; "
                        "discussion = participation in a class discussion/forum; "
                        "other = anything else (exam, quiz, presentation, reading)."},
                     {"role": "user", "content": f"Title: {title}\nRequirements: {desc[:1200]}"}],
                    max_tokens=24, temperature=0.0)
                v = str((out or {}).get("kind") or "").strip().lower()
                if v in ("essay", "discussion", "other"):
                    decided = v
        except QwenError:
            pass
        if not decided:
            decided = _kind_fallback(title or "", desc or "")
        graph.query(
            "MATCH (a:LMSAssignment {lms_id:$aid}) "
            "SET a.deliverable_kind = $k, a.kind_hash = $h",
            {"aid": aid, "k": decided, "h": digest})
        n += 1
    return n


def build_course_weeks(email: str, offering_id: str) -> list[dict]:
    """The course as ONE week-first hierarchy (Travis, 2026-07-11: 100% of the
    material lives under its week — no separate files/assignments sections).
    Assignments attach to their week by the 'Week N' in their title; anything
    that can't be placed lands in a final 'Course-wide' group."""
    graph = get_student_graph(email)
    import json as _json
    weeks = read_course_lessons(email, offering_id)
    for w in weeks:
        w["assignments"] = []
    by_id = {w["id"]: w for w in weeks}
    by_nums = [(w, _title_nums(w.get("title") or "")) for w in weeks]
    mrow = graph.query(
        "MATCH (c:LMSCourse {lms_id:$off}) RETURN c.asg_map_json",
        {"off": offering_id}).result_set
    asg_map = {}
    if mrow and mrow[0][0]:
        try:
            asg_map = _json.loads(mrow[0][0])
        except Exception:
            pass
    extra = {"id": "", "title": "Course-wide", "position": 10**6, "summary": "",
             "files": [], "links": [], "assignments": [], "_wk": None}

    rows = graph.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
              -[:HAS_ASSIGNMENT]->(a:LMSAssignment)
        RETURN a.lms_id, a.title, a.due_date, coalesce(a.points,''),
               coalesce(a.deliverable_kind,''),
               coalesce(coalesce(a.description_clean, a.description),''),
               coalesce(a.due_window,''), coalesce(a.weight_pct,'')
        ORDER BY coalesce(a.due_date,'9999') ASC, a.title ASC
        """, {"email": email, "off": offering_id})
    for aid, title, due, points, kind, desc, window, weight in rows.result_set:
        target = by_id.get(asg_map.get(str(aid) if aid is not None else ""))
        if target is None:
            an = _title_nums(title or "")
            best = max(((w, len(an & ln)) for w, ln in by_nums if an & ln),
                       key=lambda x: x[1], default=None)
            target = best[0] if best else None
        (target or extra)["assignments"].append(
            {"id": aid, "title": title or "Assignment", "due": due or "",
             "points": points or "", "window": window or "", "weight": weight or "",
             "kind": kind or _kind_fallback(title or "", desc or ""),
             "requirements": desc or ""})

    # files that never got a lesson tag still deserve a home
    placed = {f["id"] for w in weeks for f in w["files"]}
    res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id:$off})-[:HAS_RESOURCE]->(r:LMSResource)
        WHERE r.lesson_id IS NULL AND coalesce(r.kind,'') <> 'Lesson Summary'
        RETURN r.lms_id, r.name, r.kind, r.url, r.mongo_id, r.video_id
        """, {"off": offering_id})
    for rid, name, kind, url, mongo_id, video_id in res.result_set:
        if rid in placed:
            continue
        item = {"id": rid, "name": name or "", "kind": kind or "", "url": url or "",
                "ingested": bool(mongo_id), "video": bool(video_id), "fetch_status": ""}
        (extra["links"] if kind in ("Link", "Video") else extra["files"]).append(item)

    if extra["assignments"] or extra["files"] or extra["links"]:
        weeks.append(extra)
    for w in weeks:
        w.pop("_wk", None)
    return weeks


async def lesson_key_points(email: str, offering_id: str, lesson_id: str) -> list[str]:
    """3-5 bullet key points of the professor's weekly summary — synthesised
    from THAT text only (no invention), cached on the lesson node keyed by the
    summary's hash so it regenerates only when the professor edits the week."""
    import json as _json
    graph = get_student_graph(email)
    row = graph.query(
        """
        MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(:LMSCourse {lms_id:$off})
              -[:HAS_LESSON]->(l:LMSLesson {lms_id:$lid})
        RETURN l.summary, l.bullets_json, l.bullets_hash
        """, {"e": email, "off": offering_id, "lid": lesson_id}).result_set
    if not row or not (row[0][0] or "").strip():
        return []
    summary, cached, cached_hash = row[0]
    digest = hashlib.sha256(summary.encode()).hexdigest()[:16]
    if cached and cached_hash == digest:
        try:
            return _json.loads(cached)
        except Exception:
            pass
    from app.qwen import QwenError, chat_json
    sys_p = ('/no_think Output ONLY {"points":["..."]}. Distill the professor'
             "'s weekly summary into 3-5 crisp bullet points: what he wants the "
             "student to focus on, read, and take away this week. Use ONLY what "
             "the summary says — never invent readings, dates, or claims. Each "
             "point one sentence, concrete, in plain student-facing language.")
    try:
        out = await chat_json([{"role": "system", "content": sys_p},
                               {"role": "user", "content": f"WEEKLY SUMMARY:\n{summary[:5000]}"}],
                              max_tokens=500, temperature=0.2)
        points = [str(x).strip() for x in (out.get("points") or []) if str(x).strip()][:5]
    except QwenError as e:
        logger.warning("[lesson keypoints] model unavailable: %s", e)
        return []
    if points:
        graph.query(
            "MATCH (l:LMSLesson {lms_id:$lid}) "
            "SET l.bullets_json = $j, l.bullets_hash = $h",
            {"lid": lesson_id, "j": _json.dumps(points), "h": digest})
    return points


def read_week(email: str, offering_id: str, lesson_id: str) -> dict | None:
    """One week, complete: full professor summary, the week's assignments with
    live status (due, points, Socratic-paper progress), and its readings
    (files + links) with library availability."""
    graph = get_student_graph(email)
    weeks = build_course_weeks(email, offering_id)
    week = next((w for w in weeks if w.get("id") == lesson_id), None)
    if not week:
        return None
    # professor attached nothing to this week → surface EVERY course reading
    # (tagged with its home week) so the student never has to hunt for it
    if not (week.get("files") or week.get("links")):
        seen: set = set()
        all_files: list[dict] = []
        all_links: list[dict] = []
        for w in weeks:
            for f in w.get("files") or []:
                if f["id"] in seen:
                    continue
                seen.add(f["id"])
                all_files.append({**f, "src": w.get("title") or ""})
            for k in w.get("links") or []:
                if k["id"] in seen:
                    continue
                seen.add(k["id"])
                all_links.append({**k, "src": w.get("title") or ""})
        week["all_files"] = all_files
        week["all_links"] = all_links
    # paper progress per assignment: the student's Socratic build state
    # (papers live in Mongo now — append-only versioned store)
    from app.homework.paper_store import paper_progress_sync
    for a in week.get("assignments") or []:
        try:
            a["progress"] = paper_progress_sync(email, a["id"])
        except Exception:
            a["progress"] = None
    return week


def read_course_lessons(email: str, offering_id: str) -> list[dict]:
    """Weeks for the course page: each lesson with its files and links."""
    graph = get_student_graph(email)
    rows = graph.query(
        """
        MATCH (s:Student {email:$email})-[:ENROLLED_IN]->(c:LMSCourse {lms_id:$off})
              -[:HAS_LESSON]->(l:LMSLesson)
        RETURN l.lms_id, l.title, l.position, l.summary
        ORDER BY l.position
        """, {"email": email, "off": offering_id})
    lessons = [{"id": r[0], "title": r[1] or "", "position": r[2],
                "summary": r[3] or "", "files": [], "links": []}
               for r in rows.result_set]
    by_id = {l["id"]: l for l in lessons}
    res = graph.query(
        """
        MATCH (c:LMSCourse {lms_id:$off})-[:HAS_RESOURCE]->(r:LMSResource)
        WHERE r.lesson_id IS NOT NULL
        RETURN r.lms_id, r.name, r.kind, r.url, r.lesson_id, r.mongo_id,
               coalesce(r.fetch_status,''), r.video_id
        """, {"off": offering_id})
    for rid, name, kind, url, lid, mongo_id, fstat, video_id in res.result_set:
        l = by_id.get(lid)
        if not l:
            continue
        item = {"id": rid, "name": name or "", "kind": kind or "",
                "url": url or "", "ingested": bool(mongo_id),
                "video": bool(video_id), "fetch_status": fstat}
        if kind in ("Link", "Video"):
            l["links"].append(item)
        elif kind != "Lesson Summary":
            l["files"].append(item)
    return lessons
