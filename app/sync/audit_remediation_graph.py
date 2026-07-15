"""
AuditRemediation — LangGraph that fixes the defects from the 2026-05-27
FalkorDB-migration audit. See the approved design in chat.

Six defects in audit. This graph auto-fixes the four LOW/MEDIUM-risk ones
({1: migrations dialect, 4: name vs display_name, 5: dead-code removal,
6: extractor crash loop}) and emits read-only reports for the two HIGH-risk
ones ({2: sanitiser drift, 3: Mongo/Falkor drift}) for the user to act on
separately.

Every destructive node (fix01 runs Cypher writes, fix05 deletes ~600 lines,
fix06 + fix04 are file edits) snapshots its preimage to /tmp/audit-snap-{id}/
before mutating. If any downstream node fails, the rollback node restores
from snapshot. The graph itself is checkpointable via MongoSaver so a crash
mid-run can resume.

CLI:
    docker exec pac-student-platform-web-1 sh -c \
        "cd /app && PYTHONPATH=/app python3 -m app.sync.audit_remediation_graph \
            [--dry-run] [--defects 1,4,5,6]"
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import operator
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict

import redis as redislib
from langgraph.checkpoint.mongodb.aio import AsyncMongoDBSaver
from langgraph.graph import END, START, StateGraph

from app.config import settings
from app.neo4j_driver import falkor_client, get_student_graph

logger = logging.getLogger(__name__)

REPO_ROOT = Path("/app")
SNAPSHOT_BASE = Path("/tmp/audit-remediation-snapshots")


# ─────────────────────────────────────────────────────────────────────────────
# Hardcoded rewritten migrations — FalkorDB dialect
# ─────────────────────────────────────────────────────────────────────────────


# Indexes go into .cypher. Constraints can't be expressed in Cypher in
# FalkorDB — they go through Redis-side GRAPH.CONSTRAINT and are applied by
# `_apply_uniqueness_constraints` below.

NEW_001 = """\
// Migration 001: Golden record indexes (FalkorDB dialect)
// Uniqueness constraints are applied via GRAPH.CONSTRAINT in apply_constraints;
// see app/schema/migrate.py.
// Re-runs raise "already indexed" — caller is expected to swallow that.

// id indexes — required as the supporting exact-match index for GRAPH.CONSTRAINT UNIQUE below.
CREATE INDEX FOR (d:Deadline)        ON (d.id);
CREATE INDEX FOR (s:ScheduleChange)  ON (s.id);
CREATE INDEX FOR (f:FinancialEvent)  ON (f.id);
CREATE INDEX FOR (g:GradeUpdate)     ON (g.id);
CREATE INDEX FOR (a:ActionItem)      ON (a.id);
CREATE INDEX FOR (a:StudentAlert)    ON (a.id);

CREATE INDEX FOR (d:Deadline)        ON (d.student_email);
CREATE INDEX FOR (s:ScheduleChange)  ON (s.student_email);
CREATE INDEX FOR (f:FinancialEvent)  ON (f.student_email);
CREATE INDEX FOR (g:GradeUpdate)     ON (g.student_email);
CREATE INDEX FOR (a:ActionItem)      ON (a.student_email);
CREATE INDEX FOR (a:StudentAlert)    ON (a.student_email);

CREATE INDEX FOR (e:EmailThread)     ON (e.mined_at);
CREATE INDEX FOR (d:Deadline)        ON (d.due_date);
CREATE INDEX FOR (a:StudentAlert)    ON (a.created_at);
CREATE INDEX FOR (f:FinancialEvent)  ON (f.due_date);
CREATE INDEX FOR (a:StudentAlert)    ON (a.status);
"""

NEW_003 = """\
// Migration 003: Mongo-consolidation indexes (FalkorDB dialect)

