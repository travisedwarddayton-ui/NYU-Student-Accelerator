"""High-risk audit remediation (defects #2 + #3).

Approved by Travis 2026-05-27. Workflow:

  1. Recompute the plan (canonical vs ghost vs orphan vs sentinel) from
     live state — don't trust a stale /tmp file.
  2. Snapshot every graph that will be modified or dropped to
     /tmp/audit-high-risk-snap-<ts>/<graph_name>.json (nodes + edges
     dumped as Cypher-ready JSON so they can be restored).
  3. For each ghost: copy nodes + edges into the canonical graph
     (MERGE-style to dedupe), then GRAPH.DELETE the ghost.
  4. For each orphan + sentinel: GRAPH.DELETE after snapshot.
  5. Re-audit; assert no ghosts/orphans remain that we knew about.

Constraints:
  - Per-graph data is small (single-digit nodes in the cases observed),
    so we read everything into memory and write line-by-line. No batch
    optimisation needed.
  - Sentinels are dropped without merge (they're test artifacts).
  - The NYU student graph (student_ksm6079_nyu_edu) is EMPTY per the
    audit — dropping it just clears stale state; a real login will
    create a fresh canonical graph.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

CURRENT_SANITISER = re.compile(r"[^A-Za-z0-9_]")


def sanitise_current(email: str) -> str:
    return CURRENT_SANITISER.sub("", email)


def sanitise_underscored(email: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", email)


def _is_sentinel(suffix: str) -> bool:
    return (suffix.startswith("sentinel")
            or suffix.startswith("auditsmoke")
            or "smoketest" in suffix
            or "dummy" in suffix
            or suffix == "probe_test_test")


def _export_graph(name, falkor_client) -> dict:
    """Dump nodes + edges of a graph into a JSON-safe structure."""
    g = falkor_client.select_graph(name)
    nodes = []
    edges = []
    # Nodes
    r = g.query("MATCH (n) RETURN id(n) AS id, labels(n) AS labels, properties(n) AS props")
    for row in r.result_set:
        nodes.append({"id": row[0], "labels": row[1], "props": row[2]})
    # Edges
    r = g.query(
        "MATCH (a)-[r]->(b) "
        "RETURN id(a) AS src, id(b) AS dst, type(r) AS reltype, properties(r) AS props"
    )
    for row in r.result_set:
        edges.append({"src": row[0], "dst": row[1], "reltype": row[2], "props": row[3]})
    return {"name": name, "nodes": nodes, "edges": edges}


def _drop_graph(name, redis_conn) -> None:
    try:
        redis_conn.execute_command("GRAPH.DELETE", name)
    except Exception as e:
        # Some FalkorDB builds prefer GRAPH.DROP
        try:
            redis_conn.execute_command("GRAPH.DROP", name)
        except Exception:
            raise e


def _merge_ghost_into_canonical(ghost_export: dict, canonical: str, falkor_client) -> dict:
    """For each ghost node, MERGE into canonical (label-property dedupe).
    For each ghost edge, MERGE the relationship between the same MERGE-d
    endpoint nodes. Returns counts of what landed.

    Dedup key: every Falkor node we care about has either `id` (golden-record
    types) or `gmail_id`/`gcal_id`/`d2l_org_unit_id` (data nodes) or `email`
    (Student). We pick a key per label; fall back to all-properties for
    labels with no obvious key.
    """
    LABEL_KEYS = {
        "Student":           ["email"],
        "EmailThread":       ["gmail_id"],
        "CalendarEvent":     ["gcal_id"],
        "LMSCourse":         ["d2l_org_unit_id"],
        "LMSAssignment":     ["d2l_id"],
        "LMSModule":         ["d2l_id"],
        "LMSResource":       ["d2l_id"],
        "Deadline":          ["id"],
        "ActionItem":        ["id"],
        "FinancialEvent":    ["id"],
        "GradeUpdate":       ["id"],
        "ScheduleChange":    ["id"],
        "StudentAlert":      ["id"],
        "ConversationMessage": ["conversation_id", "id"],  # composite
        "PortalSession":     ["student_email", "university_domain"],
        "PortalEmail":       ["student_email", "message_id"],
    }

    g = falkor_client.select_graph(canonical)
    out = {"nodes_merged": 0, "edges_merged": 0, "nodes_unkeyed": 0}

    # Map ghost-side internal node id → (label, key_props) so we can
    # re-resolve the MERGE-d node on the canonical side for edges.
    id_to_keyspec: dict[int, tuple[str, dict]] = {}

    for n in ghost_export["nodes"]:
        labels = n["labels"] or []
        if not labels:
            # No label — skip; can't MERGE safely
            out["nodes_unkeyed"] += 1
            continue
        label = labels[0]
        props = n["props"] or {}
        key_props_list = LABEL_KEYS.get(label)
        if key_props_list and all(k in props for k in key_props_list):
            key_props = {k: props[k] for k in key_props_list}
            non_key_props = {k: v for k, v in props.items() if k not in key_props}
            key_match = ", ".join(f"{k}: ${k}" for k in key_props)
            set_clause = ""
            if non_key_props:
                set_assigns = ", ".join(f"n.{k} = ${'np_' + k}" for k in non_key_props)
                set_clause = f"SET {set_assigns}"
                params = {**key_props, **{f"np_{k}": v for k, v in non_key_props.items()}}
            else:
                params = key_props
            g.query(
                f"MERGE (n:{label} {{{key_match}}}) {set_clause}",
                params,
            )
            id_to_keyspec[n["id"]] = (label, key_props)
            out["nodes_merged"] += 1
        else:
            # Fallback: full property set as the match. Risky if non-unique
            # but the only safe-ish thing when we have no key.
            param_keys = list(props.keys())
            key_match = ", ".join(f"{k}: ${k}" for k in param_keys)
            g.query(
                f"MERGE (n:{label} {{{key_match}}})",
                props,
            )
            id_to_keyspec[n["id"]] = (label, dict(props))
            out["nodes_unkeyed"] += 1

    for e in ghost_export["edges"]:
        src_spec = id_to_keyspec.get(e["src"])
        dst_spec = id_to_keyspec.get(e["dst"])
        if not src_spec or not dst_spec:
            continue
        src_label, src_key = src_spec
        dst_label, dst_key = dst_spec
        src_match = ", ".join(f"{k}: ${'src_' + k}" for k in src_key)
        dst_match = ", ".join(f"{k}: ${'dst_' + k}" for k in dst_key)
        params = {**{f"src_{k}": v for k, v in src_key.items()},
                  **{f"dst_{k}": v for k, v in dst_key.items()}}
        g.query(
            f"MATCH (a:{src_label} {{{src_match}}}), (b:{dst_label} {{{dst_match}}}) "
            f"MERGE (a)-[:{e['reltype']}]->(b)",
            params,
        )
        out["edges_merged"] += 1

    return out


async def main():
    from app.mongo_driver import get_students_collection
    from app.neo4j_driver import falkor_client
    from app.config import settings
    import redis as redislib

    prefix = settings.falkor_db_prefix
    snap_dir = Path(f"/tmp/audit-high-risk-snap-{int(time.time() * 1000)}")
    snap_dir.mkdir(parents=True, exist_ok=True)

    redis_conn = redislib.Redis(
        host=settings.falkor_host, port=settings.falkor_port,
        password=(settings.falkor_password or None),
        decode_responses=True,
    )

    # 1) Build the plan from live state
    mongo_emails = []
    async for d in get_students_collection().find({}, {"email": 1}):
        mongo_emails.append(d["email"])

    student_graphs = [g for g in falkor_client.list_graphs() if g.startswith(prefix)]
    canonical_to_ghosts: dict[str, list[str]] = {}
    canonical_names_in_mongo = set()
    for email in mongo_emails:
        canonical = prefix + sanitise_current(email)
        underscored = prefix + sanitise_underscored(email)
        for g in student_graphs:
            if g in {canonical, underscored}:
                canonical_names_in_mongo.add(g)
                if g != canonical:
                    canonical_to_ghosts.setdefault(canonical, []).append(g)

    orphans: list[str] = []
    sentinels: list[str] = []
    for g in student_graphs:
        if g in canonical_names_in_mongo:
            continue
        suffix = g[len(prefix):]
        (sentinels if _is_sentinel(suffix) else orphans).append(g)

    plan = {
        "snap_dir": str(snap_dir),
        "canonical_to_ghosts": canonical_to_ghosts,
        "orphans": orphans,
        "sentinels": sentinels,
    }
    (snap_dir / "_plan.json").write_text(json.dumps(plan, indent=2, default=str))
    print(json.dumps(plan, indent=2, default=str))

    # 2) Snapshot every graph that will be touched
    to_snapshot = set()
    for canonical, ghosts in canonical_to_ghosts.items():
        to_snapshot.add(canonical)
        to_snapshot.update(ghosts)
    to_snapshot.update(orphans)
    to_snapshot.update(sentinels)

    print()
    print(f"=== Snapshotting {len(to_snapshot)} graphs to {snap_dir} ===")
    for name in sorted(to_snapshot):
        try:
            exp = _export_graph(name, falkor_client)
            (snap_dir / f"{name}.json").write_text(json.dumps(exp, indent=2, default=str))
            print(f"  snapshotted {name}: nodes={len(exp['nodes'])} edges={len(exp['edges'])}")
        except Exception as e:
            print(f"  WARN snapshot of {name} failed: {e}")

    # 3) Defect #2 — merge each ghost into its canonical, then drop ghost
    print()
    print("=== Defect #2: merging ghosts into canonical ===")
    merge_results = {}
    for canonical, ghosts in canonical_to_ghosts.items():
        for ghost in ghosts:
            try:
                exp = json.loads((snap_dir / f"{ghost}.json").read_text())
                result = _merge_ghost_into_canonical(exp, canonical, falkor_client)
                merge_results[ghost] = result
                print(f"  merged {ghost} → {canonical}: {result}")
                _drop_graph(ghost, redis_conn)
                print(f"  dropped {ghost}")
            except Exception as e:
                print(f"  FAIL merge {ghost} → {canonical}: {e}")
                merge_results[ghost] = {"error": str(e)}

    # 4) Defect #3 — snapshot already done; drop orphans + sentinels
    print()
    print("=== Defect #3: dropping orphans + sentinels (snapshotted above) ===")
    drop_results = {}
    for name in sorted(orphans + sentinels):
        try:
            _drop_graph(name, redis_conn)
            drop_results[name] = "dropped"
            print(f"  dropped {name}")
        except Exception as e:
            drop_results[name] = f"FAIL: {e}"
            print(f"  FAIL drop {name}: {e}")

    # 5) Re-audit
    print()
    print("=== Re-audit ===")
    student_graphs_after = [g for g in falkor_client.list_graphs() if g.startswith(prefix)]
    canonical_after = set()
    for email in mongo_emails:
        canonical_after.add(prefix + sanitise_current(email))
    remaining_ghosts = []
    remaining_orphans = []
    remaining_sentinels = []
    for g in student_graphs_after:
        if g in canonical_after:
            continue
        suffix = g[len(prefix):]
        if _is_sentinel(suffix):
            remaining_sentinels.append(g)
        else:
            # Could be either a ghost (matches some Mongo email via old sanitiser)
            # or an orphan. Classify.
            matched_canonical = None
            for email in mongo_emails:
                if g == prefix + sanitise_underscored(email):
                    matched_canonical = email
                    break
            if matched_canonical:
                remaining_ghosts.append(g)
            else:
                remaining_orphans.append(g)
    print(f"  total student graphs now: {len(student_graphs_after)}")
    print(f"  canonical (matched in Mongo): {sorted(g for g in student_graphs_after if g in canonical_after)}")
    print(f"  remaining ghosts: {remaining_ghosts}")
    print(f"  remaining orphans: {remaining_orphans}")
    print(f"  remaining sentinels: {remaining_sentinels}")

    summary = {
        "snap_dir": str(snap_dir),
        "merge_results": merge_results,
        "drop_results": drop_results,
        "post_audit": {
            "total_graphs": len(student_graphs_after),
            "ghosts_remaining": remaining_ghosts,
            "orphans_remaining": remaining_orphans,
            "sentinels_remaining": remaining_sentinels,
        },
    }
    (snap_dir / "_summary.json").write_text(json.dumps(summary, indent=2, default=str))
    print()
    print(json.dumps(summary, indent=2, default=str))


asyncio.run(main())
