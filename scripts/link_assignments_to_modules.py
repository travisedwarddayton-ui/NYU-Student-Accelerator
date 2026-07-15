"""Pull every module item from Canvas into the graph.

The original Brightspace crawler only stored modules + assignments + a
handful of resources, leaving modules like "Lectures" and "Study Guides"
visibly empty in the dashboard.  This script walks each course's modules
endpoint with `?include[]=content_details` and creates / wires:

  - Assignment / Quiz / Discussion items → MERGE HAS_ITEM edge from
    module to existing LMSAssignment.  Falls back to title match for
    Canvas Quiz items where content_id ≠ assignment lms_id.
  - File items                          → MERGE LMSResource (type=file)
                                            with download URL, link to
                                            module via HAS_RESOURCE.
  - Page items                          → MERGE LMSResource (type=page)
                                            with page_url.
  - ExternalUrl / ExternalTool items    → MERGE LMSResource (type=link).
  - SubHeader items                     → skipped (just visual labels).

After this script runs, the material extractor daemon (background worker)
will pick up any new LMSResource nodes and extract text + concepts.

Idempotent.  Run after every fresh login.

Usage:
    docker exec pac-student-platform-web-1 python /app/scripts/link_assignments_to_modules.py
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from datetime import datetime, timezone

import httpx

sys.path.insert(0, "/app")
from app.neo4j_driver import get_neo4j

EMAIL = "joel.bertram@spartans.ut.edu"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) Dio/module-linker"


def _course_host(course_lms_id: str) -> str:
    return "utampa.instructure.com"


def _cookies_for(email: str, host: str) -> dict[str, str]:
    driver = get_neo4j()
    with driver.session() as s:
        r = s.run(
            """
            MATCH (ps:PortalSession {student_email: $email})
            WHERE ps.status = 'active'
              AND (ps.university_domain = $host OR $host ENDS WITH ps.university_domain)
            RETURN ps.cookies_json AS cookies LIMIT 1
            """,
            email=email, host=host,
        ).single()
        if not r:
            r = s.run(
                "MATCH (ps:PortalSession {student_email: $email}) "
                "WHERE ps.status = 'active' RETURN ps.cookies_json AS cookies LIMIT 1",
                email=email,
            ).single()
    if not r:
        return {}
    raw = json.loads(r["cookies"])
    out: dict[str, str] = {}
    if isinstance(raw, list):
        for c in raw:
            n, v = c.get("name"), c.get("value")
            if n and v:
                out[n] = v
    elif isinstance(raw, dict):
        out = {k: v for k, v in raw.items() if isinstance(v, str)}
    return out


def _list_modules() -> list[dict]:
    driver = get_neo4j()
    with driver.session() as s:
        rows = s.run(
            """
            MATCH (c:LMSCourse {student_email: $e})-[:HAS_MODULE]->(m:LMSModule)
            RETURN c.lms_id AS course_lms_id, c.title AS course_title,
                   m.lms_id AS module_lms_id, m.title AS module_title
            ORDER BY c.title, m.position
            """,
            e=EMAIL,
        ).data()
    return rows


def _stable_resource_id(course_id: str, item_type: str, identifier: str) -> str:
    """Build a deterministic resource_id from (course, type, identifier).
    Base64-encoded SHA-1 hash truncated to 22 chars — short, URL-safe,
    collision-free across the student's graph."""
    raw = f"{course_id}:{item_type}:{identifier}".encode("utf-8")
    digest = hashlib.sha1(raw).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")[:22]


def _link_assignment(module_lms_id: str, content_id: str,
                    item_title: str | None, course_lms_id: str) -> bool:
    """Wire (LMSModule)-[:HAS_ITEM]->(LMSAssignment) by id, with a
    title-match fallback for Canvas Quiz items."""
    driver = get_neo4j()
    with driver.session() as s:
        r = s.run(
            """
            MATCH (m:LMSModule {student_email: $e, lms_id: $mid})
            MATCH (a:LMSAssignment {student_email: $e, lms_id: $aid})
            MERGE (m)-[:HAS_ITEM]->(a)
            SET a.module_lms_id = $mid
            RETURN a.lms_id AS hit
            """,
            e=EMAIL, mid=module_lms_id, aid=content_id,
        ).single()
        if r:
            return True
        if not item_title:
            return False
        r2 = s.run(
            """
            MATCH (c:LMSCourse {student_email: $e, lms_id: $cid})-[:HAS_ASSIGNMENT]->(a:LMSAssignment)
            WHERE toLower(trim(a.title)) = toLower($t)
            WITH a LIMIT 1
            MATCH (m:LMSModule {student_email: $e, lms_id: $mid})
            MERGE (m)-[:HAS_ITEM]->(a)
            SET a.module_lms_id = $mid
            RETURN a.lms_id AS hit
            """,
            e=EMAIL, mid=module_lms_id, cid=course_lms_id, t=item_title,
        ).single()
    return r2 is not None


