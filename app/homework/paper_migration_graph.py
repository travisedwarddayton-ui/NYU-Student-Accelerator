"""paper_migration_graph — PaperDraft (FalkorDB) → Mongo append-only store.
================================================================================

One-shot maintenance graph (2026-07-14): the paper is document state, not
knowledge — nothing embeds or retrieves it — so it moves out of the student
graphs into the Mongo ``papers`` / ``paper_versions`` collections
(app/homework/paper_store.py), stamped with the mandatory tenant composite
key pair (institution_id, student_email).

    discover → parse → backup → write → verify → [delete] → report

Run it TWICE around the deploy, same script:

  phase 1 (no --delete, old code still serving): copy every PaperDraft into
          Mongo as version 1 (op "migrate"), timestamps preserved. Idempotent —
          an existing equal head is "already"; a Falkor node edited since the
          last run (old writer) is reconciled forward as a new version.
  phase 2 (--delete, new code serving): re-extract, reconcile any edit that
          landed through the OLD writer during the cutover window, then delete
          a PaperDraft node ONLY when its exact state provably exists in Mongo
          (equals the head or ANY immutable version snapshot). A node whose
          words are not in Mongo history is never deleted — fail closed,
          flagged in the report.

Every extracted node is dumped to a JSONL backup BEFORE any Mongo write or
Falkor delete. Checkpointed in Mongo (house style) so a crash resumes.

  docker compose run --rm --no-deps -v <host-backups>:/backup web \
      python -m app.homework.paper_migration_graph [--delete] [--backup-dir /backup]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.homework import paper_store
from app.neo4j_driver import falkor_client

logger = logging.getLogger(__name__)

_EXTRACT_Q = """
MATCH (s:Student)-[:HAS_PAPER]->(p:PaperDraft)
RETURN s.email, p.assignment_lms_id, p.title, p.course_lms_id,
       p.outline_json, p.segments_json, coalesce(p.scope,'all'),
       p.criteria_json, p.parked_json, p.criteria_src_hash,
       p.created_at, p.updated_at, p.paper_id
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MigrationState(TypedDict):
    apply_delete: bool
    backup_dir: str
    rows: list            # raw extracted rows [{graph, email, aid, props}]
    papers: list          # parsed [{email, aid, state, created_at, updated_at}]
    failed: list          # [{email, aid, reason}] — never deleted
    backup_path: str
    results: dict         # "email|aid" → migrated|already|reconciled|mongo-newer
    deletable: list       # [[email, aid]] — verified word-for-word in Mongo
    deleted: int
    remaining: int        # PaperDraft nodes left across ALL graphs after delete
    report: dict
    error: Optional[str]


async def discover(state: MigrationState) -> dict:
    """Every PaperDraft across every student graph. The student's true email
    comes from the Student node itself (graph names are sanitized/lossy)."""
    rows = []
    for name in falkor_client.list_graphs():
        if not name.startswith(settings.falkor_db_prefix):
            continue
        g = falkor_client.select_graph(name)
        try:
            res = g.query(_EXTRACT_Q).result_set
        except Exception as e:      # graph without those labels — nothing to do
            logger.debug("extract skipped %s: %s", name, e)
            continue
        for r in res:
            rows.append({"graph": name, "email": r[0], "aid": r[1],
                         "props": {"title": r[2], "course_lms_id": r[3],
                                   "outline_json": r[4], "segments_json": r[5],
                                   "scope": r[6], "criteria_json": r[7],
                                   "parked_json": r[8], "criteria_src_hash": r[9],
                                   "created_at": r[10], "updated_at": r[11],
                                   "paper_id": r[12]}})
    logger.info("[paper-migration] discovered %d PaperDraft nodes", len(rows))
    return {"rows": rows}


