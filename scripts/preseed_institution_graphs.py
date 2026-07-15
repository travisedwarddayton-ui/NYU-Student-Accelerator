"""Pre-provision one ISOLATED FalkorDB graph per Populi institution.

The confessional-isolation decision puts each institution's coursework in its own
per-institution graph (``corpus_<sanitised institution_id>`` via get_corpus_graph).
This provisions that tenant graph up front from the portal identity, so the moment an
institution (e.g. CrossTalk Global via crosstalk.populiweb.com) signs up and its
students log in, their tenant already exists and is physically separate from every
other institution's — no cross-institution bleed.

Keyed by the PORTAL: institution_id = ``domain:<subdomain>.populiweb.com`` (matches
how Populi students authenticate + the resolver's domain path). Writes a self-
describing :Institution node (identity + confession) at the root of each graph.

Idempotent (MERGE). Run inside apostles-web-1 with PYTHONPATH=/app.
"""
from __future__ import annotations

import asyncio


async def main() -> None:
    from app.mongo_driver import get_db
    from app.neo4j_driver import get_corpus_graph
    from app.grounding.institution import _confessions_of

    crm = get_db().client["apostles_crm"]["prospects"]
    made = skipped = 0
    async for p in crm.find({}):
        sub = ((p.get("populi") or {}).get("subdomain")) or None
        # tenant key = the Populi portal host when known, else the college's own domain
        # (the CRM _id) — so Populi-confirmed schools whose subdomain wasn't resolved
        # still get an isolated graph (students there log in via their college email).
        if sub:
            iid = f"domain:{sub}.populiweb.com"
        elif p["_id"] and "." in p["_id"]:
            iid = f"domain:{p['_id']}"
        else:
            skipped += 1
            continue
        acad = p.get("academic") or {}
        # confession as stored on the seeded institution doc (via the same normaliser
        # the seed used, re-derived from the raw label through institution config)
        inst_doc = await get_db()["institutions"].find_one({"_id": iid}, {"confessions": 1})
        confessions = (inst_doc or {}).get("confessions") or []
        g = get_corpus_graph(iid)          # corpus_<sanitised iid>; created on first write
        g.query(
            "MERGE (i:Institution {id: $id}) "
            "SET i.name=$name, i.subdomain=$sub, i.portal=$portal, "
            "    i.confessions=$conf, i.tradition_raw=$raw, i.provisioned=true",
            {"id": iid, "name": p.get("institution_name") or p.get("institution") or iid,
             "sub": sub, "portal": f"https://{sub}.populiweb.com/",
             "conf": ",".join(confessions), "raw": acad.get("tradition")},
        )
        made += 1
    print(f"institution graphs provisioned: {made}   skipped (no portal subdomain): {skipped}")


if __name__ == "__main__":
    asyncio.run(main())
