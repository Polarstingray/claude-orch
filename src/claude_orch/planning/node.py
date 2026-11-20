"""Node, Role, Edge, Attempt: the unit-of-work model and its lifecycle (State pattern)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..persistence.records import AttemptRecord, NodeRecord
from ..types import NodeStatus, PermissionTier


class IllegalTransition(RuntimeError):
    pass


S = NodeStatus

# Allowed lifecycle transitions (design Fig. "Node lifecycle"). Extra edges:
#  * RUNNING/VERIFYING -> PENDING: a crash mid-node is reset on resume.
#  * RUNNING -> FAILED: an infrastructure failure skips verification.
#  * AWAITING_APPROVAL -> PENDING: a human approved another round of retries.
#  * PENDING -> AWAITING_APPROVAL: blocked on a pending escalation.
#  * any non-terminal -> CANCELLED: run halt / node removal.
TRANSITIONS: dict[NodeStatus, set[NodeStatus]] = {
    S.PENDING: {S.RUNNING, S.AWAITING_APPROVAL, S.CANCELLED},
    S.RUNNING: {S.VERIFYING, S.FAILED, S.PENDING, S.CANCELLED},
    S.VERIFYING: {S.SUCCESS, S.FAILED, S.PENDING, S.CANCELLED},
    S.FAILED: {S.PENDING, S.AWAITING_APPROVAL, S.CANCELLED},
    S.AWAITING_APPROVAL: {S.PENDING, S.FAILED, S.CANCELLED},
    S.SUCCESS: set(),
    S.CANCELLED: {S.PENDING},
}


@dataclass
class Role:
    name: str
    system_prompt: str


@dataclass(frozen=True)
class Edge:
    """``from_id`` must succeed before ``to_id`` may run."""

    from_id: str
    to_id: str


@dataclass
class Attempt:
    attempt_number: int
    started_at: str | None = None
    ended_at: str | None = None
    self_report: dict[str, Any] | None = None
    verification_result: dict[str, Any] | None = None
    final_status: str | None = None
    attempt_id: int | None = None

    @property
    def passed(self) -> bool:
        return self.final_status == NodeStatus.SUCCESS.value

    def to_record(self, run_id: str, node_id: str) -> AttemptRecord:
        return AttemptRecord(
            run_id=run_id, node_id=node_id, attempt_number=self.attempt_number,
            started_at=self.started_at, ended_at=self.ended_at, self_report=self.self_report,
            verification_result=self.verification_result, final_status=self.final_status,
            attempt_id=self.attempt_id,
        )

    @classmethod
    def from_record(cls, r: AttemptRecord) -> "Attempt":
        return cls(
            attempt_number=r.attempt_number, started_at=r.started_at, ended_at=r.ended_at,
            self_report=r.self_report, verification_result=r.verification_result,
            final_status=r.final_status, attempt_id=r.attempt_id,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_number": self.attempt_number, "started_at": self.started_at,
            "ended_at": self.ended_at, "self_report": self.self_report,
            "verification_result": self.verification_result, "final_status": self.final_status,
        }


@dataclass
class Node:
    id: str
    role: Role
    task: str
    permission_tier: PermissionTier = PermissionTier.READ_ONLY
    requested_tier: PermissionTier | None = None
    checks: list[dict[str, Any]] = field(default_factory=list)
    expects_change: bool = True
    status: NodeStatus = NodeStatus.PENDING
    attempts: list[Attempt] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    branch_name: str | None = None
    position: int = 0
    retry_base: int = 0  # attempts recorded before the current retry window

    # --- state ---------------------------------------------------------
    def transition(self, new: NodeStatus) -> None:
        if new not in TRANSITIONS[self.status]:
            raise IllegalTransition(f"node {self.id}: {self.status.value} -> {new.value}")
        self.status = new

    def mark_running(self) -> None:
        self.transition(NodeStatus.RUNNING)

    def mark_verifying(self) -> None:
        self.transition(NodeStatus.VERIFYING)

    def can_run(self, deps_status: dict[str, NodeStatus]) -> bool:
        return self.status is NodeStatus.PENDING and all(
            deps_status.get(d) is NodeStatus.SUCCESS for d in self.dependencies
        )

    @property
    def retries_used(self) -> int:
        return len(self.attempts) - self.retry_base

    @property
    def next_attempt_number(self) -> int:
        return len(self.attempts) + 1

    def record_attempt(self, attempt: Attempt, retry_ceiling: int) -> NodeStatus:
        """Append ``attempt`` and transition based on its outcome and the retry ceiling.

        Returns the resulting status: SUCCESS, PENDING (retry), or AWAITING_APPROVAL
        (retries exhausted; the orchestrator must escalate).
        """
        self.attempts.append(attempt)
        if attempt.passed:
            self.transition(NodeStatus.SUCCESS)
            return self.status
        self.transition(NodeStatus.FAILED)
        if self.retries_used < retry_ceiling:
            self.transition(NodeStatus.PENDING)
        else:
            self.transition(NodeStatus.AWAITING_APPROVAL)
        return self.status

    def grant_more_retries(self) -> None:
        """Human approved another retry window after the ceiling was hit."""
        self.retry_base = len(self.attempts)
        self.transition(NodeStatus.PENDING)

    def reset_interrupted(self) -> None:
        """Called on resume: a node caught mid-flight goes back to PENDING."""
        if self.status in (NodeStatus.RUNNING, NodeStatus.VERIFYING):
            self.transition(NodeStatus.PENDING)

    # --- serialization -------------------------------------------------
    def to_spec(self) -> dict[str, Any]:
        """JSON form used in change-log payloads (no attempt history)."""
        return {
            "id": self.id,
            "role": {"name": self.role.name, "system_prompt": self.role.system_prompt},
            "task": self.task,
            "permission_tier": self.permission_tier.value,
            "requested_tier": self.requested_tier.value if self.requested_tier else None,
            "checks": list(self.checks),
            "expects_change": self.expects_change,
            "status": self.status.value,
            "dependencies": list(self.dependencies),
            "branch_name": self.branch_name,
            "position": self.position,
            "retry_base": self.retry_base,
        }

    @classmethod
    def from_spec(cls, spec: dict[str, Any]) -> "Node":
        role = spec.get("role") or {}
        req = spec.get("requested_tier")
        return cls(
            id=spec["id"],
            role=Role(role.get("name", "worker"), role.get("system_prompt", "")),
            task=spec.get("task", ""),
            permission_tier=PermissionTier(spec.get("permission_tier", "read_only")),
            requested_tier=PermissionTier(req) if req else None,
            checks=list(spec.get("checks", [])),
            expects_change=bool(spec.get("expects_change", True)),
            status=NodeStatus(spec.get("status", "pending")),
            dependencies=list(spec.get("dependencies", [])),
            branch_name=spec.get("branch_name"),
            position=int(spec.get("position", 0)),
            retry_base=int(spec.get("retry_base", 0)),
        )

    def to_record(self, run_id: str) -> NodeRecord:
        return NodeRecord(
            node_id=self.id, run_id=run_id, role_name=self.role.name,
            role_prompt=self.role.system_prompt, task=self.task,
            permission_tier=self.permission_tier.value,
            requested_tier=self.requested_tier.value if self.requested_tier else None,
            status=self.status.value, dependency_ids=list(self.dependencies),
            branch_name=self.branch_name, checks=list(self.checks),
            expects_change=self.expects_change, position=self.position,
            retry_base=self.retry_base,
        )

    @classmethod
    def from_record(cls, r: NodeRecord, attempts: list[AttemptRecord] = ()) -> "Node":
        return cls(
            id=r.node_id, role=Role(r.role_name, r.role_prompt), task=r.task,
            permission_tier=PermissionTier(r.permission_tier),
            requested_tier=PermissionTier(r.requested_tier) if r.requested_tier else None,
            checks=list(r.checks), expects_change=r.expects_change,
            status=NodeStatus(r.status), dependencies=list(r.dependency_ids),
            branch_name=r.branch_name, position=r.position, retry_base=r.retry_base,
            attempts=[Attempt.from_record(a) for a in attempts],
        )