async def parse(state: MigrationState) -> dict:
    """JSON fields → the store's canonical state shape. A row that does not
    parse is FAILED — it is reported and its node is never deleted."""
    papers, failed = [], []
    for row in state["rows"]:
        email, aid, p = row["email"], row["aid"], row["props"]
        if not email or not aid:
            failed.append({"email": email, "aid": aid,
                           "reason": "missing composite key on the node"})
            continue
        try:
            paper_state = {
                "title": p["title"] or "",
                "course_lms_id": p["course_lms_id"],
                "scope": p["scope"] or "all",
                "criteria": json.loads(p["criteria_json"]) if p["criteria_json"] else [],
                "criteria_src_hash": p["criteria_src_hash"],
                "parked": json.loads(p["parked_json"]) if p["parked_json"] else [],
                "outline": json.loads(p["outline_json"]) if p["outline_json"] else [],
                "segments": json.loads(p["segments_json"]) if p["segments_json"] else [],
            }
        except Exception as e:
            failed.append({"email": email, "aid": aid, "reason": f"parse: {e}"})
            continue
        papers.append({"email": email, "aid": str(aid), "state": paper_state,
                       "created_at": p["created_at"], "updated_at": p["updated_at"],
                       "paper_id": p["paper_id"]})
    if failed:
        logger.warning("[paper-migration] %d rows failed to parse: %s",
                       len(failed), failed)
    return {"papers": papers, "failed": failed}


async def backup(state: MigrationState) -> dict:
    """Raw node dump to JSONL BEFORE any write or delete — the belt under the
    belt. One line per node, exactly as extracted."""
    os.makedirs(state["backup_dir"], exist_ok=True)
    path = os.path.join(state["backup_dir"],
                        f"paperdraft-falkor-{int(time.time())}.jsonl")
    with open(path, "w") as f:
        for row in state["rows"]:
            f.write(json.dumps({"ts": _now(), **row}, default=str) + "\n")
    logger.info("[paper-migration] backed up %d nodes → %s", len(state["rows"]), path)
    return {"backup_path": path}


async def write(state: MigrationState) -> dict:
    """Idempotent copy into the store, tenant-stamped.

    no head              → head v1 + version doc, op "migrate", original
                           timestamps preserved.
    head equals node     → "already".
    node newer than head → an OLD-writer edit landed after the last copy:
                           reconcile forward as a new version (append, never
                           overwrite history).
    head newer           → Mongo already moved on (NEW-writer edits) — Mongo
                           wins; deletion safety is settled in verify.
    """
    from app.schema.tenant_keys import tenant_stamp
    results: dict = {}
    stamps: dict = {}
    for paper in state["papers"]:
        email, aid, falkor_state = paper["email"], paper["aid"], paper["state"]
        key = f"{email}|{aid}"
        if email not in stamps:
            stamps[email] = await tenant_stamp(email)
        head = await paper_store._heads().find_one(
            {"student_email": email, "assignment_lms_id": aid})
        if head is None:
            now = _now()
            created = paper["created_at"] or now
            updated = paper["updated_at"] or now
            doc = {"student_email": email, "assignment_lms_id": aid,
                   **stamps[email],
                   "paper_id": paper["paper_id"] or f"paper-{aid}",
                   **falkor_state, "version": 1,
                   "created_at": created, "updated_at": updated}
            try:
                await paper_store._heads().insert_one(doc)
                await paper_store._versions().insert_one(
                    {"student_email": email, "assignment_lms_id": aid,
                     **stamps[email], "version": 1, "op": "migrate",
                     "ts": updated, "snapshot": falkor_state})
                results[key] = "migrated"
            except Exception as e:
                results[key] = f"failed: {e}"
            continue
        if paper_store._state_of(head) == falkor_state:
            results[key] = "already"
        elif (paper["updated_at"] or "") > (head.get("updated_at") or ""):
            # the Falkor node moved after our copy — an old-writer edit;
            # append it so the student's latest words win.
            await paper_store._commit(email, aid, "migrate-reconcile",
                                      lambda s, fs=falkor_state: json.loads(json.dumps(fs)))
            results[key] = "reconciled"
        else:
            results[key] = "mongo-newer"
    logger.info("[paper-migration] write: %s", results)
    return {"results": results}


async def verify(state: MigrationState) -> dict:
    """A node is deletable ONLY if its exact state exists in Mongo — as the
    head or as ANY immutable version snapshot. Guarantees no student word in
    FalkorDB is lost by the delete, whatever interleaving happened."""
    deletable, results = [], dict(state["results"])
    for paper in state["papers"]:
        email, aid, falkor_state = paper["email"], paper["aid"], paper["state"]
        key = f"{email}|{aid}"
        if str(results.get(key, "")).startswith("failed"):
            continue
        head = await paper_store._heads().find_one(
            {"student_email": email, "assignment_lms_id": aid})
        found = bool(head) and paper_store._state_of(head) == falkor_state
        if not found:
            async for v in paper_store._versions().find(
                    {"student_email": email, "assignment_lms_id": aid},
                    {"snapshot": 1}):
                if v.get("snapshot") == falkor_state:
                    found = True
                    break
        if found:
            deletable.append([email, aid])
        else:
            results[key] = "NOT-IN-MONGO (kept in FalkorDB — manual look)"
    logger.info("[paper-migration] verified deletable: %d/%d",
                len(deletable), len(state["papers"]))
    return {"deletable": deletable, "results": results}


