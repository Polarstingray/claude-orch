"""ApprovalGate: the single choke point for every human-in-the-loop decision.

Graph changes, permission escalations, retry-ceiling halts, budget-ceiling halts
and unresolvable merge conflicts all become ApprovalRequests that pass through
here. Decisions can arrive in-process (TUI keypress) or out-of-process (the
``claude-orch approve`` command writing to the shared SQLite store); ``wait``
handles both.
"""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from ..events import ApprovalRequested, ApprovalResolved, Event, EventBus
from ..persistence import ApprovalRecord, StateStore, utcnow
from ..planning.changes import AddNodeChange, ChangePermissionChange, GraphChange
from ..planning.graph import Graph
from ..types import ApprovalKind, ApprovalStatus, ChangeType, Decision, new_id


class ApprovalPolicy(ABC):
    """Strategy deciding whether a given change type may be applied unattended."""

    @abstractmethod
    def decide(self, change_type: ChangeType) -> Decision: ...


class AutoApplyPolicy(ApprovalPolicy):
    def decide(self, change_type: ChangeType) -> Decision:
        return Decision.AUTO_APPLY


class RequireApprovalPolicy(ApprovalPolicy):
    def decide(self, change_type: ChangeType) -> Decision:
        return Decision.REQUIRE_APPROVAL


def policy_for(decision: Decision) -> ApprovalPolicy:
    return AutoApplyPolicy() if decision is Decision.AUTO_APPLY else RequireApprovalPolicy()


@dataclass
class ApprovalRequest:
    run_id: str
    kind: ApprovalKind
    title: str
    payload: dict[str, Any] = field(default_factory=dict)
    approval_id: str = field(default_factory=lambda: new_id("ap-"))
    status: ApprovalStatus = ApprovalStatus.PENDING
    created_at: str = field(default_factory=utcnow)
    resolved_at: str | None = None

    @property
    def approved(self) -> bool:
        return self.status is ApprovalStatus.APPROVED

    @property
    def resolved(self) -> bool:
        return self.status is not ApprovalStatus.PENDING

    def to_record(self) -> ApprovalRecord:
        return ApprovalRecord(
            approval_id=self.approval_id, run_id=self.run_id, kind=self.kind.value,
            payload=self.payload, status=self.status.value, title=self.title,
            created_at=self.created_at, resolved_at=self.resolved_at,
        )

    @classmethod
    def from_record(cls, r: ApprovalRecord) -> "ApprovalRequest":
        return cls(
            run_id=r.run_id, kind=ApprovalKind(r.kind), title=r.title, payload=r.payload,
            approval_id=r.approval_id, status=ApprovalStatus(r.status),
            created_at=r.created_at, resolved_at=r.resolved_at,
        )


class ApprovalCancelled(RuntimeError):
    pass


class ApprovalGate:
    def __init__(
        self, store: StateStore, bus: EventBus, policy_table: dict[ChangeType, Decision]
    ) -> None:
        self.store = store
        self.bus = bus
        self.policy_table: dict[ChangeType, ApprovalPolicy] = {
            ct: policy_for(policy_table.get(ct, Decision.REQUIRE_APPROVAL)) for ct in ChangeType
        }
        self._cond = threading.Condition()
        self._announced: set[str] = set()  # resolutions already published locally
        bus.subscribe(self._on_event, ApprovalResolved)

    # --- policy --------------------------------------------------------
    def evaluate(self, change: GraphChange, graph: Graph | None = None) -> Decision:
        """Per-change-type policy, with two non-overridable security rules:

        * a ChangePermissionChange that raises a tier is an escalation and
          always needs approval;
        * an AddNodeChange that brings custom check commands (which the
          orchestrator itself executes) always needs approval.
        """
        if isinstance(change, ChangePermissionChange) and (graph is None or change.is_escalation(graph)):
            return Decision.REQUIRE_APPROVAL
        if isinstance(change, AddNodeChange) and change.payload["node"].get("checks"):
            return Decision.REQUIRE_APPROVAL
        return self.policy_table[change.change_type].decide(change.change_type)

    # --- requests ------------------------------------------------------
    def submit_for_approval(self, request: ApprovalRequest) -> ApprovalRequest:
        """Persist first, then publish (TUI + notifications pick it up)."""
        self.store.save_approval(request.to_record())
        return self.announce_pending(request)

    def announce_pending(self, request: ApprovalRequest) -> ApprovalRequest:
        """Publish ApprovalRequested for an already-persisted request.

        Used on resume: observers in this process (TUI, console, notifications)
        only learn about approvals from this event, so a request carried over
        from an earlier process must be announced again or nobody can answer it.
        """
        self.bus.publish(ApprovalRequested(
            request.run_id, approval_id=request.approval_id, kind=request.kind.value,
            title=request.title, payload=request.payload,
        ))
        return request

    def on_user_decision(self, approval_id: str, approved: bool) -> ApprovalRequest:
        status = ApprovalStatus.APPROVED if approved else ApprovalStatus.DENIED
        rec = self.store.resolve_approval(approval_id, status.value)
        self.bus.publish(ApprovalResolved(rec.run_id, approval_id=approval_id, approved=approved))
        return ApprovalRequest.from_record(rec)

    def get(self, approval_id: str) -> ApprovalRequest:
        return ApprovalRequest.from_record(self.store.get_approval(approval_id))

    def pending(self, run_id: str) -> list[ApprovalRequest]:
        return [ApprovalRequest.from_record(r) for r in self.store.list_pending_approvals(run_id)]

    def _on_event(self, event: Event) -> None:
        with self._cond:
            if isinstance(event, ApprovalResolved):
                self._announced.add(event.approval_id)
            self._cond.notify_all()

    def wait(
        self, approval_id: str, poll_interval_s: float = 2.0,
        cancel: threading.Event | None = None, timeout_s: float | None = None,
    ) -> ApprovalRequest:
        """Block until the request is resolved (in- or out-of-process).

        An out-of-process resolution is detected by polling the store, and is
        re-published locally as ApprovalResolved so observers stay in sync.
        """
        waited = 0.0
        while True:
            req = self.get(approval_id)
            if req.resolved:
                return self._announce(req)
            if cancel is not None and cancel.is_set():
                raise ApprovalCancelled(approval_id)
            if timeout_s is not None and waited >= timeout_s:
                return req
            with self._cond:
                self._cond.wait(poll_interval_s)
            waited += poll_interval_s

    def _announce(self, req: ApprovalRequest) -> ApprovalRequest:
        """Publish ApprovalResolved for a resolution not yet announced in this process
        (i.e. made by another process, possibly before ``wait`` first looked)."""
        with self._cond:
            announced = req.approval_id in self._announced
        if not announced:
            self.bus.publish(ApprovalResolved(req.run_id, approval_id=req.approval_id,
                                              approved=req.approved))
        return req
