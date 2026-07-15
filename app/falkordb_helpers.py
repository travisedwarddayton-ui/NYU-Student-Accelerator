"""FalkorDB result helpers — bridge over the Neo4j → FalkorDB migration.

Neo4j Records support `dict(r)` and `r["key"]`. FalkorDB result_set rows are
positional lists keyed against `result.header` (a list of `[type, name]` pairs).
Node objects are NOT iterable — properties live on `.properties`. These helpers
paper over the shape mismatch so calling code can keep its dict semantics.
"""

from typing import Any


def header_names(result) -> list[str]:
    """Extract column names from a FalkorDB QueryResult header."""
    return [h[1] for h in (getattr(result, "header", None) or [])]


def rows_to_dicts(result) -> list[dict]:
    """Convert a FalkorDB QueryResult to a list of {column_name: value} dicts."""
    cols = header_names(result)
    return [dict(zip(cols, row)) for row in (result.result_set or [])]


def first_dict(result) -> dict | None:
    """First row of result as a dict, or None if empty."""
    rows = result.result_set or []
    if not rows:
        return None
    return dict(zip(header_names(result), rows[0]))


def node_props(value: Any) -> dict:
    """Return properties from a FalkorDB Node (or pass through a dict)."""
    props = getattr(value, "properties", None)
    if isinstance(props, dict):
        return dict(props)
    if isinstance(value, dict):
        return dict(value)
    return {}
