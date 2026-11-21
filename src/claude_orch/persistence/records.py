"""Plain persistence records: the shapes the StateStore reads and writes.

These are deliberately dumb dataclasses (no behavior) so the persistence layer
does not depend on the planning/execution object model; those layers convert to
and from records at the boundary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RunRecord:
    run_id: str
    prompt: str
    status: str
    repo_path: str
    integration_branch: str | None = None
    base_ref: str | None = None
    replans_used: int = 0
    created_at: str = field(default_factory=utcnow)
    updated_at: str = field(default_factory=utcnow)
    base_branch: str | None = None  # branch checked out when the run started (None if detached/unknown)


@dataclass
class NodeRecord:
    node_id: str
    run_id: str
    role_name: str
    role_prompt: str
    permission_tier: str
    status: str
    task: str = ""
    requested_tier: str | None = None
    dependency_ids: list[str] = field(default_factory=list)
    branch_name: str | None = None
    checks: list[dict[str, Any]] = field(default_factory=list)
    expects_change: bool = True
    position: int = 0
    retry_base: int = 0


@dataclass
class AttemptRecord:
    run_id: str
    node_id: str
    attempt_number: int
    started_at: str | None = None
    ended_at: str | None = None
    self_report: dict[str, Any] | None = None
    verification_result: dict[str, Any] | None = None
    final_status: str | None = None
    attempt_id: int | None = None


@dataclass
class ChangeRecord:
    change_id: str
    run_id: str
    change_type: str
    payload: dict[str, Any]
    decision: str
    seq: int = 0
    applied_at: str | None = None
    reverted_at: str | None = None


@dataclass
class ApprovalRecord:
    approval_id: str
    run_id: str
    kind: str
    payload: dict[str, Any]
    status: str
    title: str = ""
    created_at: str = field(default_factory=utcnow)
    resolved_at: str | None = None


@dataclass
class CostEntry:
    run_id: str
    node_id: str | None
    tokens: int
    cost_usd: float
    recorded_at: str = field(default_factory=utcnow)
    entry_id: int | None = None


@dataclass
class ArtifactRecord:
    run_id: str
    node_id: str
    path: str
    kind: str
    artifact_id: int | None = None


@dataclass
class RunState:
    """Everything needed to rehydrate a run after a restart."""

    run: RunRecord
    nodes: list[NodeRecord]
    attempts: list[AttemptRecord]
    changes: list[ChangeRecord]
    approvals: list[ApprovalRecord]
    costs: list[CostEntry]
    artifacts: list[ArtifactRecord]
