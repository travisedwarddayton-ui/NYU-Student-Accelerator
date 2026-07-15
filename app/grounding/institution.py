"""Institution resolution + config, and the per-student source selection.

`institution_id` is the tenant key that scopes the shared reading-material corpus
AND carries the theological-lens config (which sources are available/default-on).

Resolver (fail-closed — dedup only engages when the tenant is CERTAIN):
  1. explicit ``institution_id`` on the student doc            → use it
  2. TODO(P1): Populi tenant of the student's portal login     → ``populi:<tenant>``
  3. the student's email domain IF that domain is a registered
     institution (a doc in the `institutions` collection)      → ``domain:<domain>``
  4. otherwise                                                 → the email itself
     (D2C / individual: each consumer is their own single-tenant, no sharing)

Step 4 is the D2C product mode AND the safe default: we never merge students into
a shared corpus on a guess (personal @gmail.com users stay fully private).
See docs/engineering/institution_level_data_model.md.
"""
from __future__ import annotations

import logging

from app.config import settings
from app.grounding import sources as _sources

logger = logging.getLogger(__name__)


def _institutions_coll():
    from app.mongo_driver import get_db
    return get_db()[settings.mongo_institutions_collection]


def _students_coll():
    from app.mongo_driver import get_students_collection
    return get_students_collection()


def _domain_of(email: str) -> str:
    return (email or "").rsplit("@", 1)[-1].lower().strip()


async def canonicalize_institution_id(institution_id: str) -> str:
    """Follow ``canonical_id`` alias pointers to the canonical tenant.

    Schools often have BOTH a portal host (``x.populiweb.com``) and a college
    domain (``x.edu``) institution doc; the alias doc points at the canonical
    (portal-host) tenant so both resolve to ONE corpus graph and one
    entitlement space. Fail-closed: bounded hops, cycle guard, and a
    dangling pointer keeps the id we already validated."""
    cur = institution_id
    seen = {cur}
    for _ in range(3):
        try:
            doc = await _institutions_coll().find_one(
                {"_id": cur}, {"canonical_id": 1})
        except Exception as e:
            logger.warning("[institution] canonicalize lookup failed (%s): %s",
                           cur, e)
            return cur
        nxt = (doc or {}).get("canonical_id")
        if not nxt or nxt == cur:
            return cur
        target = await _institutions_coll().find_one({"_id": nxt}, {"_id": 1})
        if not target:                       # dangling pointer — fail-closed
            logger.warning("[institution] canonical_id %s → %s dangles; keeping %s",
                           cur, nxt, cur)
            return cur
        if nxt in seen:                      # cycle — fail-closed
            logger.warning("[institution] canonical_id cycle at %s; keeping %s",
                           nxt, institution_id)
            return institution_id
        seen.add(nxt)
        cur = nxt
    return cur


async def resolve_institution_id(email: str) -> str:
    """Return the tenant key for a student. Fail-closed to the email (private)."""
    if not email:
        return ""
    try:
        doc = await _students_coll().find_one(
            {"email": email},
            {"institution_id": 1, "domain": 1},
        )
    except Exception as e:  # registry unavailable → safest is private
        logger.warning("[institution] student lookup failed for %s: %s", email, e)
        return email

    if doc and doc.get("institution_id"):
        return await canonicalize_institution_id(str(doc["institution_id"]))

    # (2) Populi tenant — wired in P1 once the authoritative field is confirmed.

    domain = (doc or {}).get("domain") or _domain_of(email)
    if domain:
        try:
            inst = await _institutions_coll().find_one(
                {"_id": f"domain:{domain}"}, {"_id": 1})
            if inst:
                return await canonicalize_institution_id(f"domain:{domain}")
        except Exception as e:
            logger.warning("[institution] institutions lookup failed (%s): %s", domain, e)

    return email  # D2C / unknown → private single-tenant


async def institution_config(institution_id: str) -> dict:
    """The institution's config doc, or an empty dict (→ every registered source
    available + defaults). Shape (all optional):
        { "_id", "display_name", "mode",
          "available_sources": [source_key, ...],   # None/absent → all
          "default_sources":   [source_key, ...],   # informational
          "traditions": [...], "councils": [...] }
    """
    if not institution_id:
        return {}
    try:
        return await _institutions_coll().find_one({"_id": institution_id}) or {}
    except Exception as e:
        logger.warning("[institution] config lookup failed for %s: %s", institution_id, e)
        return {}


