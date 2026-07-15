"""Source registry — the data-driven catalog of grounding pools.

A **Source** is a pool the Coach can ground an answer in. It is *data*, not
control flow: adding a Reformed or Lutheran corpus is a new registry row, never an
``if denomination == ...`` branch (NO OVERFITTING). Two kinds:

  * ``coursework`` — the student's OWN entitled reading material (their per-student
    graph today; the institution shared corpus after the dedup migration). Always
    private to the student.
  * ``corpus`` — a shared, same-shape reference corpus in its own FalkorDB graph
    (``patristic_data``, ``western_data``, future ``reformed_data`` …), searched
    via app.patristics.schema.semantic_search(graph_name=...).

The institution config decides which sources are *available* + default-on (the
ceiling); the student's saved selection decides which are *enabled*. Active =
available ∩ enabled. This module owns the catalog + the resolver that intersects
the two dials; it does no retrieval itself (the Coach graph does).
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Source:
    key: str                 # stable id persisted in student config — never rename
    label: str               # UI checkbox label
    kind: str                # "coursework" | "corpus"
    description: str = ""     # one line under the checkbox
    graph_name: str | None = None   # corpus graph; None for coursework
    tradition: str | None = None     # eastern_orthodox | roman_catholic | reformed | ...
    default_on: bool = True   # checked by default (institution can override)
    locked: bool = False      # student cannot untick (e.g. their own coursework)
    ready: bool = True        # corpus ingested & searchable; False → visible but
                              # unselectable ("in preparation") and NEVER active
    role: str = "authority"   # authority (confessional lens) | context (shelf —
                              # may inform, never norm; excluded from comparison)
    category: str | None = None   # Father.category filter inside graph_name


# The catalog. Order = display order. Keys are a persistence contract.
# Institutions expose a SUBSET of these (or add their own corpus rows via config);
# the individual/D2C default is "everything available, coursework locked on".
_REGISTRY: dict[str, Source] = {
    s.key: s for s in [
        Source(
            key="coursework",
            label="My course materials",
            kind="coursework",
            description="Your own assigned readings, assignments, and notes.",
            default_on=True,
            locked=True,   # a student always grounds in their own materials
        ),
        # Confessional lenses. Travis (2026-07-11): the DEFAULT is the
        # student's own materials only — a lens is a deliberate choice (or
        # the school's inferred tradition). Two or more lenses → the Coach
        # produces a per-tradition comparison (coach_graph does this).
        Source(
            key="patristic_eastern",
            label="Orthodox",
            kind="corpus",
            description="Eastern Church Fathers — Philokalia, St John Chrysostom, the Greek Fathers.",
            graph_name="patristic_data",
            tradition="eastern_orthodox",
            default_on=False,
        ),
        Source(
            key="western_scholastic",
            label="Catholic",
            kind="corpus",
            description="Western Scholastics — Thomas Aquinas, Summa Theologica.",
            graph_name="western_data",
            tradition="roman_catholic",
            default_on=False,
        ),
        Source(
            key="protestant_reformed",
            label="Protestant",
            kind="corpus",
            description="Reformers & Evangelical divines — corpus in preparation.",
            graph_name="reformed_data",
            tradition="reformed",
            default_on=False,
            ready=False,
        ),
        # ── Context shelves — logical sub-clusters of the shared graph
        # (Father.category filter). They may INFORM an answer as clearly
        # labeled background; they never carry authority and never count
        # toward tradition comparison. Default OFF, always.
        Source(
            key="shelf_judaica",
            label="Second Temple & Jewish records",
            kind="corpus",
            description="Philo, Josephus, and Jewish sources — historical context, never authority.",
            graph_name="patristic_data",
            category="judaica",
            role="context",
            default_on=False,
        ),
        Source(
            key="shelf_philosophy",
            label="Classical philosophy",
            kind="corpus",
            description="Plato, Aristotle, the Stoics — the world the Fathers answered.",
            graph_name="patristic_data",
            category="philosophy_classics",
            role="context",
            default_on=False,
        ),
        Source(
            key="shelf_islamica",
            label="Islamic sources",
            kind="corpus",
            description="Islamic texts the polemical Fathers engaged — context for comparative study.",
            graph_name="patristic_data",
            category="islamica",
            role="context",
            default_on=False,
        ),
        Source(
            key="shelf_scholarship",
            label="Modern scholarship",
            kind="corpus",
            description="Academic studies about the sources — commentary, never the voice of a tradition.",
            graph_name="patristic_data",
            category="modern_scholarship",
            role="context",
            default_on=False,
        ),
        Source(
            key="shelf_gnostica",
            label="Gnostic texts",
            kind="corpus",
            description="The texts the Fathers refuted — read them as the Fathers' opponents.",
            graph_name="patristic_data",
            category="gnostica",
            role="context",
            default_on=False,
        ),
    ]
}


# Tradition display metadata (drives the East/West visual split + section order).
# Data, not branches: a new corpus tradition is a row here, never an `if`.
# Order follows the Orthodox-first taxonomy ([[project-apostles-patristic-taxonomy]]).
TRADITION_ORDER = [
    "eastern_orthodox", "oriental_orthodox", "roman_catholic", "reformed", "lutheran",
]
TRADITION_LABELS = {
    "eastern_orthodox": "Eastern · Orthodox",
    "oriental_orthodox": "Oriental Orthodox",
    "roman_catholic": "Western · Scholastic",
    "reformed": "Reformed",
    "lutheran": "Lutheran",
}


def tradition_label(t: str | None) -> str:
    if not t:
        return "Your course materials"
    return TRADITION_LABELS.get(t, t.replace("_", " ").title())


def order_traditions(traditions: list[str]) -> list[str]:
    return sorted(
        traditions,
        key=lambda t: TRADITION_ORDER.index(t) if t in TRADITION_ORDER else 99,
    )


def all_sources() -> list[Source]:
    return list(_REGISTRY.values())


def get_source(key: str) -> Source | None:
    return _REGISTRY.get(key)


def available_keys(available: list[str] | None) -> list[str]:
    """The institution's available-source keys, filtered to ones we actually know
    about. ``None`` → every registered source (legacy fail-open; only reached when the
    confessional gate is OFF — callers pass an explicit list otherwise)."""
    if available is None:
        return [s.key for s in all_sources()]
    known = set(_REGISTRY)
    return [k for k in available if k in known]


def nonconfessional_keys() -> list[str]:
    """Sources not tied to any confession (coursework / neutral) — always available,
    even fail-closed. A source is *confessional* iff it declares a ``tradition``."""
    return [s.key for s in all_sources() if s.tradition is None]


def keys_for_confessions(confessions: list[str] | None,
                         fail_closed: bool = True) -> list[str]:
    """Source keys a confession set entitles: the non-confessional baseline PLUS every
    corpus whose ``tradition`` is in ``confessions``. Empty/None confessions → the
    baseline only when ``fail_closed`` (the confessional-safety default); otherwise all
    registered sources (legacy fail-open). Result is in registry (display) order."""
    confs = {c for c in (confessions or []) if c}
    if not confs:
        return nonconfessional_keys() if fail_closed else [s.key for s in all_sources()]
    entitled = set(nonconfessional_keys()) | {
        s.key for s in all_sources() if s.tradition in confs}
    return [s.key for s in all_sources() if s.key in entitled]


_GRAPH_PROBE_TTL = 60.0
_graph_probe_cache: dict[str, tuple[float, bool]] = {}


def source_is_ready(s: Source) -> bool:
    """A corpus source is ready only if its backing graph actually exists in
    FalkorDB right now — the registry flag alone went stale the moment
    patristic_data was offloaded from RAM (2026-07-13). Fail-closed: probe
    errors count as absent, so a source can never ground an answer against a
    graph that isn't there. Probes are TTL-cached; restoring a corpus shows up
    within a minute with no restart."""
    if not s.ready:
        return False
    if s.graph_name is None:
        return True
    import time
    hit = _graph_probe_cache.get(s.graph_name)
    if hit and time.monotonic() - hit[0] < _GRAPH_PROBE_TTL:
        return hit[1]
    try:
        from app.neo4j_driver import falkor_client
        # Content probe, not key EXISTS: the boot-time index ensure recreates
        # an offloaded corpus as an empty shell, which must still read as
        # not-ready. count(n) is matrix-derived (sub-ms at any graph size).
        res = falkor_client.select_graph(s.graph_name).query(
            "MATCH (n) RETURN count(n)")
        exists = bool(res.result_set and res.result_set[0][0])
    except Exception:
        exists = False
    _graph_probe_cache[s.graph_name] = (time.monotonic(), exists)
    return exists


def resolve_active(
    available: list[str] | None,
    enabled: list[str] | None,
    default_extra: list[str] | None = None,
) -> list[Source]:
    """Active grounding sources = available ∩ enabled, plus every locked source
    (a student can never turn their own coursework off).

    - ``available``: institution ceiling (None → all registered sources).
    - ``enabled``: the student's checked boxes (None → the institution/registry
      defaults, i.e. every available source whose ``default_on`` is True, plus
      ``default_extra`` — the school's inferred-tradition lens).
    - not-``ready`` sources are NEVER active (visible in the UI as
      "in preparation", but they cannot ground an answer).
    """
    avail = available_keys(available)
    avail_set = set(avail)

    if enabled is None:
        chosen = {k for k in avail if _REGISTRY[k].default_on}
        chosen |= {k for k in (default_extra or []) if k in avail_set}
    else:
        chosen = {k for k in enabled if k in avail_set}

    # locked sources are forced on whenever the institution makes them available
    for k in avail:
        if _REGISTRY[k].locked:
            chosen.add(k)

    return [_REGISTRY[k] for k in avail
            if k in chosen and source_is_ready(_REGISTRY[k])]


def config_view(
    available: list[str] | None,
    enabled: list[str] | None,
    default_extra: list[str] | None = None,
) -> list[dict]:
    """Shape for the UI: every available source with its current checked state and
    whether it is locked. Drives the checkbox panel."""
    avail = available_keys(available)
    active = {s.key for s in resolve_active(available, enabled, default_extra)}
    out: list[dict] = []
    for k in avail:
        s = _REGISTRY[k]
        out.append({
            "key": s.key,
            "label": s.label,
            "description": s.description,
            "kind": s.kind,
            "tradition": s.tradition,
            "checked": k in active,
            "locked": s.locked,
            "ready": source_is_ready(s),
            "role": s.role,
            "category": s.category,
        })
    return out
