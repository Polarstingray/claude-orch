"""Shared enums and identifier helpers used across every subsystem."""

from __future__ import annotations

import uuid
from enum import Enum

NodeId = str
RunId = str
ApprovalId = str


def new_id(prefix: str = "") -> str:
    short = uuid.uuid4().hex[:10]
    return f"{prefix}{short}" if prefix else short


class RunStatus(str, Enum):
    PLANNING = "planning"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    PAUSED = "paused"
    HALTED = "halted"
    COMPLETED = "completed"


class NodeStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    VERIFYING = "verifying"
    SUCCESS = "success"
    FAILED = "failed"
    AWAITING_APPROVAL = "awaiting_approval"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in (NodeStatus.SUCCESS, NodeStatus.CANCELLED)


class PermissionTier(str, Enum):
    """Ordered from least to most privileged."""

    READ_ONLY = "read_only"
    WRITE = "write"
    SHELL = "shell"

    @property
    def rank(self) -> int:
        return _TIER_ORDER.index(self)

    def __lt__(self, other: object) -> bool:  # type: ignore[override]
        if not isinstance(other, PermissionTier):
            return NotImplemented
        return self.rank < other.rank

    def __le__(self, other: object) -> bool:  # type: ignore[override]
        if not isinstance(other, PermissionTier):
            return NotImplemented
        return self.rank <= other.rank

    def __gt__(self, other: object) -> bool:  # type: ignore[override]
        if not isinstance(other, PermissionTier):
            return NotImplemented
        return self.rank > other.rank

    def __ge__(self, other: object) -> bool:  # type: ignore[override]
        if not isinstance(other, PermissionTier):
            return NotImplemented
        return self.rank >= other.rank


_TIER_ORDER = [PermissionTier.READ_ONLY, PermissionTier.WRITE, PermissionTier.SHELL]


class ChangeType(str, Enum):
    ADD_NODE = "add_node"
    REMOVE_NODE = "remove_node"
    CHANGE_EDGE = "change_edge"
    CHANGE_ROLE = "change_role"
    CHANGE_PERMISSION = "change_permission"


class ApprovalKind(str, Enum):
    REPLAN = "replan"
    ESCALATION = "escalation"
    RETRY_CEILING = "retry_ceiling"
    BUDGET_CEILING = "budget_ceiling"
    MERGE_CONFLICT = "merge_conflict"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"


class Decision(str, Enum):
    AUTO_APPLY = "auto_apply"
    REQUIRE_APPROVAL = "require_approval"


class ChangeDecision(str, Enum):
    """How a logged graph change came to be applied (graph_changes.decision)."""

    AUTO_APPLIED = "auto_applied"
    APPROVED = "approved"
    DENIED = "denied"
    PENDING = "pending"