def _confessions_of(cfg: dict) -> list[str] | None:
    """The confession(s) an institution holds. Accepts a ``confessions`` list or a
    single ``confession``; None if unset."""
    c = cfg.get("confessions")
    if isinstance(c, list) and c:
        return [str(x) for x in c if x]
    one = cfg.get("confession")
    return [str(one)] if one else None


def _available_for(cfg: dict) -> list[str] | None:
    """The institution's available-source CEILING (the confessional boundary).
    Priority: explicit ``available_sources`` → derive from the institution's
    confession(s) → (gate ON) fail CLOSED to the non-confessional baseline (coursework
    only, NO canon) → (gate OFF) None = legacy fail-open. This is the single choke-point
    that enforces 'a student only sees material matching their university's confession'."""
    av = cfg.get("available_sources")
    if isinstance(av, list):
        return av
    # DECISION 2026-07-11 (Travis, supersedes the hard availability ceiling):
    # an institution's confession sets the student's DEFAULT lens, not what
    # they may deliberately compare against. All READY lenses stay available
    # so 2+ selections produce the per-tradition comparison; blending is
    # prevented by the answer FORMAT (separate per-tradition sections),
    # not by hiding the other shelves.
    confs = _confessions_of(cfg)
    if confs is not None or not settings.confession_gate_enabled:
        # not-ready lenses stay VISIBLE (greyed "in preparation" in the UI);
        # resolve_active() is what keeps them from ever grounding an answer
        return [s.key for s in _sources.all_sources()]
    return _sources.keys_for_confessions(None, fail_closed=True)   # unknown + gate on → coursework only


async def set_institution_confession(institution_id: str, confessions: list[str],
                                     display_name: str | None = None) -> dict:
    """Admin: set the confession(s) an institution holds — its confessional ceiling.
    Upserts the institutions doc. ``institution_id`` is the tenant key (e.g.
    ``domain:sfbc.edu``, a Populi tenant, or an explicit id)."""
    doc: dict = {"confessions": [str(c) for c in confessions if c]}
    if display_name:
        doc["display_name"] = display_name
    await _institutions_coll().update_one(
        {"_id": institution_id}, {"$set": doc}, upsert=True)
    return {"institution_id": institution_id, **doc}


async def student_enabled_sources(email: str) -> list[str] | None:
    """The student's saved checkbox selection (list of source keys), or None if
    they have not configured it yet (→ institution/registry defaults apply)."""
    try:
        doc = await _students_coll().find_one({"email": email}, {"coach_sources": 1})
    except Exception as e:
        logger.warning("[institution] enabled-sources lookup failed for %s: %s", email, e)
        return None
    val = (doc or {}).get("coach_sources")
    return list(val) if isinstance(val, list) else None


async def set_student_enabled_sources(email: str, enabled: list[str]) -> list[str]:
    """Persist the student's selection. Only keys the institution makes AVAILABLE
    are stored (a student cannot enable a source their institution excludes);
    locked sources are always forced on. Returns the stored list."""
    inst_id = await resolve_institution_id(email)
    cfg = await institution_config(inst_id)
    available = _sources.available_keys(_available_for(cfg))
    avail_set = set(available)

    stored = [k for k in enabled if k in avail_set]
    for k in available:
        s = _sources.get_source(k)
        if s and s.locked and k not in stored:
            stored.append(k)

    await _students_coll().update_one(
        {"email": email}, {"$set": {"coach_sources": stored}}, upsert=True)
    return stored


_TRADITION_KEYS = {"eastern_orthodox", "roman_catholic", "reformed",
                   "lutheran", "oriental_orthodox"}

# Confession labels (CRM-researched, admin-set, or inferred) → the corpus
# tradition that serves as that school's lens. Data, never branches.
_CONFESSION_TO_TRADITION = {
    "eastern_orthodox": "eastern_orthodox",
    "oriental_orthodox": "oriental_orthodox",
    "orthodox": "eastern_orthodox",
    "roman_catholic": "roman_catholic",
    "catholic": "roman_catholic",
    "reformed": "reformed",
    "protestant": "reformed",
    "evangelical": "reformed",
    "baptist": "reformed",
    "lutheran": "lutheran",
    "non-denominational": "reformed",
    "nondenominational": "reformed",
}


