"""Source registry — the data-driven catalog of grounding pools.

A **Source** is a pool the Coach can ground an answer in. It is *data*, not
control flow: adding a reference corpus is a new registry row, never an
``if institution == ...`` branch (NO OVERFITTING). Two kinds:

  * ``coursework`` — the student's OWN entitled reading material (their per-student
    graph today; the institution shared corpus after the dedup migration). Always
    private to the student. This is the ONLY live source in the NYU deployment.
  * ``corpus`` — a shared, same-shape reference corpus in its own FalkorDB graph,
    searched via app.patristics.schema.semantic_search(graph_name=...). None are
    registered here yet; see the note on _REGISTRY for how to add one.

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
#
# NYU CATALOG (2026-08-10). This fork inherited the Apostles theology catalog —
# three confessional lenses (Orthodox / Catholic / Protestant) and five context
# shelves (Second Temple & Jewish records, Classical philosophy, Islamic sources,
# Modern scholarship, Gnostic texts) whose copy spoke of "the Fathers". All eight
# were wrong here on two counts:
#   * BRANDING — a secular university coach must not offer confessional lenses.
#   * TRUTH — every one of them was backed by `patristic_data` / `western_data` /
#     `reformed_data`, none of which exist in this deployment (patristic_data
#     probes 0 nodes), so `source_is_ready()` returned False for all of them and
#     they rendered as permanently unselectable checkboxes. They could never have
#     grounded an answer; they only advertised sources the product does not have.
# They are removed rather than relabelled: a relabelled dead shelf is still a dead
# shelf. The student's own entitled coursework is the one live grounding pool, and
# the panel now says exactly that.
#
# TO ADD AN NYU REFERENCE SHELF: ingest the corpus into its own FalkorDB graph
# (same shape as the coursework corpus), then add ONE row below with
# graph_name=<that graph>, role="context", default_on=False. `source_is_ready()`
# content-probes the graph on every request (60s TTL), so the shelf appears the
# moment the corpus lands and disappears if it is ever offloaded — no restart, no
# code change, and never a checkbox for a corpus that isn't there.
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
    ]
}


# Tradition display metadata — drives the per-tradition answer panels and the
# section order when two or more *authority* corpora are selected at once.
# Data, not branches: a new corpus tradition is a row here, never an `if`.
#
# EMPTY IN THE NYU FORK: no corpus row declares a `tradition`, so the comparison
# path is inert (one plain answer, grouped under "Your course materials" via
# tradition_label(None)). The machinery is kept, not deleted — a future NYU corpus
# that genuinely has competing schools of thought becomes a row here plus a
# registry row above, with no change to coach_graph.
TRADITION_ORDER: list[str] = []
TRADITION_LABELS: dict[str, str] = {}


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
