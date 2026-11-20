"""PermissionManager: least-privilege defaults and approval-gated escalation.

Every node starts at READ_ONLY. ``apply_granted_tier`` is the only code path
that raises a node's effective tier, and it refuses unless the backing
ApprovalRequest was approved by a human.
"""

from __future__ import annotations

from typing import Iterable

from ..planning.node import Node, Role
from ..types import ApprovalKind, PermissionTier
from .approval import ApprovalGate, ApprovalRequest


class PermissionError_(PermissionError):
    pass


class PermissionManager:
    def __init__(self, gate: ApprovalGate) -> None:
        self.gate = gate

    def default_tier_for(self, role: Role) -> PermissionTier:
        # Deliberately no role->tier table: roles are invented per task.
        return PermissionTier.READ_ONLY

    def request_escalation(
        self, run_id: str, node: Node, requested_tier: PermissionTier, reason: str = ""
    ) -> ApprovalRequest:
        """Escalation for a single node; always requires approval."""
        if requested_tier <= node.permission_tier:
            raise ValueError(f"{requested_tier.value} is not an escalation for node {node.id}")
        req = ApprovalRequest(
            run_id=run_id, kind=ApprovalKind.ESCALATION,
            title=f"Node {node.id} requests {requested_tier.value} access",
            payload={"grants": [self._grant(node, requested_tier, reason)]},
        )
        return self.gate.submit_for_approval(req)

    def request_batch_escalation(
        self, run_id: str, nodes: Iterable[Node], plan_summary: str = "",
        extra: dict | None = None,
    ) -> ApprovalRequest | None:
        """One approval for every node whose planned tier exceeds its current tier.

        Used right after initial planning. ``extra`` may carry information the
        human should see alongside (e.g. custom check commands).
        """
        grants = [
            self._grant(n, n.requested_tier, "planned tier")
            for n in nodes
            if n.requested_tier is not None and n.requested_tier > n.permission_tier
        ]
        if not grants and not (extra and extra.get("checks")):
            return None
        req = ApprovalRequest(
            run_id=run_id, kind=ApprovalKind.ESCALATION,
            title=f"Approve plan: {len(grants)} node(s) need elevated access",
            payload={"grants": grants, "plan_summary": plan_summary, **(extra or {})},
        )
        return self.gate.submit_for_approval(req)

    @staticmethod
    def _grant(node: Node, tier: PermissionTier, reason: str) -> dict:
        return {
            "node_id": node.id, "role": node.role.name, "from": node.permission_tier.value,
            "to": tier.value, "reason": reason, "task": node.task[:500],
        }

    def apply_granted_tier(self, node: Node, request: ApprovalRequest) -> bool:
        """Raise ``node``'s tier per an approved request. Returns True if changed."""
        fresh = self.gate.get(request.approval_id)  # never trust a caller-held copy
        if fresh.kind is not ApprovalKind.ESCALATION or not fresh.approved:
            raise PermissionError_(f"escalation {request.approval_id} is not approved")
        for g in fresh.payload.get("grants", []):
            if g["node_id"] == node.id:
                tier = PermissionTier(g["to"])
                if tier > node.permission_tier:
                    node.permission_tier = tier
                    if node.requested_tier is not None and node.requested_tier <= tier:
                        node.requested_tier = None
                    return True
        return False