async def infer_institution_tradition(email: str) -> str | None:
    """The school's tradition, inferred from the classes it actually teaches
    (Travis: 'this is known by the classes defined in the database for each
    school'). Qwen reads the course titles; the verdict is cached on the
    institution doc keyed by a hash of the title list, so it re-derives only
    when the catalog changes. Fail-closed: unknown → None (no lens default)."""
    import hashlib
    import json as _json
    from app.neo4j_driver import get_student_graph
    try:
        titles = sorted({(r[0] or "").strip() for r in get_student_graph(email).query(
            "MATCH (s:Student {email:$e})-[:ENROLLED_IN]->(c:LMSCourse) "
            "RETURN coalesce(c.title, c.code)", {"e": email}).result_set if r[0]})
    except Exception:
        titles = []
    if not titles:
        return None
    domain = _domain_of(email)
    inst_id = f"domain:{domain}"
    digest = hashlib.sha256(("|".join(titles)).encode()).hexdigest()[:16]
    coll = _institutions_coll()
    doc = await coll.find_one({"_id": inst_id},
                              {"inferred_tradition": 1, "inferred_tradition_hash": 1}) or {}
    if doc.get("inferred_tradition_hash") == digest:
        t = doc.get("inferred_tradition")
        return t if t in _TRADITION_KEYS else None
    verdict = None
    try:
        from app.qwen import QwenError, chat_json
        out = await chat_json(
            [{"role": "system", "content":
                '/no_think Output ONLY {"tradition":"eastern_orthodox|roman_catholic|'
                'reformed|unknown"}. Given a school\'s course catalog, name the '
                "Christian tradition the school teaches FROM (its own confessional "
                "standpoint — not traditions it merely studies). Answer unknown "
                "unless the catalog clearly signals one."},
             {"role": "user", "content": "Courses:\n" + "\n".join(f"- {t}" for t in titles[:40])}],
            max_tokens=24, temperature=0.0)
        v = str((out or {}).get("tradition") or "").strip().lower()
        if v in _TRADITION_KEYS:
            verdict = v
    except Exception as e:
        logger.warning("[institution] tradition inference failed for %s: %s", inst_id, e)
        return None                       # transient failure — don't cache
    await coll.update_one(
        {"_id": inst_id},
        {"$set": {"inferred_tradition": verdict, "inferred_tradition_hash": digest}},
        upsert=True)
    return verdict


async def _default_extra_for(email: str) -> list[str]:
    """When the student has never configured sources, their school's inferred
    tradition switches that lens on by default (Travis: 'if the school is
    Protestant, then it defaults' to the Protestant lens). Unknown → nothing:
    coursework only."""
    inst_id = await resolve_institution_id(email)
    cfg = await institution_config(inst_id)
    confs = {_CONFESSION_TO_TRADITION.get(str(c).lower().strip())
             for c in (_confessions_of(cfg) or [])}
    confs.discard(None)
    if not confs:
        trad = await infer_institution_tradition(email)
        confs = {trad} if trad else set()
    if not confs:
        return []
    return [s.key for s in _sources.all_sources()
            if s.tradition in confs and s.ready]


async def available_sources_for(email: str):
    """Every READY source the institution makes AVAILABLE — the entitlement
    CEILING, independent of the student's Coach checkboxes. This is what
    READ surfaces (the library) key on: unticking a lens steers the Coach's
    grounding, it must never vanish the student's reading room."""
    inst_id = await resolve_institution_id(email)
    cfg = await institution_config(inst_id)
    out = []
    for k in _sources.available_keys(_available_for(cfg)):
        src = _sources.get_source(k)
        if src and src.ready:
            out.append(src)
    return out


async def active_sources_for(email: str):
    """Resolve the student's ACTIVE grounding sources: institution-available ∩
    student-enabled (+ locked). Default when unconfigured = the student's own
    coursework plus their school's inferred-tradition lens."""
    inst_id = await resolve_institution_id(email)
    cfg = await institution_config(inst_id)
    enabled = await student_enabled_sources(email)
    extra = await _default_extra_for(email) if enabled is None else None
    return _sources.resolve_active(_available_for(cfg), enabled, extra)


async def coach_config_view(email: str) -> dict:
    """Everything the checkbox UI needs: the available sources with their current
    checked/locked state, plus the resolved institution id."""
    inst_id = await resolve_institution_id(email)
    cfg = await institution_config(inst_id)
    enabled = await student_enabled_sources(email)
    extra = await _default_extra_for(email) if enabled is None else None
    active = _sources.config_view(_available_for(cfg), enabled, extra)
    n_lenses = sum(1 for s in active
                   if s["kind"] == "corpus" and s["checked"]
                   and s.get("role") == "authority")
    return {
        "institution_id": inst_id,
        "display_name": cfg.get("display_name"),
        "sources": active,
        "comparison_mode": n_lenses >= 2,
    }
