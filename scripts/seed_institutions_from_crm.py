"""Seed dio.institutions from the researched CRM (apostles_crm.prospects).

Each Populi institution becomes a tenant doc keyed by how its students actually log
in — the Populi portal host ``<subdomain>.populiweb.com`` (matches the resolver's
email-domain path) plus, when distinct, the college's own domain. The CRM already
carries a *researched* confession at ``academic.tradition``; we normalise that free
text to a confession id. Confessions WITHOUT a corpus yet (baptist, evangelical, …)
resolve to coursework-only via the fail-closed gate until their corpus is built;
secular / non-Christian / unknown get no confession (also coursework-only).

Idempotent: re-run safe (upserts). Records the raw label + confidence + source so the
mapping is auditable. Run: python -m scripts.seed_institutions_from_crm  (or exec it
inside apostles-web-1).
"""
from __future__ import annotations

import asyncio

# CRM researched free-text tradition  ->  canonical confession id.
# ids for eastern_orthodox / roman_catholic MATCH existing corpora (patristic_data,
# western_data) and light up immediately; the rest are stored for when their corpus
# is added. None = no Christian confession -> fail-closed (coursework only).
TRAD_MAP: dict[str, str | None] = {
    "Orthodox": "eastern_orthodox",
    "Catholic": "roman_catholic",
    "Reformed/Presbyterian": "reformed",
    "Reformed Baptist": "reformed",
    "Lutheran": "lutheran",
    "Baptist": "baptist",
    "Free Will Baptist": "baptist",
    "Pentecostal/Charismatic": "pentecostal",
    "Assemblies of God": "pentecostal",
    "Oneness Pentecostal (UPCI)": "oneness_pentecostal",   # non-trinitarian — kept distinct
    "Methodist/Wesleyan": "methodist_wesleyan",
    "Anglican/Episcopal": "anglican",
    "Anabaptist/Mennonite": "anabaptist",
    "Restoration/Churches of Christ": "restoration",
    "Restoration Movement (Churches of Christ)": "restoration",
    "Adventist": "adventist",
    "Non-denominational Evangelical": "evangelical",
    "Ecumenical/Interdenominational": "ecumenical",
    "Messianic Jewish": "messianic_jewish",
    "Quaker/Friends": "quaker",
    "Church of God (Sabbatarian)": "sabbatarian",
    "Sabbatarian/Armstrongist": "sabbatarian",
    # non-Christian / secular / unknown -> no Christian confession (fail-closed):
    "Secular/None": None, "Secular/Health": None, "Secular/Career": None, "Secular/Law": None,
    "Jewish": None, "Islamic": None, "Buddhist": None, "Hindu/Vedic": None, "Taoist": None,
    "Pagan/Nature spirituality": None, "Jewish/Islamic/Buddhist/Hindu": None,
    "Unitarian Universalist": None, "Unknown": None,
}


def _keys_for(crm_id: str, subdomain: str | None) -> list[str]:
    """Tenant keys a login could resolve through (see resolver's domain path)."""
    keys: list[str] = []
    if subdomain:
        keys.append(f"domain:{subdomain}.populiweb.com")
    if crm_id and "." in crm_id:                 # the college's own domain / portal host
        k = f"domain:{crm_id}"
        if k not in keys:
            keys.append(k)
    return keys


async def main() -> None:
    from app.mongo_driver import get_db
    db = get_db()
    crm = db.client["apostles_crm"]["prospects"]
    inst = db["institutions"]

    seen_trads: set[str] = set()
    n_docs = n_keys = n_with_conf = n_failclosed = 0
    async for p in crm.find({}):
        acad = p.get("academic") or {}
        raw = acad.get("tradition")
        seen_trads.add(str(raw))
        conf = TRAD_MAP.get(raw, None) if raw is not None else None
        confessions = [conf] if conf else []
        sub = ((p.get("populi") or {}).get("subdomain")) or None
        keys = _keys_for(p["_id"], sub)
        if not keys:
            continue
        doc = {
            "confessions": confessions,
            "display_name": p.get("institution_name") or p.get("institution") or p["_id"],
            "populi_subdomain": sub,
            "crm_id": p["_id"],
            "tradition_raw": raw,
            "tradition_confidence": acad.get("tradition_confidence"),
            "tradition_source": acad.get("tradition_source"),
            "seeded_from": "apostles_crm.prospects",
        }
        for k in keys:
            await inst.update_one({"_id": k}, {"$set": doc}, upsert=True)
            n_keys += 1
        n_docs += 1
        n_with_conf += 1 if confessions else 0
        n_failclosed += 0 if confessions else 1

    unmapped = [t for t in seen_trads if t != "None" and t not in TRAD_MAP]
    print(f"institutions seeded: {n_docs} prospects -> {n_keys} tenant keys")
    print(f"  with a confession: {n_with_conf}   fail-closed (secular/none/unmapped): {n_failclosed}")
    if unmapped:
        print(f"  ⚠️ UNMAPPED traditions (add to TRAD_MAP): {sorted(unmapped)}")


if __name__ == "__main__":
    asyncio.run(main())
