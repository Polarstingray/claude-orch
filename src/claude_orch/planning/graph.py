"""Graph: the run's DAG of nodes. Mutated only through logged GraphChange commands."""

from __future__ import annotations

from typing import TYPE_CHECKING, Iterable

from ..persistence.records import RunState
from ..types import NodeStatus
from .node import Edge, Node

if TYPE_CHECKING:
    from .changelog import ChangeLog
    from .changes import GraphChange


class GraphError(ValueError):
    pass


class Graph:
    def __init__(self) -> None:
        from .changelog import ChangeLog

        self.nodes: dict[str, Node] = {}
        self.change_log: ChangeLog = ChangeLog()

    # --- queries -------------------------------------------------------
    @property
    def edges(self) -> list[Edge]:
        return [Edge(d, n.id) for n in self.nodes.values() for d in n.dependencies]

    def dependents(self, node_id: str) -> list[str]:
        return [n.id for n in self.nodes.values() if node_id in n.dependencies]

    def get(self, node_id: str) -> Node:
        try:
            return self.nodes[node_id]
        except KeyError:
            raise GraphError(f"no such node: {node_id}") from None

    def __contains__(self, node_id: str) -> bool:
        return node_id in self.nodes

    def __len__(self) -> int:
        return len(self.nodes)

    def topological_order(self) -> list[Node]:
        """Kahn's algorithm, ties broken by (position, id) for determinism."""
        indeg = {nid: 0 for nid in self.nodes}
        for n in self.nodes.values():
            for d in n.dependencies:
                if d in self.nodes:
                    indeg[n.id] += 1
        key = lambda nid: (self.nodes[nid].position, nid)  # noqa: E731
        ready = sorted((nid for nid, k in indeg.items() if k == 0), key=key)
        order: list[Node] = []
        while ready:
            nid = ready.pop(0)
            order.append(self.nodes[nid])
            for dep in self.dependents(nid):
                indeg[dep] -= 1
                if indeg[dep] == 0:
                    ready.append(dep)
                    ready.sort(key=key)
        if len(order) != len(self.nodes):
            raise GraphError("graph contains a cycle")
        return order

    def topological_next(self) -> Node | None:
        """The single next runnable node (strictly sequential execution), or None."""
        statuses = {nid: n.status for nid, n in self.nodes.items()}
        for node in self.topological_order():
            if node.can_run(statuses):
                return node
        return None

    def is_complete(self) -> bool:
        return all(n.status.terminal for n in self.nodes.values())

    def blocked_nodes(self) -> list[Node]:
        return [n for n in self.nodes.values() if n.status is NodeStatus.AWAITING_APPROVAL]

    def max_position(self) -> int:
        return max((n.position for n in self.nodes.values()), default=-1)

    # --- low-level mutation (used by GraphChange.apply/revert) ------------
    def _check_acyclic(self) -> None:
        self.topological_order()

    def add_node(self, node: Node) -> None:
        if node.id in self.nodes:
            raise GraphError(f"duplicate node id: {node.id}")
        missing = [d for d in node.dependencies if d not in self.nodes]
        if missing:
            raise GraphError(f"node {node.id} depends on unknown nodes: {missing}")
        self.nodes[node.id] = node
        try:
            self._check_acyclic()
        except GraphError:
            del self.nodes[node.id]
            raise

    def remove_node(self, node_id: str) -> Node:
        node = self.get(node_id)
        if node.status is NodeStatus.RUNNING:
            raise GraphError(f"cannot remove running node {node_id}")
        for dep in self.dependents(node_id):
            self.nodes[dep].dependencies.remove(node_id)
        return self.nodes.pop(node_id)

    def add_edge(self, from_id: str, to_id: str) -> None:
        self.get(from_id)
        target = self.get(to_id)
        if from_id in target.dependencies:
            return
        target.dependencies.append(from_id)
        try:
            self._check_acyclic()
        except GraphError:
            target.dependencies.remove(from_id)
            raise

    def remove_edge(self, from_id: str, to_id: str) -> None:
        target = self.get(to_id)
        if from_id not in target.dependencies:
            raise GraphError(f"no edge {from_id} -> {to_id}")
        target.dependencies.remove(from_id)

    # --- commands ------------------------------------------------------
    def apply_change(self, change: "GraphChange") -> None:
        """Apply a change that has already cleared the ApprovalGate, and log it."""
        change.apply(self)
        self.change_log.append(change)

    # --- construction --------------------------------------------------
    @classmethod
    def from_nodes(cls, nodes: Iterable[Node]) -> "Graph":
        """Build a graph from nodes in any order (dependencies resolved after insert)."""
        g = cls()
        pending = list(nodes)
        for n in pending:
            if n.id in g.nodes:
                raise GraphError(f"duplicate node id: {n.id}")
            g.nodes[n.id] = n
        for n in pending:
            missing = [d for d in n.dependencies if d not in g.nodes]
            if missing:
                raise GraphError(f"node {n.id} depends on unknown nodes: {missing}")
        g._check_acyclic()
        return g

    @classmethod
    def rehydrate(cls, state: RunState) -> "Graph":
        from .changes import change_from_record

        by_node: dict[str, list] = {}
        for a in state.attempts:
            by_node.setdefault(a.node_id, []).append(a)
        g = cls.from_nodes(Node.from_record(r, by_node.get(r.node_id, [])) for r in state.nodes)
        for rec in state.changes:
            if rec.applied_at and not rec.reverted_at:
                g.change_log.load(change_from_record(rec))
        return g
