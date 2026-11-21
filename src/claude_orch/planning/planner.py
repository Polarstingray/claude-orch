"""PlannerSession: a READ_ONLY session that produces graph structure.

``propose_initial_graph`` turns the user's task into Nodes; ``propose_changes``
turns a replanning trigger into GraphChange commands. A malformed planner
response is raised as PlannerError so the orchestrator can route it through the
normal retry/escalation path.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from ..execution.session import RESULT_SCHEMA, SessionContext, SessionResult, SessionRunner
from ..types import PermissionTier
from .changes import (
    AddNodeChange,
    ChangeEdgeChange,
    ChangePermissionChange,
    ChangeRoleChange,
    GraphChange,
    RemoveNodeChange,
)
from .graph import Graph, GraphError
from .node import Node, Role


class PlannerError(RuntimeError):
    def __init__(self, message: str, result: SessionResult | None = None) -> None:
        super().__init__(message)
        self.result = result


_CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["command"]},
        "command": {"type": "string"},
        "description": {"type": "string"},
    },
    "required": ["kind", "command"],
}

_NODE_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "role": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "system_prompt": {"type": "string"}},
            "required": ["name", "system_prompt"],
        },
        "task": {"type": "string"},
        "depends_on": {"type": "array", "items": {"type": "string"}},
        "permission_tier": {"type": "string", "enum": [t.value for t in PermissionTier]},
        "expects_change": {"type": "boolean"},
        "checks": {"type": "array", "items": _CHECK_SCHEMA},
    },
    "required": ["id", "role", "task", "depends_on", "permission_tier"],
}

_CHANGE_SCHEMA = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": [
            "add_node", "remove_node", "change_edge", "change_role", "change_permission"]},
        "node": _NODE_SCHEMA,
        "dependents": {"type": "array", "items": {"type": "string"}},
        "node_id": {"type": "string"},
        "op": {"type": "string", "enum": ["add", "remove"]},
        "from_id": {"type": "string"},
        "to_id": {"type": "string"},
        "role": _NODE_SCHEMA["properties"]["role"],
        "task": {"type": "string"},
        "tier": {"type": "string", "enum": [t.value for t in PermissionTier]},
        "reason": {"type": "string"},
    },
    "required": ["type"],
}


def _planner_schema(report: dict[str, Any]) -> dict[str, Any]:
    schema = json.loads(json.dumps(RESULT_SCHEMA))
    schema["properties"]["self_report"] = report
    return schema


INITIAL_SCHEMA = _planner_schema({
    "type": "object",
    "properties": {"nodes": {"type": "array", "items": _NODE_SCHEMA}},
    "required": ["nodes"],
})

REPLAN_SCHEMA = _planner_schema({
    "type": "object",
    "properties": {"changes": {"type": "array", "items": _CHANGE_SCHEMA}},
    "required": ["changes"],
})

PLANNER_ROLE = """\
You are the planner for claude-orch, a tool that executes a task as a directed
acyclic graph of headless Claude Code sessions run strictly one at a time. You
only read and reason about the repository; you never edit it."""

INITIAL_INSTRUCTIONS = """\
Decompose the task below into a small graph of sub-task nodes (prefer 1-{max_nodes}
nodes and never more than {max_nodes}; a trivial task may be a single node). If the
task refers to files in the repository (e.g. a design document or spec), read them
and mention them in the tasks of the nodes that need them. For each node give:
- "id": short kebab-case unique id
- "role": {{"name", "system_prompt"}} — an ad hoc role you invent for this node
- "task": precise, self-contained instructions (the node sees only this task plus
  summaries of its dependencies' results)
- "depends_on": ids of nodes that must finish first (no cycles)
- "permission_tier": the minimum needed — "read_only" (analysis/review),
  "write" (edits files), or "shell" (must run commands such as tests or builds)
- "expects_change": true if the node should modify files in the repo
- "checks": optional independent verification commands run in the node's worktree
  afterwards, e.g. {{"kind": "command", "command": "python -m pytest tests/foo"}}

Respond with status "success", a one-paragraph summary of the plan, an empty
artifact_paths list, and self_report = {{"nodes": [...]}}.

## Task
{task}
"""

REPLAN_INSTRUCTIONS = """\
A replanning checkpoint was triggered while executing a task graph. Propose the
minimal set of structural changes needed to make progress. Allowed change types:
- {{"type": "add_node", "node": <node>, "dependents": [existing ids that should wait for it]}}
- {{"type": "remove_node", "node_id": ..., "reason": ...}}
- {{"type": "change_edge", "op": "add"|"remove", "from_id": ..., "to_id": ...}}
- {{"type": "change_role", "node_id": ..., "role": {{"name", "system_prompt"}}, "task": optional new task}}
- {{"type": "change_permission", "node_id": ..., "tier": "read_only"|"write"|"shell"}}
Nodes use the same shape as initial planning (id, role, task, depends_on,
permission_tier, expects_change, checks). Do not modify nodes that already
succeeded. If no change is warranted return an empty list.

Respond with status "success", a summary explaining the changes, an empty
artifact_paths list, and self_report = {{"changes": [...]}}.

## Overall task
{task}

## Trigger
{trigger}

## Current graph
{graph}
"""


@dataclass
class ReplanTrigger:
    reason: str
    node_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> str:
        s = self.reason
        if self.node_id:
            s += f" (node `{self.node_id}`)"
        if self.detail:
            s += "\n" + json.dumps(self.detail, indent=2, default=str)[:4000]
        return s


_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def _clean_id(raw: str) -> str:
    cleaned = _ID_RE.sub("-", str(raw).strip()).strip("-")
    if not cleaned:
        raise PlannerError(f"invalid node id: {raw!r}")
    return cleaned[:64]


def node_from_plan(spec: dict[str, Any], position: int = 0) -> Node:
    """Build a Node from a planner node spec.

    The planner's tier is recorded only as ``requested_tier``; every node starts
    at READ_ONLY and is raised only through an approved escalation.
    """
    try:
        role = spec["role"]
        tier = PermissionTier(spec.get("permission_tier", "read_only"))
        checks = []
        for c in spec.get("checks") or []:
            if isinstance(c, dict) and c.get("command"):
                checks.append({"kind": "command", "command": str(c["command"]),
                               "description": str(c.get("description", ""))})
        return Node(
            id=_clean_id(spec["id"]),
            role=Role(str(role["name"]), str(role.get("system_prompt", ""))),
            task=str(spec["task"]),
            permission_tier=PermissionTier.READ_ONLY,
            requested_tier=tier if tier > PermissionTier.READ_ONLY else None,
            checks=checks,
            expects_change=bool(spec.get("expects_change", tier > PermissionTier.READ_ONLY)),
            dependencies=[_clean_id(d) for d in spec.get("depends_on") or []],
            position=position,
        )
    except (KeyError, TypeError, ValueError) as e:
        raise PlannerError(f"malformed node spec {spec!r}: {e}") from e


def change_from_plan(spec: dict[str, Any]) -> GraphChange:
    try:
        t = spec["type"]
        if t == "add_node":
            node = node_from_plan(spec["node"])
            return AddNodeChange.of(node, [_clean_id(d) for d in spec.get("dependents") or []])
        if t == "remove_node":
            return RemoveNodeChange.of(_clean_id(spec["node_id"]), str(spec.get("reason", "")))
        if t == "change_edge":
            return ChangeEdgeChange.of(spec["op"], _clean_id(spec["from_id"]), _clean_id(spec["to_id"]))
        if t == "change_role":
            r = spec["role"]
            return ChangeRoleChange.of(
                _clean_id(spec["node_id"]), Role(str(r["name"]), str(r.get("system_prompt", ""))),
                task=spec.get("task"),
            )
        if t == "change_permission":
            return ChangePermissionChange.of(_clean_id(spec["node_id"]), PermissionTier(spec["tier"]))
    except (KeyError, TypeError, ValueError) as e:
        raise PlannerError(f"malformed change spec {spec!r}: {e}") from e
    raise PlannerError(f"unknown change type: {spec.get('type')!r}")


def describe_graph(graph: Graph) -> str:
    rows = []
    for n in graph.topological_order():
        rows.append({
            "id": n.id, "role": n.role.name, "status": n.status.value,
            "depends_on": n.dependencies, "permission_tier": n.permission_tier.value,
            "task": n.task[:300], "attempts": len(n.attempts),
        })
    return json.dumps(rows, indent=2)


DEFAULT_MAX_NODES = 8


class PlannerSession(SessionRunner):
    last_result: SessionResult | None = None
    max_nodes: int = DEFAULT_MAX_NODES

    def effective_tier(self, context: SessionContext) -> PermissionTier:
        return PermissionTier.READ_ONLY  # planners never edit

    def system_prompt(self, context: SessionContext) -> str | None:
        return PLANNER_ROLE

    def build_command(self, context: SessionContext) -> str:
        mode = context.extra.get("mode", "initial")
        if mode == "initial":
            max_nodes = int(context.extra.get("max_nodes") or self.max_nodes)
            return INITIAL_INSTRUCTIONS.format(task=context.task, max_nodes=max_nodes)
        return REPLAN_INSTRUCTIONS.format(
            task=context.task, trigger=context.extra.get("trigger", ""),
            graph=context.extra.get("graph", "[]"),
        )

    def _run_mode(self, context: SessionContext, mode: str) -> SessionResult:
        context.extra["mode"] = mode
        self.output_schema = INITIAL_SCHEMA if mode == "initial" else REPLAN_SCHEMA
        result = self.run(context)
        self.last_result = result
        if not result.succeeded:
            raise PlannerError(
                f"planner session {result.status}: {result.error or result.summary}", result)
        return result

    def propose_initial_graph(self, context: SessionContext) -> list[Node]:
        result = self._run_mode(context, "initial")
        specs = result.self_report.get("nodes")
        if not isinstance(specs, list) or not specs:
            raise PlannerError("planner returned no nodes", result)
        nodes = [node_from_plan(s, i) for i, s in enumerate(specs)]
        try:
            Graph.from_nodes(nodes)
        except GraphError as e:
            raise PlannerError(f"planner produced an invalid graph: {e}", result) from e
        return nodes

    def propose_changes(
        self, context: SessionContext, trigger: ReplanTrigger, graph: Graph
    ) -> list[GraphChange]:
        context.extra["trigger"] = trigger.describe()
        context.extra["graph"] = describe_graph(graph)
        result = self._run_mode(context, "replan")
        specs = result.self_report.get("changes")
        if not isinstance(specs, list):
            raise PlannerError("planner returned no change list", result)
        return [change_from_plan(s) for s in specs]
