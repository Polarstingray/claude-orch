"""SQLite implementation of StateStore.

Every public write runs in its own transaction and commits before returning, so
the database is never ahead of the work the orchestrator has acted on. WAL mode
plus a busy timeout let a separate ``claude-orch approve`` process write while a
run is live.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Any, Iterator

from .records import (
    ApprovalRecord,
    ArtifactRecord,
    AttemptRecord,
    ChangeRecord,
    CostEntry,
    NodeRecord,
    RunRecord,
    RunState,
    utcnow,
)
from .store import RunNotFound, StateStore


def _dumps(value: Any) -> str | None:
    return None if value is None else json.dumps(value)


def _loads(value: str | None) -> Any:
    return None if value is None else json.loads(value)


class SqliteStateStore(StateStore):
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(db_path), check_same_thread=False, isolation_level=None, timeout=30
        )
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        schema = resources.files(__package__).joinpath("schema.sql").read_text()
        self._conn.executescript(schema)
        self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after a database was first created."""
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(runs)")}
        if "base_branch" not in cols:
            self._conn.execute("ALTER TABLE runs ADD COLUMN base_branch TEXT")

    # ------------------------------------------------------------------
    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- runs -----------------------------------------------------------
    def create_run(self, run: RunRecord) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO runs (run_id, prompt, status, repo_path, integration_branch,"
                " base_ref, base_branch, replans_used, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (run.run_id, run.prompt, run.status, run.repo_path, run.integration_branch,
                 run.base_ref, run.base_branch, run.replans_used, run.created_at, run.updated_at),
            )

    def _update_run(self, c: sqlite3.Connection, run: RunRecord) -> None:
        run.updated_at = utcnow()
        cur = c.execute(
            "UPDATE runs SET prompt=?, status=?, repo_path=?, integration_branch=?, base_ref=?,"
            " base_branch=?, replans_used=?, updated_at=? WHERE run_id=?",
            (run.prompt, run.status, run.repo_path, run.integration_branch, run.base_ref,
             run.base_branch, run.replans_used, run.updated_at, run.run_id),
        )
        if cur.rowcount == 0:
            raise RunNotFound(run.run_id)

    def update_run(self, run: RunRecord) -> None:
        with self._tx() as c:
            self._update_run(c, run)

    @staticmethod
    def _run_from_row(r: sqlite3.Row) -> RunRecord:
        return RunRecord(
            run_id=r["run_id"], prompt=r["prompt"], status=r["status"],
            repo_path=r["repo_path"], integration_branch=r["integration_branch"],
            base_ref=r["base_ref"], base_branch=r["base_branch"], replans_used=r["replans_used"],
            created_at=r["created_at"], updated_at=r["updated_at"],
        )

    def get_run(self, run_id: str) -> RunRecord:
        rows = self._query("SELECT * FROM runs WHERE run_id=?", (run_id,))
        if not rows:
            raise RunNotFound(run_id)
        return self._run_from_row(rows[0])

    def list_runs(self) -> list[RunRecord]:
        return [self._run_from_row(r) for r in self._query("SELECT * FROM runs ORDER BY created_at DESC")]

    # --- nodes ----------------------------------------------------------
    @staticmethod
    def _upsert_node(c: sqlite3.Connection, n: NodeRecord) -> None:
        c.execute(
            "INSERT INTO nodes (node_id, run_id, role_name, role_prompt, task, permission_tier,"
            " requested_tier, status, dependency_ids, branch_name, checks, expects_change, position,"
            " retry_base) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(run_id, node_id) DO UPDATE SET role_name=excluded.role_name,"
            " role_prompt=excluded.role_prompt, task=excluded.task,"
            " permission_tier=excluded.permission_tier, requested_tier=excluded.requested_tier,"
            " status=excluded.status, dependency_ids=excluded.dependency_ids,"
            " branch_name=excluded.branch_name, checks=excluded.checks,"
            " expects_change=excluded.expects_change, position=excluded.position,"
            " retry_base=excluded.retry_base",
            (n.node_id, n.run_id, n.role_name, n.role_prompt, n.task, n.permission_tier,
             n.requested_tier, n.status, json.dumps(n.dependency_ids), n.branch_name,
             json.dumps(n.checks), int(n.expects_change), n.position, n.retry_base),
        )

    def save_node(self, node: NodeRecord) -> None:
        with self._tx() as c:
            self._upsert_node(c, node)

    def delete_node(self, run_id: str, node_id: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM nodes WHERE run_id=? AND node_id=?", (run_id, node_id))

    def save_snapshot(self, run: RunRecord, nodes: list[NodeRecord]) -> None:
        with self._tx() as c:
            self._update_run(c, run)
            keep = {n.node_id for n in nodes}
            existing = {r["node_id"] for r in c.execute(
                "SELECT node_id FROM nodes WHERE run_id=?", (run.run_id,))}
            for stale in existing - keep:
                c.execute("DELETE FROM nodes WHERE run_id=? AND node_id=?", (run.run_id, stale))
            for n in nodes:
                self._upsert_node(c, n)

    @staticmethod
    def _node_from_row(r: sqlite3.Row) -> NodeRecord:
        return NodeRecord(
            node_id=r["node_id"], run_id=r["run_id"], role_name=r["role_name"],
            role_prompt=r["role_prompt"], task=r["task"], permission_tier=r["permission_tier"],
            requested_tier=r["requested_tier"], status=r["status"],
            dependency_ids=json.loads(r["dependency_ids"]), branch_name=r["branch_name"],
            checks=json.loads(r["checks"]), expects_change=bool(r["expects_change"]),
            position=r["position"], retry_base=r["retry_base"],
        )

    # --- attempts -------------------------------------------------------
    def append_attempt(self, a: AttemptRecord) -> int:
        with self._tx() as c:
            cur = c.execute(
                "INSERT INTO node_attempts (run_id, node_id, attempt_number, started_at, ended_at,"
                " self_report, verification_result, final_status) VALUES (?,?,?,?,?,?,?,?)",
                (a.run_id, a.node_id, a.attempt_number, a.started_at, a.ended_at,
                 _dumps(a.self_report), _dumps(a.verification_result), a.final_status),
            )
            a.attempt_id = cur.lastrowid
            return a.attempt_id  # type: ignore[return-value]

    def update_attempt(self, a: AttemptRecord) -> None:
        if a.attempt_id is None:
            raise ValueError("attempt has no attempt_id; append it first")
        with self._tx() as c:
            c.execute(
                "UPDATE node_attempts SET started_at=?, ended_at=?, self_report=?,"
                " verification_result=?, final_status=? WHERE attempt_id=?",
                (a.started_at, a.ended_at, _dumps(a.self_report),
                 _dumps(a.verification_result), a.final_status, a.attempt_id),
            )

    # --- change log -----------------------------------------------------
    def append_change_log(self, ch: ChangeRecord) -> None:
        with self._tx() as c:
            (seq,) = c.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM graph_changes WHERE run_id=?", (ch.run_id,)
            ).fetchone()
            ch.seq = seq
            c.execute(
                "INSERT INTO graph_changes (change_id, run_id, seq, change_type, payload, decision,"
                " applied_at, reverted_at) VALUES (?,?,?,?,?,?,?,?)",
                (ch.change_id, ch.run_id, ch.seq, ch.change_type, json.dumps(ch.payload),
                 ch.decision, ch.applied_at, ch.reverted_at),
            )

    def update_change(self, ch: ChangeRecord) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE graph_changes SET decision=?, applied_at=?, reverted_at=? WHERE change_id=?",
                (ch.decision, ch.applied_at, ch.reverted_at, ch.change_id),
            )

    # --- approvals ------------------------------------------------------
    def save_approval(self, ap: ApprovalRecord) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT INTO approvals (approval_id, run_id, kind, title, payload, status,"
                " created_at, resolved_at) VALUES (?,?,?,?,?,?,?,?)"
                " ON CONFLICT(approval_id) DO UPDATE SET status=excluded.status,"
                " payload=excluded.payload, title=excluded.title, resolved_at=excluded.resolved_at",
                (ap.approval_id, ap.run_id, ap.kind, ap.title, json.dumps(ap.payload),
                 ap.status, ap.created_at, ap.resolved_at),
            )

    @staticmethod
    def _approval_from_row(r: sqlite3.Row) -> ApprovalRecord:
        return ApprovalRecord(
            approval_id=r["approval_id"], run_id=r["run_id"], kind=r["kind"], title=r["title"],
            payload=json.loads(r["payload"]), status=r["status"], created_at=r["created_at"],
            resolved_at=r["resolved_at"],
        )

    def get_approval(self, approval_id: str) -> ApprovalRecord:
        rows = self._query("SELECT * FROM approvals WHERE approval_id=?", (approval_id,))
        if not rows:
            raise KeyError(f"no such approval: {approval_id}")
        return self._approval_from_row(rows[0])

    def list_approvals(self, run_id: str, status: str | None = None) -> list[ApprovalRecord]:
        if status is None:
            rows = self._query(
                "SELECT * FROM approvals WHERE run_id=? ORDER BY created_at", (run_id,))
        else:
            rows = self._query(
                "SELECT * FROM approvals WHERE run_id=? AND status=? ORDER BY created_at",
                (run_id, status))
        return [self._approval_from_row(r) for r in rows]

    def resolve_approval(self, approval_id: str, status: str) -> ApprovalRecord:
        with self._tx() as c:
            cur = c.execute(
                "UPDATE approvals SET status=?, resolved_at=? WHERE approval_id=? AND status='pending'",
                (status, utcnow(), approval_id),
            )
            if cur.rowcount == 0:
                row = c.execute(
                    "SELECT status FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
                if row is None:
                    raise KeyError(f"no such approval: {approval_id}")
                raise ValueError(f"approval {approval_id} already {row['status']}")
        return self.get_approval(approval_id)

    # --- cost & artifacts ----------------------------------------------
    def append_cost_entry(self, e: CostEntry) -> None:
        with self._tx() as c:
            cur = c.execute(
                "INSERT INTO cost_ledger (run_id, node_id, tokens, cost_usd, recorded_at)"
                " VALUES (?,?,?,?,?)",
                (e.run_id, e.node_id, e.tokens, e.cost_usd, e.recorded_at),
            )
            e.entry_id = cur.lastrowid

    def add_artifact(self, a: ArtifactRecord) -> None:
        with self._tx() as c:
            cur = c.execute(
                "INSERT INTO artifacts (run_id, node_id, path, kind) VALUES (?,?,?,?)",
                (a.run_id, a.node_id, a.path, a.kind),
            )
            a.artifact_id = cur.lastrowid

    # --- load -----------------------------------------------------------
    def load_run_state(self, run_id: str) -> RunState:
        run = self.get_run(run_id)
        nodes = [self._node_from_row(r) for r in self._query(
            "SELECT * FROM nodes WHERE run_id=? ORDER BY position, node_id", (run_id,))]
        attempts = [
            AttemptRecord(
                attempt_id=r["attempt_id"], run_id=r["run_id"], node_id=r["node_id"],
                attempt_number=r["attempt_number"], started_at=r["started_at"],
                ended_at=r["ended_at"], self_report=_loads(r["self_report"]),
                verification_result=_loads(r["verification_result"]),
                final_status=r["final_status"],
            )
            for r in self._query(
                "SELECT * FROM node_attempts WHERE run_id=? ORDER BY attempt_id", (run_id,))
        ]
        changes = [
            ChangeRecord(
                change_id=r["change_id"], run_id=r["run_id"], seq=r["seq"],
                change_type=r["change_type"], payload=json.loads(r["payload"]),
                decision=r["decision"], applied_at=r["applied_at"], reverted_at=r["reverted_at"],
            )
            for r in self._query(
                "SELECT * FROM graph_changes WHERE run_id=? ORDER BY seq", (run_id,))
        ]
        costs = [
            CostEntry(
                entry_id=r["entry_id"], run_id=r["run_id"], node_id=r["node_id"],
                tokens=r["tokens"], cost_usd=r["cost_usd"], recorded_at=r["recorded_at"],
            )
            for r in self._query(
                "SELECT * FROM cost_ledger WHERE run_id=? ORDER BY entry_id", (run_id,))
        ]
        artifacts = [
            ArtifactRecord(
                artifact_id=r["artifact_id"], run_id=r["run_id"], node_id=r["node_id"],
                path=r["path"], kind=r["kind"],
            )
            for r in self._query(
                "SELECT * FROM artifacts WHERE run_id=? ORDER BY artifact_id", (run_id,))
        ]
        return RunState(
            run=run, nodes=nodes, attempts=attempts, changes=changes,
            approvals=self.list_approvals(run_id), costs=costs, artifacts=artifacts,
        )