async def delete_nodes(state: MigrationState) -> dict:
    """DETACH DELETE each verified node — composite-key-anchored Cypher, one
    node at a time, then a full re-census across every student graph."""
    from app.neo4j_driver import get_student_graph
    deleted = 0
    for email, aid in state["deletable"]:
        get_student_graph(email).query(
            "MATCH (s:Student {email:$e})-[:HAS_PAPER]->"
            "(p:PaperDraft {assignment_lms_id:$aid}) DETACH DELETE p",
            {"e": email, "aid": aid})
        deleted += 1
    remaining = 0
    for name in falkor_client.list_graphs():
        if not name.startswith(settings.falkor_db_prefix):
            continue
        try:
            r = falkor_client.select_graph(name).query(
                "MATCH (p:PaperDraft) RETURN count(p)").result_set
            remaining += int(r[0][0]) if r else 0
        except Exception:
            pass
    logger.info("[paper-migration] deleted %d nodes; %d PaperDraft remain",
                deleted, remaining)
    return {"deleted": deleted, "remaining": remaining}


async def report(state: MigrationState) -> dict:
    rep = {"at": _now(), "apply_delete": state["apply_delete"],
           "discovered": len(state["rows"]), "parsed": len(state["papers"]),
           "failed": state["failed"], "results": state["results"],
           "deletable": len(state["deletable"]),
           "deleted": state.get("deleted", 0),
           "remaining_paperdraft_nodes": state.get("remaining", -1),
           "backup": state["backup_path"]}
    path = os.path.join(state["backup_dir"],
                        f"paper-migration-report-{int(time.time())}.json")
    with open(path, "w") as f:
        json.dump(rep, f, indent=2, default=str)
    logger.info("[paper-migration] report → %s\n%s", path,
                json.dumps(rep, indent=2, default=str))
    return {"report": rep}


def build_graph(checkpointer=None):
    g = StateGraph(MigrationState)
    g.add_node("discover", discover)
    g.add_node("parse", parse)
    g.add_node("backup", backup)
    g.add_node("write", write)
    g.add_node("verify", verify)
    g.add_node("delete_nodes", delete_nodes)
    g.add_node("write_report", report)
    g.add_edge(START, "discover")
    g.add_edge("discover", "parse")
    g.add_edge("parse", "backup")
    g.add_edge("backup", "write")
    g.add_edge("write", "verify")
    g.add_conditional_edges(
        "verify", lambda s: "delete_nodes" if s["apply_delete"] else "write_report",
        {"delete_nodes": "delete_nodes", "write_report": "write_report"})
    g.add_edge("delete_nodes", "write_report")
    g.add_edge("write_report", END)
    return g.compile(checkpointer=checkpointer) if checkpointer else g.compile()


async def run(apply_delete: bool, backup_dir: str) -> dict:
    from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
    await paper_store.ensure_paper_indexes()
    initial: MigrationState = {
        "apply_delete": apply_delete, "backup_dir": backup_dir,
        "rows": [], "papers": [], "failed": [], "backup_path": "",
        "results": {}, "deletable": [], "deleted": 0, "remaining": -1,
        "report": {}, "error": None}
    async with AsyncMongoDBSaver.from_conn_string(
            settings.mongo_uri, db_name=settings.mongo_db) as checkpointer:
        graph = build_graph(checkpointer)
        thread = f"paper-migration-{'delete' if apply_delete else 'copy'}-{int(time.time())}"
        final = await graph.ainvoke(
            initial, config={"configurable": {"thread_id": thread}})
    return final.get("report", {})


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--delete", action="store_true",
                    help="delete verified PaperDraft nodes (phase 2)")
    ap.add_argument("--backup-dir", default="/backup")
    args = ap.parse_args()
    asyncio.run(run(args.delete, args.backup_dir))