def _upsert_resource(*, resource_id: str, course_lms_id: str, module_lms_id: str,
                    title: str, url: str, resource_type: str) -> bool:
    """MERGE an LMSResource node and wire it under both its course and
    its module.  Returns True if newly created."""
    now = datetime.now(timezone.utc).isoformat()
    driver = get_neo4j()
    with driver.session() as s:
        r = s.run(
            """
            MERGE (r:LMSResource {resource_id: $rid, student_email: $e})
            ON CREATE SET r.title = $title, r.url = $url,
                          r.resource_type = $rtype,
                          r.course_lms_id = $cid,
                          r.module_lms_id = $mid,
                          r.created_at = $now,
                          r.last_crawled_at = $now,
                          r.created_by = 'module_items_linker'
            ON MATCH  SET r.title = $title, r.url = $url,
                          r.resource_type = $rtype,
                          r.last_crawled_at = $now
            WITH r
            MATCH (c:LMSCourse {student_email: $e, lms_id: $cid})
            MERGE (c)-[:HAS_RESOURCE]->(r)
            WITH r
            OPTIONAL MATCH (m:LMSModule {student_email: $e, lms_id: $mid})
            FOREACH (mod IN CASE WHEN m IS NOT NULL THEN [m] ELSE [] END |
              MERGE (mod)-[:HAS_RESOURCE]->(r)
            )
            RETURN r.created_at = $now AS is_new
            """,
            e=EMAIL, rid=resource_id, cid=course_lms_id, mid=module_lms_id,
            title=title, url=url, rtype=resource_type, now=now,
        ).single()
    return bool(r and r["is_new"])


def _fetch_module_items(host: str, course_id: str, module_id: str,
                       cookies: dict[str, str]) -> list[dict]:
    url = (f"https://{host}/api/v1/courses/{course_id}/modules/{module_id}"
           f"/items?per_page=100&include[]=content_details")
    with httpx.Client(cookies=cookies, follow_redirects=True, timeout=30,
                      headers={"User-Agent": USER_AGENT, "Accept": "application/json"}) as c:
        r = c.get(url)
        r.raise_for_status()
    try:
        return r.json()
    except (ValueError, json.JSONDecodeError):
        return []


def main() -> None:
    modules = _list_modules()
    print(f"[modules] {len(modules)} modules to inspect\n")
    cookies_cache: dict[str, dict[str, str]] = {}
    counts = {
        "assignments_linked": 0, "assignments_missed": 0,
        "files_added": 0, "pages_added": 0, "links_added": 0,
        "subheaders_skipped": 0, "unknown_skipped": 0,
    }

    for m in modules:
        host = _course_host(m["course_lms_id"])
        if host not in cookies_cache:
            cookies_cache[host] = _cookies_for(EMAIL, host)
        try:
            items = _fetch_module_items(host, m["course_lms_id"],
                                        m["module_lms_id"], cookies_cache[host])
        except httpx.HTTPError as e:
            print(f"  [http-fail] {m['course_title'][:25]}/{m['module_title'][:30]}: {e}")
            continue
        if not items:
            continue

        kind_counts: dict[str, int] = {}
        for it in items:
            t = (it.get("type") or "").strip()
            kind_counts[t] = kind_counts.get(t, 0) + 1
            title = (it.get("title") or "").strip()

            if t in ("Assignment", "Quiz", "Discussion"):
                ok = _link_assignment(
                    m["module_lms_id"], str(it.get("content_id") or ""),
                    item_title=title, course_lms_id=m["course_lms_id"],
                )
                counts["assignments_linked" if ok else "assignments_missed"] += 1

            elif t == "File":
                content_id = str(it.get("content_id") or "")
                if not content_id:
                    counts["unknown_skipped"] += 1
                    continue
                # Direct download URL — Canvas serves the file at this path.
                url = it.get("url") or (
                    f"https://{host}/courses/{m['course_lms_id']}/files/{content_id}/download?download_frd=1"
                )
                rid = _stable_resource_id(m["course_lms_id"], "file", content_id)
                _upsert_resource(
                    resource_id=rid,
                    course_lms_id=m["course_lms_id"],
                    module_lms_id=m["module_lms_id"],
                    title=title or f"File {content_id}",
                    url=url, resource_type="file",
                )
                counts["files_added"] += 1

            elif t == "Page":
                page_url_slug = it.get("page_url") or ""
                url = it.get("url") or (
                    f"https://{host}/api/v1/courses/{m['course_lms_id']}/pages/{page_url_slug}"
                    if page_url_slug else None
                )
                if not url:
                    counts["unknown_skipped"] += 1
                    continue
                rid = _stable_resource_id(
                    m["course_lms_id"], "page", page_url_slug or url,
                )
                _upsert_resource(
                    resource_id=rid,
                    course_lms_id=m["course_lms_id"],
                    module_lms_id=m["module_lms_id"],
                    title=title or page_url_slug or "Untitled page",
                    url=url, resource_type="page",
                )
                counts["pages_added"] += 1

            elif t in ("ExternalUrl", "ExternalTool"):
                url = it.get("external_url") or it.get("url") or ""
                if not url:
                    counts["unknown_skipped"] += 1
                    continue
                rid = _stable_resource_id(m["course_lms_id"], "link", url)
                _upsert_resource(
                    resource_id=rid,
                    course_lms_id=m["course_lms_id"],
                    module_lms_id=m["module_lms_id"],
                    title=title or url,
                    url=url, resource_type="link",
                )
                counts["links_added"] += 1

            elif t == "SubHeader":
                counts["subheaders_skipped"] += 1
            else:
                counts["unknown_skipped"] += 1

        summary = ", ".join(f"{k}:{v}" for k, v in sorted(kind_counts.items()))
        print(f"  [{m['course_title'][:25]:25s}] {m['module_title'][:30]:30s}  → {summary}")

    print()
    print("=== TOTALS ===")
    for k, v in counts.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
