"""Shelf classification — segment the shared corpus into logical sub-clusters.

The shared graphs hold more than Church Fathers: Philo and Josephus (Second
Temple Judaica), Islamic sources, Gnostic texts, classical philosophy — plus
172 authors with no tradition tag and duplicate free-text tags. This module
runs the one-time (hash-cached, idempotent) classification pass that gives
every :Father a ``category`` (which SHELF it sits on) and a normalized
``tradition``. Retrieval then filters by category — a sub-cluster is a WHERE
clause inside an already-entitled graph, never a physical split (ingest is
frozen; 637k chunks untouched).

Two roles, decided by category (data, not branches):
  authority — patristic / liturgical / scripture_adjacent: what a confessional
              lens may cite as its tradition's voice.
  context   — judaica / islamica / gnostica / philosophy_classics /
              modern_scholarship: may inform, never norm. These become the
              "Context shelves" in the Coach panel, default OFF.
"""
from __future__ import annotations

import hashlib
import logging

from app.patristics import schema

logger = logging.getLogger(__name__)

CATEGORIES = ["patristic", "liturgical", "scripture_adjacent", "judaica",
              "islamica", "gnostica", "philosophy_classics", "modern_scholarship"]
AUTHORITY_CATS = ["patristic", "liturgical", "scripture_adjacent"]
CONTEXT_CATS = [c for c in CATEGORIES if c not in AUTHORITY_CATS]

_TRADITIONS = ["eastern_orthodox", "oriental_orthodox", "roman_catholic",
               "reformed", "lutheran", "none"]

# deterministic normalization for the KNOWN messy tags — the model only
# decides what the data can't
_TRAD_NORM = {
    "orthodox (philokalia)": "eastern_orthodox",
    "orthodox": "eastern_orthodox",
    "eastern_orthodox": "eastern_orthodox",
    "syriac": "oriental_orthodox",
    "roman_catholic": "roman_catholic",
    "catholic": "roman_catholic",
}


async def classify_fathers(graph_name: str, limit: int = 0) -> dict:
    """Classify every :Father in one corpus graph into (category, tradition).
    Cached by a hash of name+tradition+work titles — reruns are no-ops until
    the author's works change. Fail-closed: model unsure → category stays
    unset and the author keeps riding the authority default (visible in the
    counts, not silently dropped)."""
    from app.qwen import QwenError, chat_json
    g = schema.graph(graph_name)
    rows = g.query(
        "MATCH (f:Father) OPTIONAL MATCH (f)-[:WROTE]->(w:Work) "
        "WITH f, collect(w.title)[0..8] AS titles "
        "RETURN f.slug, coalesce(f.name, f.slug), coalesce(f.tradition,''), "
        "       coalesce(f.era,''), titles, f.category, f.category_hash").result_set
    done = skipped = failed = 0
    counts: dict[str, int] = {}
    for slug, name, trad, era, titles, cat, chash in rows:
        titles = [t for t in (titles or []) if t]
        digest = hashlib.sha256(f"{name}|{trad}|{'|'.join(sorted(titles))}".encode()).hexdigest()[:16]
        if cat and chash == digest:
            skipped += 1
            counts[cat] = counts.get(cat, 0) + 1
            continue
        decided_cat, decided_trad = "", _TRAD_NORM.get((trad or "").strip().lower(), "")
        try:
            out = await chat_json(
                [{"role": "system", "content":
                    '/no_think Output ONLY {"category":"' + "|".join(CATEGORIES) + '",'
                    '"tradition":"' + "|".join(_TRADITIONS) + '"}. Classify an AUTHOR '
                    "from a theological library. category: patristic = Church Fathers "
                    "and later Orthodox/Catholic spiritual writers in their line; "
                    "liturgical = service books/hymnography; scripture_adjacent = "
                    "biblical/deuterocanonical/apocryphal texts themselves; judaica = "
                    "Second Temple & Jewish authors (Philo, Josephus, rabbinica); "
                    "islamica = Islamic authors incl. Sufi; gnostica = Gnostic texts; "
                    "philosophy_classics = pagan classical philosophy; "
                    "modern_scholarship = modern academic studies ABOUT the sources. "
                    "tradition: the CHRISTIAN tradition the author belongs to, or "
                    "none for non-Christian authors."},
                 {"role": "user", "content":
                    f"Author: {name}\nCurrent tag: {trad or '(none)'}\nEra: {era or '?'}\n"
                    "Works:\n" + "\n".join(f"- {t}" for t in titles[:8])}],
                max_tokens=40, temperature=0.0)
            v = str((out or {}).get("category") or "").strip().lower()
            if v in CATEGORIES:
                decided_cat = v
            t2 = str((out or {}).get("tradition") or "").strip().lower()
            if t2 in _TRADITIONS and not decided_trad:
                decided_trad = "" if t2 == "none" else t2
        except QwenError as e:
            logger.warning("[shelves] classify failed for %s: %s", name, e)
            failed += 1
            continue
        if not decided_cat:
            failed += 1
            continue
        sets = "f.category=$cat, f.category_hash=$h"
        params = {"slug": slug, "cat": decided_cat, "h": digest}
        if decided_trad:
            sets += ", f.tradition=$trad"
            params["trad"] = decided_trad
        g.query(f"MATCH (f:Father {{slug:$slug}}) SET {sets}", params)
        done += 1
        counts[decided_cat] = counts.get(decided_cat, 0) + 1
        if limit and done >= limit:
            break
    return {"graph": graph_name, "classified": done, "cached": skipped,
            "failed": failed, "counts": dict(sorted(counts.items(), key=lambda x: -x[1]))}
