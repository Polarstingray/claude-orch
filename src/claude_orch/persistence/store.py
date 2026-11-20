"""Abstract StateStore: the only interface permitted to touch persisted state."""

from __future__ import annotations

from abc import ABC, abstractmethod

from .records import (
    ApprovalRecord,
    ArtifactRecord,
    AttemptRecord,
    ChangeRecord,
    CostEntry,
    NodeRecord,
    RunRecord,
    RunState,
)


class RunNotFound(KeyError):
    pass


class StateStore(ABC):
    # --- runs -----------------------------------------------------------
    @abstractmethod
    def create_run(self, run: RunRecord) -> None: ...

    @abstractmethod
    def update_run(self, run: RunRecord) -> None: ...

    @abstractmethod
    def get_run(self, run_id: str) -> RunRecord: ...

    @abstractmethod
    def list_runs(self) -> list[RunRecord]: ...

    # --- graph snapshot -------------------------------------------------
    @abstractmethod
    def save_node(self, node: NodeRecord) -> None: ...

    @abstractmethod
    def delete_node(self, run_id: str, node_id: str) -> None: ...

    def save_run_state(self, run: RunRecord, nodes: list[NodeRecord]) -> None:
        """Persist the run row and full node snapshot atomically."""
        self.save_snapshot(run, nodes)

    @abstractmethod
    def save_snapshot(self, run: RunRecord, nodes: list[NodeRecord]) -> None: ...

    @abstractmethod
    def load_run_state(self, run_id: str) -> RunState: ...

    # --- attempts -------------------------------------------------------
    @abstractmethod
    def append_attempt(self, attempt: AttemptRecord) -> int: ...

    @abstractmethod
    def update_attempt(self, attempt: AttemptRecord) -> None: ...

    # --- change log -----------------------------------------------------
    @abstractmethod
    def append_change_log(self, change: ChangeRecord) -> None: ...

    @abstractmethod
    def update_change(self, change: ChangeRecord) -> None: ...

    # --- approvals ------------------------------------------------------
    @abstractmethod
    def save_approval(self, approval: ApprovalRecord) -> None: ...

    @abstractmethod
    def get_approval(self, approval_id: str) -> ApprovalRecord: ...

    @abstractmethod
    def list_approvals(self, run_id: str, status: str | None = None) -> list[ApprovalRecord]: ...

    def list_pending_approvals(self, run_id: str) -> list[ApprovalRecord]:
        return self.list_approvals(run_id, "pending")

    @abstractmethod
    def resolve_approval(self, approval_id: str, status: str) -> ApprovalRecord: ...

    # --- cost & artifacts ----------------------------------------------
    @abstractmethod
    def append_cost_entry(self, entry: CostEntry) -> None: ...

    @abstractmethod
    def add_artifact(self, artifact: ArtifactRecord) -> None: ...

    @abstractmethod
    def close(self) -> None: ...
