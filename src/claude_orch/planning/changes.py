"""GraphChange commands: every structural graph mutation, with apply/revert/log.

Each change stores whatever it needs to revert in its own payload, so a change
loaded back from the ``graph_changes`` table after a restart can still be
reverted.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, ClassVar

from ..persistence.records import ChangeRecord, utcnow
from ..types import ChangeDecision, ChangeType, NodeStatus, PermissionTier, new_id
from .graph import Graph, GraphError
from .node import Node, Role


class GraphChange(ABC):
    change_type: ClassVar[ChangeType]

    def __init__(self, payload: dict[str, Any], change_id: str | None = None) -> None:
        self.change_id = change_id or new_id("chg-")
        self.payload = payload
        self.decision: ChangeDecision = ChangeDecision.PENDING
        self.applied_at: str | None = None
        self.reverted_at: str | None = None

    @abstractmethod
    def apply(self, graph: Graph) -> None: ...

    @abstractmethod
    def revert(self, graph: Graph) -> None: ...

    @abstractmethod
    def describe(self) -> str: ...

    @property
    def target_node_id(self) -> str | None:
        return self.payload.get("node_id")

    def to_log_entry(self) -> dict[str, Any]:
        return {
            "change_id": self.change_id,
            "change_type": self.change_type.value,
            "payload": self.payload,
            "decision": self.decision.value,
            "applied_at": self.applied_at,
            "reverted_at": self.reverted_at,
        }

    def to_record(self, run_id: str) -> ChangeRecord:
        return ChangeRecord(
            change_id=self.change_id, run_id=run_id, change_type=self.change_type.value,
            payload=self.payload, decision=self.decision.value,
            applied_at=self.applied_at, reverted_at=self.reverted_at,
        )

    def _mark_applied(self) -> None:
        self.applied_at = utcnow()
        self.reverted_at = None

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.describe()}>"


class AddNodeChange(GraphChange):
    """payload: {"node": <node spec>, "dependents": [ids that should now depend on it]}"""

    change_type = ChangeType.ADD_NODE

    @classmethod
    def of(cls, node: Node, dependents: list[str] | None = None) -> "AddNodeChange":
        return cls({"node_id": node.id, "node": node.to_spec(), "dependents": dependents or []})

    def apply(self, graph: Graph) -> None:
        node = Node.from_spec(self.payload["node"])
        node.status = NodeStatus.PENDING
        if node.position == 0 and len(graph):
            node.position = graph.max_position() + 1
        graph.add_node(node)
        added: list[str] = []
        try:
            for dep in self.payload.get("dependents", []):
                graph.add_edge(node.id, dep)
                added.append(dep)
        except GraphError:
            for dep in added:
                graph.remove_edge(node.id, dep)
            graph.remove_node(node.id)
            raise
        self._mark_applied()

    def revert(self, graph: Graph) -> None:
        graph.remove_node(self.payload["node_id"])
        self.reverted_at = utcnow()

    def describe(self) -> str:
        return f"add node {self.payload['node_id']}"


class RemoveNodeChange(GraphChange):
    """payload: {"node_id"}; on apply records "snapshot" + "dependents" for revert."""

    change_type = ChangeType.REMOVE_NODE

    @classmethod
    def of(cls, node_id: str, reason: str = "") -> "RemoveNodeChange":
        return cls({"node_id": node_id, "reason": reason})

    def apply(self, graph: Graph) -> None:
        nid = self.payload["node_id"]
        dependents = graph.dependents(nid)
        node = graph.remove_node(nid)
        self.payload["snapshot"] = node.to_spec()
        self.payload["dependents"] = dependents
        self._mark_applied()

    def revert(self, graph: Graph) -> None:
        snap = self.payload.get("snapshot")
        if snap is None:
            raise GraphError("cannot revert a removal that was never applied")
        graph.add_node(Node.from_spec(snap))
        for dep in self.payload.get("dependents", []):
            if dep in graph:
                graph.add_edge(snap["id"], dep)
        self.reverted_at = utcnow()

    def describe(self) -> str:
        return f"remove node {self.payload['node_id']}"


class ChangeEdgeChange(GraphChange):
    """payload: {"op": "add"|"remove", "from_id", "to_id"}"""

    change_type = ChangeType.CHANGE_EDGE

    @classmethod
    def of(cls, op: str, from_id: str, to_id: str) -> "ChangeEdgeChange":
        if op not in ("add", "remove"):
            raise ValueError("op must be 'add' or 'remove'")
        return cls({"op": op, "from_id": from_id, "to_id": to_id, "node_id": to_id})

    def _do(self, graph: Graph, op: str) -> None:
        f, t = self.payload["from_id"], self.payload["to_id"]
        (graph.add_edge if op == "add" else graph.remove_edge)(f, t)

    def apply(self, graph: Graph) -> None:
        self._do(graph, self.payload["op"])
        self._mark_applied()

    def revert(self, graph: Graph) -> None:
        self._do(graph, "remove" if self.payload["op"] == "add" else "add")
        self.reverted_at = utcnow()

    def describe(self) -> str:
        p = self.payload
        return f"{p['op']} edge {p['from_id']} -> {p['to_id']}"


class ChangeRoleChange(GraphChange):
    """payload: {"node_id", "role": {name, system_prompt}, "task"?}; records "previous"."""

    change_type = ChangeType.CHANGE_ROLE

    @classmethod
    def of(cls, node_id: str, role: Role, task: str | None = None) -> "ChangeRoleChange":
        p: dict[str, Any] = {
            "node_id": node_id,
            "role": {"name": role.name, "system_prompt": role.system_prompt},
        }
        if task is not None:
            p["task"] = task
        return cls(p)

    def apply(self, graph: Graph) -> None:
        node = graph.get(self.payload["node_id"])
        self.payload["previous"] = {
            "role": {"name": node.role.name, "system_prompt": node.role.system_prompt},
            "task": node.task,
        }
        r = self.payload["role"]
        node.role = Role(r["name"], r["system_prompt"])
        if "task" in self.payload:
            node.task = self.payload["task"]
        self._mark_applied()

    def revert(self, graph: Graph) -> None:
        node = graph.get(self.payload["node_id"])
        prev = self.payload["previous"]
        node.role = Role(prev["role"]["name"], prev["role"]["system_prompt"])
        node.task = prev["task"]
        self.reverted_at = utcnow()

    def describe(self) -> str:
        return f"change role of {self.payload['node_id']} to {self.payload['role']['name']}"


class ChangePermissionChange(GraphChange):
    """payload: {"node_id", "tier"}; records "previous".

    Raising a tier through this change is security-relevant; the ApprovalGate
    always requires approval for an increase regardless of configured policy.
    """

    change_type = ChangeType.CHANGE_PERMISSION

    @classmethod
    def of(cls, node_id: str, tier: PermissionTier) -> "ChangePermissionChange":
        return cls({"node_id": node_id, "tier": tier.value})

    @property
    def tier(self) -> PermissionTier:
        return PermissionTier(self.payload["tier"])

    def is_escalation(self, graph: Graph) -> bool:
        nid = self.payload["node_id"]
        return nid not in graph or self.tier > graph.get(nid).permission_tier

    def apply(self, graph: Graph) -> None:
        node = graph.get(self.payload["node_id"])
        self.payload["previous"] = node.permission_tier.value
        node.permission_tier = self.tier
        self._mark_applied()

    def revert(self, graph: Graph) -> None:
        node = graph.get(self.payload["node_id"])
        node.permission_tier = PermissionTier(self.payload["previous"])
        self.reverted_at = utcnow()

    def describe(self) -> str:
        return f"set permission of {self.payload['node_id']} to {self.payload['tier']}"


CHANGE_CLASSES: dict[ChangeType, type[GraphChange]] = {
    c.change_type: c
    for c in (AddNodeChange, RemoveNodeChange, ChangeEdgeChange, ChangeRoleChange, ChangePermissionChange)
}


def change_from_log_entry(entry: dict[str, Any]) -> GraphChange:
    cls = CHANGE_CLASSES[ChangeType(entry["change_type"])]
    ch = cls(dict(entry["payload"]), change_id=entry.get("change_id"))
    ch.decision = ChangeDecision(entry.get("decision", "pending"))
    ch.applied_at = entry.get("applied_at")
    ch.reverted_at = entry.get("reverted_at")
    return ch


def change_from_record(rec: ChangeRecord) -> GraphChange:
    return change_from_log_entry({
        "change_id": rec.change_id, "change_type": rec.change_type, "payload": rec.payload,
        "decision": rec.decision, "applied_at": rec.applied_at, "reverted_at": rec.reverted_at,
    })
