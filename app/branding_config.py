"""Institution → branding (logo) mapping.

Mirrors ``app/faith_config.py`` / ``app/lms_config.py``: per-institution
variation is **config, never code branches**. Each school renders its OWN logo
in the top nav and the document bar; an unknown institution falls back to the
generic Accelerator mark (handled in the templates).

Logos are localized under ``app/templates/static/branding/<domain>.<ext>`` and
served from ``/static`` — no external hotlink at render time (robust + offline,
in the spirit of the "no externals" constraint). To onboard a school:

  1. drop its logo at ``app/templates/static/branding/<domain>.<ext>``
     (or leave ``logo_url`` pointing at any absolute URL), and
  2. add an entry below keyed by the institution's domain.
"""
from __future__ import annotations

from typing import Optional, TypedDict


class Branding(TypedDict):
    name: str          # human-readable institution name (logo alt / nav sub-line)
    logo_url: str      # "/static/..." path (preferred) or absolute URL; "" → Accelerator mark


# Source of truth — keyed by institution domain (email domain / university_domain).
BRANDING_BY_INSTITUTION: dict[str, Branding] = {
    "gme.populiweb.com": {
        "name": "GME",
        "logo_url": "/static/branding/gme.populiweb.com.jpg",
    },
}


DEFAULT_BRANDING: Branding = {"name": "", "logo_url": ""}

# Dynamic layer — institutions harvested at first login (Mongo-backed).
# Same contract as the static table: config data, never code branches.
_DYNAMIC: dict[str, Branding] = {}


def register_branding(domain: str, name: str, logo_url: str) -> None:
    _DYNAMIC[domain.lower().strip()] = {"name": name, "logo_url": logo_url}


async def load_dynamic_branding() -> int:
    """Hydrate the in-process dynamic table from Mongo at startup."""
    from app.mongo_driver import get_db
    n = 0
    async for doc in get_db().institution_branding.find({}):
        register_branding(doc.get("domain", ""), doc.get("name", ""),
                          doc.get("logo_url", ""))
        n += 1
    return n


async def harvest_institution_branding(domain: str) -> bool:
    """First login from an unknown Populi campus: the school's PUBLIC login
    page carries its logo and name (e.g. <img src=… alt="Holy Sophia
    University">). Localize the image into GridFS (no hotlink at render —
    the repo's own rule) and register the branding. Idempotent; fail-soft:
    any failure just leaves the neutral Accelerator mark."""
    import logging
    import re as _re
    d = (domain or "").lower().strip()
    if not d or branding_for_institution(d) is not DEFAULT_BRANDING:
        return False                        # already branded (static or dynamic)
    log = logging.getLogger(__name__)
    try:
        import httpx
        from motor.motor_asyncio import AsyncIOMotorGridFSBucket
        from app.mongo_driver import get_db
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as c:
            r = await c.get(f"https://{d}/")
            m = (_re.search(r'<img[^>]+src="([^"]+)"[^>]*alt="([^"]+)"', r.text)
                 or _re.search(r'<img[^>]+alt="(?P<a>[^"]+)"[^>]*src="(?P<s>[^"]+)"', r.text))
            if not m:
                return False
            src, name = (m.group(1), m.group(2)) if m.lastindex == 2 else (m.group("s"), m.group("a"))
            if src.startswith("/"):
                src = f"https://{d}{src}"
            img = await c.get(src)
            if img.status_code != 200 or not img.content:
                return False
            ctype = (img.headers.get("content-type") or "image/jpeg").split(";")[0]
        db = get_db()
        bucket = AsyncIOMotorGridFSBucket(db, bucket_name="institution_branding")
        gid = await bucket.upload_from_stream(
            d, img.content, metadata={"content_type": ctype, "source_url": src})
        logo_url = f"/api/branding/logo/{d}"
        from datetime import datetime, timezone
        await db.institution_branding.update_one(
            {"domain": d},
            {"$set": {"name": name.strip(), "logo_url": logo_url,
                      "grid_id": str(gid), "content_type": ctype,
                      "harvested_at": datetime.now(timezone.utc)}},
            upsert=True)
        register_branding(d, name.strip(), logo_url)
        log.info("[branding] harvested %s → %s (%s)", d, name.strip(), ctype)
        return True
    except Exception as e:
        log.warning("[branding] harvest failed for %s: %s", d, e)
        return False


def branding_for_institution(domain: Optional[str]) -> Branding:
    """Return the institution's branding — static table first, then the
    dynamically harvested layer — or the neutral default (Accelerator mark)."""
    if not domain:
        return DEFAULT_BRANDING
    d = domain.lower().strip()
    return BRANDING_BY_INSTITUTION.get(d) or _DYNAMIC.get(d) or DEFAULT_BRANDING