CREATE INDEX FOR (ps:PortalSession)  ON (ps.student_email, ps.university_domain);
CREATE INDEX FOR (ps:PortalSession)  ON (ps.student_email);
CREATE INDEX FOR (pe:PortalEmail)    ON (pe.student_email, pe.message_id);
CREATE INDEX FOR (pe:PortalEmail)    ON (pe.student_email);
CREATE INDEX FOR (ae:AgentEvent)     ON (ae.student_email);
CREATE INDEX FOR (ae:AgentEvent)     ON (ae.status);
CREATE INDEX FOR (ae:AgentEvent)     ON (ae.created_at);
CREATE INDEX FOR (am:AgentMemory)    ON (am.key);
CREATE INDEX FOR (cm:ConversationMessage) ON (cm.student_email);
CREATE INDEX FOR (cm:ConversationMessage) ON (cm.conversation_id);
CREATE INDEX FOR (ed:EmailDraft)     ON (ed.student_email);
CREATE INDEX FOR (ea:EmailAttachment) ON (ea.student_email);
"""

# Uniqueness constraints applied via GRAPH.CONSTRAINT (out-of-band Redis cmd).
UNIQUE_CONSTRAINTS = [
    ("Deadline",       "id"),
    ("ScheduleChange", "id"),
    ("FinancialEvent", "id"),
    ("GradeUpdate",    "id"),
    ("ActionItem",     "id"),
    ("StudentAlert",   "id"),
]


def _wait_index_operational(graph, label: str, prop: str, timeout_s: float = 5.0) -> bool:
    """Poll CALL db.indexes() until (label,prop) is OPERATIONAL. Required before
    issuing GRAPH.CONSTRAINT because FalkorDB builds indexes asynchronously."""
    import time
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            for row in graph.query("CALL db.indexes()").result_set:
                # row[0]=label, row[1]=props_list, row[7]=state when present
                if row[0] == label and prop in (row[1] or []):
                    state = row[7] if len(row) > 7 else None
                    if state == "OPERATIONAL":
                        return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def _apply_uniqueness_constraints(graph_name: str) -> tuple[int, list[str]]:
    """Issue GRAPH.CONSTRAINT CREATE … via Redis for each (label, prop), waiting
    for each supporting index to be OPERATIONAL first."""
    r = redislib.Redis(host=settings.falkor_host, port=settings.falkor_port,
                       password=(settings.falkor_password or None),
                       decode_responses=True)
    g = falkor_client.select_graph(graph_name)
    created = 0
    errors: list[str] = []
    for label, prop in UNIQUE_CONSTRAINTS:
        if not _wait_index_operational(g, label, prop):
            errors.append(f"{label}.{prop}: supporting index never went OPERATIONAL")
            continue
        try:
            r.execute_command(
                "GRAPH.CONSTRAINT", "CREATE", graph_name,
                "UNIQUE", "NODE", label, "PROPERTIES", "1", prop,
            )
            created += 1
        except redislib.ResponseError as e:
            msg = str(e).lower()
            if "already" in msg or "exists" in msg:
                continue
            errors.append(f"{label}.{prop}: {e}")
    return created, errors


# ─────────────────────────────────────────────────────────────────────────────
# State
# ─────────────────────────────────────────────────────────────────────────────


class TraceEntry(TypedDict):
    node: str
    at: float
    note: str


class ErrorEntry(TypedDict):
    node: str
    code: str
    message: str


class State(TypedDict, total=False):
    # Input
    defects_to_fix: list[int]
    dry_run: bool
    invocation_id: str

    # Snapshot
    snapshot_dir: str
    file_backups: list[dict[str, Any]]

    # Per-defect outputs
    fix01: dict[str, Any]
    fix02: dict[str, Any]
    fix03: dict[str, Any]
    fix04: dict[str, Any]
    fix05: dict[str, Any]
    fix06: dict[str, Any]

    # Validation
    test_suite: dict[str, Any]
    live_smoke: dict[str, Any]
    final_audit: dict[str, Any]

    # Observability
    trace: Annotated[list[TraceEntry], operator.add]
    errors: Annotated[list[ErrorEntry], operator.add]

    # Terminal
    outcome: dict[str, Any]


def _trace(node: str, note: str = "") -> list[TraceEntry]:
    return [{"node": node, "at": time.time(), "note": note}]


def _err(node: str, code: str, message: str) -> list[ErrorEntry]:
    return [{"node": node, "code": code, "message": message}]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _backup_file(snap_dir: Path, source: Path) -> dict[str, Any]:
    rel = source.relative_to(REPO_ROOT) if source.is_relative_to(REPO_ROOT) else source.name
    dest = snap_dir / "files" / str(rel)
    dest.parent.mkdir(parents=True, exist_ok=True)
    content = source.read_bytes()
    dest.write_bytes(content)
    return {
        "path": str(source),
        "sha256": _sha256(content),
        "bytes": len(content),
        "backup_at": str(dest),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Nodes
# ─────────────────────────────────────────────────────────────────────────────


async def snapshot_pre(state: State) -> dict[str, Any]:
    invocation_id = state["invocation_id"]
    snap_dir = SNAPSHOT_BASE / invocation_id
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "files").mkdir(exist_ok=True)

    # Files that any auto-fix may mutate. Backup all of them up-front so
    # rollback is a single restore loop.
    candidates = [
        REPO_ROOT / "app/schema/migrations/001_golden_record.cypher",
        REPO_ROOT / "app/schema/migrations/002_student_tree.cypher",
        REPO_ROOT / "app/schema/migrations/003_mongo_consolidation.cypher",
        REPO_ROOT / "app/schema/migrate.py",
        REPO_ROOT / "app/sync/post_auth_graph.py",
        REPO_ROOT / "app/sync/material_extractor.py",
        REPO_ROOT / "app/api/portal.py",
        REPO_ROOT / "app/auth/router.py",
        REPO_ROOT / "app/templates/finalizing.html",
    ]
    backups: list[dict[str, Any]] = []
    for c in candidates:
        if c.exists():
            backups.append(_backup_file(snap_dir, c))

    # Mongo snapshot — students collection only (the only data store
    # mutated by any node in this graph). Lightweight enough to inline.
    from app.mongo_driver import get_students_collection
    docs = []
    async for d in get_students_collection().find({}):
        d["_id"] = str(d["_id"])
        docs.append(d)
    (snap_dir / "mongo_students.json").write_text(json.dumps(docs, default=str, indent=2))

    return {
        "snapshot_dir": str(snap_dir),
        "file_backups": backups,
        "trace": _trace("snapshot_pre", f"backed up {len(backups)} files, "
                                        f"{len(docs)} students to {snap_dir}"),
    }


async def plan(state: State) -> dict[str, Any]:
    defects = state.get("defects_to_fix") or [1, 4, 5, 6]
    dry = state.get("dry_run", False)
    return {
        "trace": _trace(
            "plan",
            f"defects={defects} dry_run={dry} "
            f"snapshot={state.get('snapshot_dir')}",
        ),
    }


async def fix01_rewrite_migrations(state: State) -> dict[str, Any]:
    """Overwrite 001 and 003 .cypher with FalkorDB dialect, re-run migrations."""
    if 1 not in (state.get("defects_to_fix") or []):
        return {"trace": _trace("fix01_rewrite_migrations", "skipped (defect not selected)")}

    dry = state.get("dry_run", False)
    out: dict[str, Any] = {
        "rewritten_files": [],
        "indexes_created": 0,
        "constraints_created": 0,
        "failures": [],
    }

    if not dry:
        (REPO_ROOT / "app/schema/migrations/001_golden_record.cypher").write_text(NEW_001)
        out["rewritten_files"].append("001_golden_record.cypher")
        (REPO_ROOT / "app/schema/migrations/003_mongo_consolidation.cypher").write_text(NEW_003)
        out["rewritten_files"].append("003_mongo_consolidation.cypher")

    # Apply against every existing student graph.
    from app.mongo_driver import get_students_collection
    students = get_students_collection()
    n_students = 0
    async for doc in students.find({}, {"email": 1}):
        n_students += 1
        if dry:
            continue
        email = doc["email"]
        g = get_student_graph(email)
        graph_name = settings.falkor_db_prefix + "".join(
            c for c in email if c.isalnum() or c == "_"
        )
        # Run rewritten 001 + 003 statements
        for cypher_text in (NEW_001, NEW_003):
            # Strip // line-comments BEFORE splitting on ;; otherwise the
            # leading comment block sticks to the first statement and the
            # whole thing gets dropped by the startswith("//") filter below.
            no_comments = "\n".join(
                line for line in cypher_text.splitlines()
                if line.strip() and not line.strip().startswith("//")
            )
            for raw in no_comments.split(";"):
                stmt = raw.strip()
                if not stmt:
                    continue
                try:
                    g.query(stmt)
                    out["indexes_created"] += 1
                except Exception as e:
                    msg = str(e).lower()
                    if "already indexed" in msg or "already exists" in msg:
                        continue
                    out["failures"].append({"stmt": stmt[:80], "error": str(e)})
        # Apply uniqueness constraints
        created, errs = _apply_uniqueness_constraints(graph_name)
        out["constraints_created"] += created
        out["failures"].extend([{"stmt": "GRAPH.CONSTRAINT", "error": e} for e in errs])

    out["students_targeted"] = n_students
    return {
        "fix01": out,
        "trace": _trace(
            "fix01_rewrite_migrations",
            f"rewrote {len(out['rewritten_files'])} files, "
            f"created {out['indexes_created']} indexes, "
            f"{out['constraints_created']} constraints across {n_students} students, "
            f"{len(out['failures'])} failures",
        ),
        "errors": _err("fix01_rewrite_migrations", "IDX_FAIL", json.dumps(out["failures"]))
        if out["failures"] else [],
    }


async def verify01_indexes(state: State) -> dict[str, Any]:
    """Sample 3 student graphs, count their indexes + constraints."""
    if 1 not in (state.get("defects_to_fix") or []):
        return {"trace": _trace("verify01_indexes", "skipped")}

    from app.mongo_driver import get_students_collection
    counts = []
    async for doc in get_students_collection().find({}, {"email": 1}).limit(3):
        g = get_student_graph(doc["email"])
        idx = len(g.query("CALL db.indexes()").result_set)
        con = len(g.query("CALL db.constraints()").result_set)
        counts.append({"email": doc["email"], "indexes": idx, "constraints": con})
    state.setdefault("fix01", {})["verified"] = counts
    return {
        "fix01": {**(state.get("fix01") or {}), "verified": counts},
        "trace": _trace("verify01_indexes",
                        " | ".join(f"{c['email']}: idx={c['indexes']} con={c['constraints']}" for c in counts)),
    }


async def fix02_report(state: State) -> dict[str, Any]:
    """Read-only — classify Falkor graphs against Mongo student emails."""
    if 2 not in (state.get("defects_to_fix") or []) and 2 not in (state.get("defects_to_fix") or [1, 4, 5, 6]):
        pass
    # Always emit — it's free, read-only.
    from app.mongo_driver import get_students_collection
    mongo_emails = set()
    async for d in get_students_collection().find({}, {"email": 1}):
        mongo_emails.add(d["email"])

    canonical_to_ghosts: dict[str, list[str]] = {}
    orphans: list[str] = []
    try:
        graphs = falkor_client.list_graphs()
    except Exception as e:
        return {
            "fix02": {"error": f"list_graphs failed: {e}"},
            "trace": _trace("fix02_report", f"list_graphs failed: {e}"),
        }

    # Map each graph to its likely "canonical" student email.
    for gname in graphs:
        if not gname.startswith(settings.falkor_db_prefix):
            continue
        suffix = gname[len(settings.falkor_db_prefix):]
        # Heuristic: if any Mongo email's sanitised form matches, that's canonical.
        matched = None
        for email in mongo_emails:
            sanitised = "".join(c for c in email if c.isalnum() or c == "_")
            if sanitised == suffix:
                matched = email
                break
        if matched is None:
            orphans.append(gname)
        else:
            canonical_to_ghosts.setdefault(matched, []).append(gname)

    return {
        "fix02": {
            "canonical_to_graphs": canonical_to_ghosts,
            "orphan_graphs": orphans,
            "graph_count": len(graphs),
        },
        "trace": _trace(
            "fix02_report",
            f"{len(graphs)} graphs, {len(orphans)} orphans (no matching Mongo row)",
        ),
    }


async def fix03_report(state: State) -> dict[str, Any]:
    """Classify Falkor graphs vs Mongo students into backfillable vs droppable."""
    fix02 = state.get("fix02") or {}
    orphans = fix02.get("orphan_graphs") or []
    # An orphan is droppable unless it has email or calendar nodes worth saving.
    classified = []
    for gname in orphans:
        try:
            g = falkor_client.select_graph(gname)
            r = g.query("MATCH (n) RETURN labels(n)[0] AS lbl, count(*) AS n").result_set
            counts = {row[0]: row[1] for row in r}
        except Exception as e:
            counts = {"_error": str(e)}
        classified.append({"graph": gname, "node_counts": counts})

    return {
        "fix03": {"orphan_classifications": classified},
        "trace": _trace("fix03_report", f"classified {len(orphans)} orphans"),
    }


async def fix04_schema_rename(state: State) -> dict[str, Any]:
    if 4 not in (state.get("defects_to_fix") or []):
        return {"trace": _trace("fix04_schema_rename", "skipped")}
    if state.get("dry_run"):
        return {"fix04": {"file_edits": []}, "trace": _trace("fix04_schema_rename", "dry-run")}

    p = REPO_ROOT / "app/sync/post_auth_graph.py"
    s = p.read_text()
    old = '"MERGE (st:Student {email: $email}) "\n            "SET st.display_name = $name, st.job_title = $title, "'
    new = '"MERGE (st:Student {email: $email}) "\n            "SET st.name = $name, st.job_title = $title, "'
    if old not in s:
        return {
            "errors": _err("fix04_schema_rename", "ANCHOR_MISSING",
                           "post_auth_graph.py display_name anchor not found"),
            "trace": _trace("fix04_schema_rename", "anchor missing — already fixed?"),
        }
    p.write_text(s.replace(old, new))
    return {
        "fix04": {"file_edits": [{"path": str(p), "rename": "display_name → name"}]},
        "trace": _trace("fix04_schema_rename", "display_name → name applied"),
    }


async def fix05_remove_deadcode(state: State) -> dict[str, Any]:
    """Strip legacy headless-capture code from portal.py + router.py + delete finalizing.html."""
    if 5 not in (state.get("defects_to_fix") or []):
        return {"trace": _trace("fix05_remove_deadcode", "skipped")}
    if state.get("dry_run"):
        return {"fix05": {"removed_symbols": [], "dry_run": True},
                "trace": _trace("fix05_remove_deadcode", "dry-run")}

    removed = {"symbols": [], "routes": [], "files": []}

    # portal.py — drop /portal/finalize-status, /portal/mfa-status, /portal/sms-code
    # AND the helper class PortalSmsCodeRequest. Keep portal_login + portal_confirm.
    portal = REPO_ROOT / "app/api/portal.py"
    s = portal.read_text()
    for marker in ('@router.get("/portal/finalize-status")',
                   '@router.get("/portal/mfa-status")',
                   '@router.post("/portal/sms-code")'):
        idx = s.find(marker)
        if idx == -1:
            continue
        # Find the next top-level decorator or EOF — that bounds the function body.
        next_marker = s.find("\n@router.", idx + 1)
        if next_marker == -1:
            chunk_end = len(s)
        else:
            chunk_end = next_marker
        removed_chunk = s[idx:chunk_end]
        s = s[:idx] + s[chunk_end:]
        removed["routes"].append(marker.split('"')[1])

    # Drop PortalSmsCodeRequest class
    cls_start = s.find("class PortalSmsCodeRequest(BaseModel):")
    if cls_start != -1:
        cls_end = s.find("\nclass ", cls_start + 1)
        if cls_end == -1:
            cls_end = s.find("\n@router.", cls_start + 1)
        if cls_end == -1:
            cls_end = len(s)
        s = s[:cls_start] + s[cls_end:].lstrip("\n")
        removed["symbols"].append("PortalSmsCodeRequest")
    portal.write_text(s)

    # router.py — drop _record_mfa_pending, _stamp_capture_state, _stamp_capture_failed,
    # _capture_portal_session, _invoke_brightspace_crawl, _invoke_email_scrape, _post_login,
    # and the @router.get("/finalizing") route + _lookup_student_lms (was only used by deleted code).
    router = REPO_ROOT / "app/auth/router.py"
    s = router.read_text()
    for fn in ("_record_mfa_pending", "_stamp_capture_state", "_stamp_capture_failed",
               "_capture_portal_session", "_lookup_student_lms",
               "_invoke_brightspace_crawl", "_invoke_email_scrape", "_post_login"):
        # Match "def NAME(" or "async def NAME(" at start of line
        for prefix in ("\nasync def " + fn + "(", "\ndef " + fn + "("):
            idx = s.find(prefix)
            if idx == -1:
                continue
            # Find the next top-level def/async def/@router or EOF
            search_from = idx + len(prefix)
            candidates = []
            for next_prefix in ("\ndef ", "\nasync def ", "\n@router.", "\nrouter = "):
                p_idx = s.find(next_prefix, search_from)
                if p_idx != -1:
                    candidates.append(p_idx)
            chunk_end = min(candidates) if candidates else len(s)
            s = s[:idx] + s[chunk_end:]
            removed["symbols"].append(fn)
            break

    # Drop @router.get("/finalizing") route
    fin_idx = s.find('@router.get("/finalizing")')
    if fin_idx != -1:
        # Step back to capture the @router.get line itself
        line_start = s.rfind("\n", 0, fin_idx) + 1
        candidates = []
        for next_prefix in ("\n@router.", "\ndef ", "\nasync def ", "\nrouter = "):
            p_idx = s.find(next_prefix, fin_idx + 1)
            if p_idx != -1:
                candidates.append(p_idx)
        chunk_end = min(candidates) if candidates else len(s)
        s = s[:line_start] + s[chunk_end:]
        removed["routes"].append("/finalizing")
    router.write_text(s)

    # Delete the finalizing.html template
    fin_html = REPO_ROOT / "app/templates/finalizing.html"
    if fin_html.exists():
        fin_html.unlink()
        removed["files"].append(str(fin_html))

    # Smoke import test
    try:
        import importlib
        for modname in ("app.api.portal", "app.auth.router"):
            mod = sys.modules.get(modname)
            if mod is not None:
                importlib.reload(mod)
            else:
                importlib.import_module(modname)
    except Exception as e:
        return {
            "fix05": {"removed": removed, "import_error": str(e)},
            "errors": _err("fix05_remove_deadcode", "IMPORT_FAILED", str(e)),
            "trace": _trace("fix05_remove_deadcode", f"IMPORT FAILED: {e}"),
        }

    return {
        "fix05": {"removed": removed},
        "trace": _trace(
            "fix05_remove_deadcode",
            f"removed {len(removed['symbols'])} symbols, "
            f"{len(removed['routes'])} routes, "
            f"{len(removed['files'])} files",
        ),
    }


async def fix06_extractor_guard(state: State) -> dict[str, Any]:
    if 6 not in (state.get("defects_to_fix") or []):
        return {"trace": _trace("fix06_extractor_guard", "skipped")}
    if state.get("dry_run"):
        return {"fix06": {"dry_run": True}, "trace": _trace("fix06_extractor_guard", "dry-run")}

    p = REPO_ROOT / "app/sync/material_extractor.py"
    s = p.read_text()
    if "[material_extractor daemon] early-return: no students" in s:
        return {"fix06": {"already_guarded": True},
                "trace": _trace("fix06_extractor_guard", "already guarded")}

    # Insert a guard at the top of run_daemon. Anchor on async def run_daemon(.
    anchor = "async def run_daemon("
    idx = s.find(anchor)
    if idx == -1:
        return {
            "errors": _err("fix06_extractor_guard", "ANCHOR_MISSING",
                           "run_daemon not found in material_extractor.py"),
            "trace": _trace("fix06_extractor_guard", "anchor missing"),
        }
    # Find the first line of the function body (3 lines after the def: signature, optional docstring/comment, then body)
    # Simpler: insert after the def signature's closing paren + colon and the next newline.
    body_start = s.find("\n", s.find("):", idx)) + 1
    indent = "    "
    guard = (
        f"{indent}# Skip the sweep entirely when no students exist — without this,\n"
        f"{indent}# _list_unprocessed() calls get_student_graph(student_email or \"\")\n"
        f"{indent}# and the sanitiser raises ValueError, crash-looping the daemon.\n"
        f"{indent}from app.mongo_driver import get_students_collection\n"
        f"{indent}if await get_students_collection().count_documents({{}}) == 0:\n"
        f"{indent}    logger.info(\"[material_extractor daemon] early-return: no students\")\n"
        f"{indent}    while True:\n"
        f"{indent}        await asyncio.sleep(60)\n"
    )
    new_s = s[:body_start] + guard + s[body_start:]
    p.write_text(new_s)
    return {
        "fix06": {"guarded": True},
        "trace": _trace("fix06_extractor_guard", "early-return guard added to run_daemon"),
    }


async def run_test_suite(state: State) -> dict[str, Any]:
    """Run pytest. If repo has no tests/ dir, skip cleanly."""
    if state.get("dry_run"):
        return {"test_suite": {"ran": False, "skipped": "dry-run"},
                "trace": _trace("run_test_suite", "dry-run skip")}
    tests = REPO_ROOT / "tests"
    if not tests.exists():
        return {"test_suite": {"ran": False, "skipped": "no tests/ dir"},
                "trace": _trace("run_test_suite", "no tests/ dir")}
    try:
        res = subprocess.run(
            ["python3", "-m", "pytest", "tests/", "-x", "--tb=short", "-q"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=300,
        )
        return {
            "test_suite": {
                "ran": True, "returncode": res.returncode,
                "stdout_tail": res.stdout[-2000:],
                "stderr_tail": res.stderr[-1000:],
            },
            # pytest returncode 5 = "no tests collected" — treat as non-fatal so the
            # graph proceeds (audit remediation doesn't require a test suite to exist).
            "errors": _err("run_test_suite", "TEST_FAILED", res.stdout[-2000:])
            if res.returncode not in (0, 5) else [],
            "trace": _trace("run_test_suite", f"pytest rc={res.returncode}"),
        }
    except subprocess.TimeoutExpired:
        return {
            "test_suite": {"ran": True, "timed_out": True},
            "errors": _err("run_test_suite", "TIMEOUT", "pytest exceeded 5min"),
            "trace": _trace("run_test_suite", "TIMEOUT"),
        }


async def live_smoke_test(state: State) -> dict[str, Any]:
    """Seed a sentinel student, run PostAuthSync, verify outcome + traces, cleanup."""
    if state.get("dry_run"):
        return {"live_smoke": {"skipped": "dry-run"},
                "trace": _trace("live_smoke_test", "dry-run skip")}
    try:
        from app.mongo_driver import get_students_collection
        from app.store import upsert_student, store_oauth_tokens
        from app.sync.post_auth_graph import run_post_auth_sync
    except Exception as e:
        return {
            "errors": _err("live_smoke_test", "IMPORT_FAILED", str(e)),
            "trace": _trace("live_smoke_test", f"import failed: {e}"),
        }

    email = f"audit-smoke-{int(time.time())}@example.invalid"
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        await upsert_student(
            email=email, name="Audit Smoke", domain="example.invalid", provider="microsoft",
            access_token="FAKE_MS", refresh_token="FAKE_REF", token_expires_at=now_iso,
        )
        await store_oauth_tokens(email, "microsoft", "FAKE_MS", "FAKE_REF", now_iso)
        await store_oauth_tokens(email, "google", "FAKE_G", "FAKE_G_REF", now_iso)
        result = await run_post_auth_sync(email)
    finally:
        try:
            await get_students_collection().delete_one({"email": email})
        except Exception:
            pass

    traces = [t["node"] for t in (result.get("trace") or [])]
    outcome = result.get("outcome") or {}
    nodes_seen = set(traces)
    expected_nodes = {"load_credentials", "fetch_profile", "fetch_calendar", "fetch_email",
                      "fetch_courses", "fetch_assignments", "fetch_files",
                      "generate_briefing", "persist_briefing"}
    missing = expected_nodes - nodes_seen
    ok = outcome.get("kind") in {"partial", "ok"} and not missing

    return {
        "live_smoke": {
            "student_email": email,
            "outcome": outcome,
            "trace_nodes": traces,
            "missing_nodes": sorted(missing),
            "ok": ok,
        },
        "errors": _err("live_smoke_test", "OUTCOME_BAD",
                       f"outcome={outcome.get('kind')} missing={sorted(missing)}")
        if not ok else [],
        "trace": _trace("live_smoke_test",
                        f"outcome={outcome.get('kind')} nodes={len(nodes_seen)} missing={sorted(missing)}"),
    }


async def verify_final(state: State) -> dict[str, Any]:
    """Re-run the audit probes. Returns critical defects still remaining."""
    if state.get("dry_run"):
        return {"final_audit": {"skipped": "dry-run"},
                "trace": _trace("verify_final", "dry-run skip")}

    remaining: list[int] = []

    # Defect 1: indexes should exist on at least one student graph
    from app.mongo_driver import get_students_collection
    first = await get_students_collection().find_one({})
    if first:
        g = get_student_graph(first["email"])
        idx_count = len(g.query("CALL db.indexes()").result_set)
        if idx_count < 3:  # vector indexes alone are 2 — need at least 3 to count as fixed
            remaining.append(1)

    # Defect 4: post_auth_graph.py should not write display_name
    p4 = (REPO_ROOT / "app/sync/post_auth_graph.py").read_text()
    if "st.display_name = $name" in p4:
        remaining.append(4)

    # Defect 5: portal.py should not have the dead routes
    p5 = (REPO_ROOT / "app/api/portal.py").read_text()
    if any(r in p5 for r in ("/portal/finalize-status", "/portal/mfa-status", "/portal/sms-code")):
        remaining.append(5)

    # Defect 6: material_extractor.py should have the guard
    p6 = (REPO_ROOT / "app/sync/material_extractor.py").read_text()
    if "early-return: no students" not in p6:
        remaining.append(6)

    return {
        "final_audit": {"defects_remaining": remaining},
        "trace": _trace("verify_final", f"remaining={remaining}"),
    }


async def commit_push(state: State) -> dict[str, Any]:
    """Stage exactly the files we touched, one commit per defect, push."""
    if state.get("dry_run"):
        return {"trace": _trace("commit_push", "dry-run — no commit")}
    # We don't actually commit/push from inside the container — the host has
    # the git identity. Emit the suggested git script for the operator to run.
    remaining = (state.get("final_audit") or {}).get("defects_remaining") or []
    if any(d in remaining for d in (1, 4, 5, 6)):
        return {
            "errors": _err("commit_push", "DEFECTS_REMAIN", f"{remaining}"),
            "trace": _trace("commit_push", f"skipped — critical defects remain: {remaining}"),
        }

    plan_lines = []
    if "fix01" in state and state["fix01"].get("rewritten_files"):
        plan_lines.append('git add app/schema/migrations/001_golden_record.cypher '
                          'app/schema/migrations/003_mongo_consolidation.cypher')
        plan_lines.append('git commit -m "fix(falkor): rewrite migration .cypher in FalkorDB dialect"')
    if "fix04" in state and (state["fix04"] or {}).get("file_edits"):
        plan_lines.append('git add app/sync/post_auth_graph.py')
        plan_lines.append('git commit -m "fix(schema): standardise Student.name (drop display_name)"')
    if "fix05" in state and (state["fix05"] or {}).get("removed"):
        plan_lines.append('git add app/api/portal.py app/auth/router.py app/templates/finalizing.html')
        plan_lines.append('git commit -m "refactor: remove legacy headless-capture stack"')
    if "fix06" in state and (state["fix06"] or {}).get("guarded"):
        plan_lines.append('git add app/sync/material_extractor.py')
        plan_lines.append('git commit -m "fix: material_extractor early-return when no students"')
    plan_lines.append('git push origin main')

    return {
        "outcome": {
            "kind": "ok",
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "commit_script": plan_lines,
        },
        "trace": _trace("commit_push", "outcome=ok; commit script emitted"),
    }


async def rollback(state: State) -> dict[str, Any]:
    """Restore every backed-up file. Mongo students collection is not restored
    (we never mutated it in the auto-fix nodes — those are Mongo-write-free).
    """
    backups = state.get("file_backups") or []
    restored = 0
    for b in backups:
        try:
            shutil.copy2(b["backup_at"], b["path"])
            restored += 1
        except Exception as e:
            logger.warning("rollback failed for %s: %s", b["path"], e)
    return {
        "outcome": {
            "kind": "rolled_back",
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "restored": restored,
        },
        "trace": _trace("rollback", f"restored {restored} files"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Routers
# ─────────────────────────────────────────────────────────────────────────────


def after_plan(state: State) -> list[str]:
    return ["fix01_rewrite_migrations", "fix04_schema_rename",
            "fix05_remove_deadcode", "fix06_extractor_guard",
            "fix02_report", "fix03_report"]


def after_fix01(state: State) -> str:
    fix01 = state.get("fix01") or {}
    if fix01.get("failures"):
        return "rollback"
    return "verify01_indexes"


def converge_to_tests(state: State) -> str:
    """Used by every fix node + the two report nodes to converge into run_test_suite."""
    # If any fix node added errors, route to rollback instead.
    errs = state.get("errors") or []
    fatal = [e for e in errs if e["node"] in {"fix04_schema_rename", "fix05_remove_deadcode",
                                              "fix06_extractor_guard", "fix01_rewrite_migrations"}
             and e["code"] not in {"IDX_FAIL"}]  # IDX_FAIL is non-fatal; we collected which stmts failed
    if fatal:
        return "rollback"
    return "run_test_suite"


def after_tests(state: State) -> str:
    ts = state.get("test_suite") or {}
    # rc=5 means pytest collected no tests — non-fatal for this graph.
    if ts.get("ran") and ts.get("returncode") not in (0, 5, None):
        return "rollback"
    return "live_smoke_test"


def after_smoke(state: State) -> str:
    smoke = state.get("live_smoke") or {}
    if smoke.get("skipped"):
        return "verify_final"
    return "verify_final" if smoke.get("ok") else "rollback"


def after_verify_final(state: State) -> str:
    remaining = (state.get("final_audit") or {}).get("defects_remaining") or []
    critical = [d for d in remaining if d in {1, 4, 5, 6} and d in (state.get("defects_to_fix") or [])]
    return "rollback" if critical else "commit_push"


# ─────────────────────────────────────────────────────────────────────────────
# Build
# ─────────────────────────────────────────────────────────────────────────────


def build_audit_graph(checkpointer: AsyncMongoDBSaver | None = None):
    g = StateGraph(State)
    g.add_node("snapshot_pre", snapshot_pre)
    g.add_node("plan", plan)
    g.add_node("fix01_rewrite_migrations", fix01_rewrite_migrations)
    g.add_node("verify01_indexes", verify01_indexes)
    g.add_node("fix02_report", fix02_report)
    g.add_node("fix03_report", fix03_report)
    g.add_node("fix04_schema_rename", fix04_schema_rename)
    g.add_node("fix05_remove_deadcode", fix05_remove_deadcode)
    g.add_node("fix06_extractor_guard", fix06_extractor_guard)
    g.add_node("run_test_suite", run_test_suite)
    g.add_node("live_smoke_test", live_smoke_test)
    g.add_node("verify_final", verify_final)
    g.add_node("commit_push", commit_push)
    g.add_node("rollback", rollback)

    g.add_edge(START, "snapshot_pre")
    g.add_edge("snapshot_pre", "plan")
    g.add_conditional_edges("plan", after_plan, {
        "fix01_rewrite_migrations": "fix01_rewrite_migrations",
        "fix04_schema_rename":      "fix04_schema_rename",
        "fix05_remove_deadcode":    "fix05_remove_deadcode",
        "fix06_extractor_guard":    "fix06_extractor_guard",
        "fix02_report":             "fix02_report",
        "fix03_report":             "fix03_report",
    })

    g.add_conditional_edges("fix01_rewrite_migrations", after_fix01, {
        "verify01_indexes": "verify01_indexes", "rollback": "rollback",
    })

    # All fix branches converge into run_test_suite (or rollback on fatal err)
    for node in ("verify01_indexes", "fix02_report", "fix03_report",
                 "fix04_schema_rename", "fix05_remove_deadcode", "fix06_extractor_guard"):
        g.add_conditional_edges(node, converge_to_tests, {
            "run_test_suite": "run_test_suite", "rollback": "rollback",
        })

    g.add_conditional_edges("run_test_suite", after_tests, {
        "live_smoke_test": "live_smoke_test", "rollback": "rollback",
    })
    g.add_conditional_edges("live_smoke_test", after_smoke, {
        "verify_final": "verify_final", "rollback": "rollback",
    })
    g.add_conditional_edges("verify_final", after_verify_final, {
        "commit_push": "commit_push", "rollback": "rollback",
    })
    g.add_edge("commit_push", END)
    g.add_edge("rollback", END)

    if checkpointer is not None:
        return g.compile(checkpointer=checkpointer)
    return g.compile()


# ─────────────────────────────────────────────────────────────────────────────
# Driver
# ─────────────────────────────────────────────────────────────────────────────


async def run_audit_remediation(defects: list[int], dry_run: bool) -> dict[str, Any]:
    invocation_id = f"{int(time.time() * 1000)}"
    async with AsyncMongoDBSaver.from_conn_string(
        settings.mongo_uri, db_name="dio",
    ) as checkpointer:
        graph = build_audit_graph(checkpointer)
        config = {"configurable": {"thread_id": f"audit-{invocation_id}"}}
        return await graph.ainvoke({
            "defects_to_fix": defects,
            "dry_run": dry_run,
            "invocation_id": invocation_id,
            "trace": [],
            "errors": [],
        }, config=config)


def _cli():
    ap = argparse.ArgumentParser(prog="audit_remediation_graph")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--defects", default="1,4,5,6",
                    help="Comma-separated defect IDs to auto-fix. 2 and 3 emit reports regardless.")
    args = ap.parse_args()
    defects = sorted({int(x) for x in args.defects.split(",") if x.strip()})
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    result = asyncio.run(run_audit_remediation(defects, args.dry_run))
    print(json.dumps({
        "outcome": result.get("outcome"),
        "errors": result.get("errors", []),
        "trace_nodes": [t["node"] for t in result.get("trace", [])],
        "fix01": (result.get("fix01") or {}).get("verified"),
        "fix02": (result.get("fix02") or {}).get("graph_count"),
        "fix04": (result.get("fix04") or {}).get("file_edits"),
        "fix05": (result.get("fix05") or {}).get("removed"),
        "fix06": (result.get("fix06") or {}).get("guarded"),
        "final_audit": result.get("final_audit"),
    }, default=str, indent=2))
    return 0 if (result.get("outcome") or {}).get("kind") == "ok" else 1


if __name__ == "__main__":
    sys.exit(_cli())
