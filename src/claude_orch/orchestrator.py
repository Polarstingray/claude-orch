"""Orchestrator: the facade and run loop coordinating every subsystem.

Crash-safety rule: every state change that matters for resumability is
persisted to the StateStore *before* the orchestrator acts on its consequence.
Every human decision is an ApprovalRequest; once its effect has been applied
the request is marked ``handled`` so ``resume`` can finish any decision that was
resolved while the orchestrator was down without applying it twice.
"""

from __future__ import annotations

import logging
import queue
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .budget import BudgetTracker
from .config import Config
from .events import (
    PHASE_NODE,
    PHASE_PLANNING,
    EventBus,
    GraphUpdated,
    LogLine,
    NodeFailed,
    NodeStarted,
    NodeSucceeded,
    RunCompleted,
    RunHalted,
    RunStatusChanged,
    SessionOutput,
    VerificationMismatch,
    phase,
)
from .execution import ArtifactManager, ClaudeCli, SessionContext, WorkerSessionRunner
from .execution.context import build_dependency_summary
from .execution.session import SessionResult
from .git import ConflictResolverSessionRunner, GitError, GitManager
from .permissions import ApprovalCancelled, ApprovalGate, ApprovalRequest, PermissionManager
from .persistence import ArtifactRecord, RunRecord, SqliteStateStore, StateStore, utcnow
from .planning import Attempt, Graph, GraphChange, GraphError, Node, change_from_log_entry
from .planning.changes import AddNodeChange
from .planning.planner import PlannerError, PlannerSession, ReplanTrigger
from .prompt_files import referenced_repo_paths
from .types import (
    ApprovalKind,
    ChangeDecision,
    Decision,
    NodeStatus,
    PermissionTier,
    RunStatus,
    new_id,
)
from .verification import VerificationEngine, VerifyEnv

log = logging.getLogger(__name__)

PLANNER_KEY = "__planner__"


@dataclass
class HaltReason:
    kind: ApprovalKind
    title: str
    node_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)


class RunError(RuntimeError):
    pass


class Orchestrator:
    def __init__(
        self,
        config: Config,
        store: StateStore | None = None,
        bus: EventBus | None = None,
        cli: ClaudeCli | None = None,
    ) -> None:
        self.config = config
        self.store = store or SqliteStateStore(config.db_path)
        self.bus = bus or EventBus()
        self.cli = cli or ClaudeCli(config.claude_bin)
        self.gate = ApprovalGate(self.store, self.bus, config.approval_policy)
        self.permissions = PermissionManager(self.gate)
        self.verifier = VerificationEngine(bus=self.bus)
        timeout = config.session_timeout_s
        self.planner = PlannerSession(self.cli, config.model, timeout)
        self.planner.max_nodes = config.planning.max_nodes
        self.worker = WorkerSessionRunner(self.cli, config.model, timeout)
        self.resolver = ConflictResolverSessionRunner(self.cli, config.model, timeout)
        self.cancel = threading.Event()
        # follow-up messages from the user (any thread -> drained by the run loop)
        self._messages: queue.SimpleQueue[str] = queue.SimpleQueue()

        self.run: RunRecord | None = None
        self.graph: Graph = Graph()
        self.git: GitManager | None = None
        self.budget: BudgetTracker | None = None
        self.artifacts: ArtifactManager | None = None

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    @property
    def run_id(self) -> str:
        if self.run is None:
            raise RunError("no active run")
        return self.run.run_id

    @property
    def status(self) -> RunStatus:
        return RunStatus(self.run.status) if self.run else RunStatus.PLANNING

    def _log(self, message: str, level: str = "info") -> None:
        getattr(log, level if level in ("info", "warning", "error") else "info")(message)
        if self.run:
            self.bus.publish(LogLine(self.run.run_id, message=message, level=level))

    def _set_status(self, status: RunStatus) -> None:
        assert self.run is not None
        self.run.status = status.value
        self.store.update_run(self.run)
        self.bus.publish(RunStatusChanged(self.run.run_id, status=status.value))

    def _persist_graph(self) -> None:
        assert self.run is not None
        self.store.save_run_state(self.run, [n.to_record(self.run.run_id) for n in self.graph.nodes.values()])
        self.bus.publish(GraphUpdated(self.run.run_id))

    def _persist_node(self, node: Node) -> None:
        self.store.save_node(node.to_record(self.run_id))
        self.bus.publish(GraphUpdated(self.run_id))

    def _output_cb(self, node_id: str):
        run_id = self.run_id
        return lambda text: self.bus.publish(SessionOutput(run_id, node_id=node_id, text=text))

    def _record_cost(self, node_id: str | None, result: SessionResult | None) -> None:
        if result is not None and self.budget is not None and (result.cost_usd or result.tokens):
            self.budget.record_usage(node_id, result.tokens, result.cost_usd)

    def stop(self) -> None:
        """Ask the loop to stop at the next safe point (used by the TUI on quit)."""
        self.cancel.set()

    def send_message(self, text: str) -> bool:
        """Queue a follow-up message from the user. Safe to call from any thread.

        The message is not acted on here: the run loop drains the queue at its
        next safe point (between nodes, after any pending approval is settled)
        and turns each message into a replanning round with the text as context
        (``request_replan(..., user_message=text)``). Every proposed change then
        goes through the normal approval policy. Returns False for blank text.
        """
        text = text.strip()
        if not text:
            return False
        self._messages.put(text)
        return True

    def pending_messages(self) -> int:
        """Number of queued follow-up messages not yet handled (approximate)."""
        return self._messages.qsize()

    def _drain_messages(self) -> None:
        """Run loop only: replan once per queued user message, in arrival order."""
        while not self.cancel.is_set() and self.status is not RunStatus.HALTED:
            try:
                text = self._messages.get_nowait()
            except queue.Empty:
                return
            self._log(f"message from the user: {text}")
            self.request_replan(ReplanTrigger("message from the user"), user_message=text)

    def _init_subsystems(self, run: RunRecord) -> None:
        self.run = run
        self.git = GitManager(self.config.repo_path, run.run_id, self.config.state_dir, bus=self.bus)
        self.artifacts = ArtifactManager(self.config.state_dir, run.run_id)

    # ------------------------------------------------------------------
    # start / resume
    # ------------------------------------------------------------------
    def start(self, prompt: str) -> str:
        """Create a run, plan it, get plan approval, and execute it to a stop point."""
        self.config.require_runnable()
        run = RunRecord(
            run_id=new_id("run-"), prompt=prompt, status=RunStatus.PLANNING.value,
            repo_path=str(self.config.repo_path),
        )
        self._init_subsystems(run)
        assert self.git is not None
        run.base_ref = self.git.setup()
        run.base_branch = self.git.current_branch()
        run.integration_branch = self.git.integration_branch
        self.store.create_run(run)
        self.budget = BudgetTracker(
            self.store, run.run_id, self.config.budget.run_ceiling_usd,
            self.config.budget.node_ceiling_usd,
        )
        self.bus.publish(RunStatusChanged(run.run_id, status=run.status))
        self._log(f"run {run.run_id} started on branch {run.integration_branch}")

        try:
            nodes = self._plan_initial()
            if nodes is None:
                return run.run_id
            self.graph = Graph()
            # the initial plan is logged like any other change (in dependency order)
            for node in Graph.from_nodes(nodes).topological_order():
                change = AddNodeChange.of(node)
                self.graph.apply_change(change)
                change.decision = ChangeDecision.AUTO_APPLIED
                self.store.append_change_log(change.to_record(run.run_id))
            # AddNodeChange assigns positions; keep the planner's ordering
            for i, node in enumerate(nodes):
                self.graph.get(node.id).position = i
            self._set_status(RunStatus.RUNNING)
            self._persist_graph()
            self._log(f"plan has {len(self.graph)} node(s)")

            if not self._approve_plan():
                return run.run_id
            self.run_loop()
        except ApprovalCancelled:
            self._pause()
        finally:
            self._release_worktrees()
        return run.run_id

    def _plan_initial(self) -> list[Node] | None:
        assert self.run is not None and self.git is not None and self.budget is not None
        while True:
            for attempt in range(1, self.config.retry_ceiling + 1):
                if self.cancel.is_set():
                    raise ApprovalCancelled("planning")
                ctx = SessionContext(
                    run_id=self.run.run_id, cwd=self.git.integration_dir,
                    tier=PermissionTier.READ_ONLY, task=self.run.prompt, node_id=PLANNER_KEY,
                    role_name="planner", max_budget_usd=self.budget.remaining_for(),
                    on_output=self._output_cb(PLANNER_KEY),
                )
                self.planner.last_result = None
                try:
                    with phase(self.bus, self.run.run_id, PHASE_PLANNING):
                        nodes = self.planner.propose_initial_graph(ctx)
                    self._record_cost(None, self.planner.last_result)
                    return nodes
                except PlannerError as e:
                    self._record_cost(None, self.planner.last_result)
                    self._log(f"planning attempt {attempt} failed: {e}", "warning")
                    last_error = str(e)
                if self.budget.check_ceiling().exceeded:
                    if not self._halt_for_budget(None):
                        return None
            ok = self.halt(HaltReason(
                ApprovalKind.RETRY_CEILING,
                f"Planner failed {self.config.retry_ceiling} times",
                payload={"stage": "planning", "last_error": last_error},
            ))
            if not ok:
                return None

    def _referenced_files(self, worktree: Path | None = None) -> list[str]:
        """Repo files mentioned in the run prompt that exist in ``worktree``."""
        if self.run is None:
            return []
        try:
            return referenced_repo_paths(self.run.prompt, self.config.repo_path, worktree)
        except Exception as e:  # noqa: BLE001 - best effort; never fail a node over this
            self._log(f"could not detect files referenced by the prompt: {e}", "warning")
            return []

    def _approve_plan(self) -> bool:
        """Batched plan-time escalation (and custom-check) approval."""
        nodes = list(self.graph.nodes.values())
        checks = [
            {"node_id": n.id, "command": c.get("command")} for n in nodes for c in n.checks
        ]
        summary = "\n".join(
            f"- {n.id} [{n.role.name}] tier={(n.requested_tier or n.permission_tier).value}"
            f" deps={n.dependencies}: {n.task[:160]}" for n in self.graph.topological_order()
        )
        plan = [
            {"id": n.id, "role": n.role.name, "task": n.task, "dependencies": list(n.dependencies),
             "permission_tier": n.permission_tier.value,
             "requested_tier": n.requested_tier.value if n.requested_tier else None}
            for n in self.graph.topological_order()
        ]
        extra: dict = {"plan": plan}
        if checks:
            extra["checks"] = checks
        req = self.permissions.request_batch_escalation(self.run_id, nodes, summary, extra=extra)
        if req is None:
            return True
        self._set_status(RunStatus.AWAITING_APPROVAL)
        req = self._wait(req)
        return self._handle_resolution(req)

    def resume(self, run_id: str) -> None:
        state = self.store.load_run_state(run_id)
        run = state.run
        self.config.repo_path = type(self.config.repo_path)(run.repo_path)
        self._init_subsystems(run)
        assert self.git is not None
        if run.status == RunStatus.COMPLETED.value:
            self.graph = Graph.rehydrate(state)
            self._release_worktrees()  # also clears worktrees left by older versions
            self._log(f"run {run_id} already completed; work is on branch {run.integration_branch}")
            return
        self.git.setup(run.base_ref or "HEAD")
        try:
            self._resume_loaded(state)
        finally:
            self._release_worktrees()

    def _resume_loaded(self, state) -> None:
        run = state.run
        run_id = run.run_id
        assert self.git is not None
        self.graph = Graph.rehydrate(state)
        for node in self.graph.nodes.values():
            node.reset_interrupted()
        for att in state.attempts:
            if att.final_status is None:  # interrupted mid-attempt
                att.final_status = "interrupted"
                att.ended_at = att.ended_at or utcnow()
                self.store.update_attempt(att)
                node = self.graph.nodes.get(att.node_id)
                if node:
                    for a in node.attempts:
                        if a.attempt_id == att.attempt_id:
                            a.final_status = "interrupted"
        self.budget = BudgetTracker(
            self.store, run_id, self._effective_run_ceiling(state.approvals),
            self.config.budget.node_ceiling_usd, state.costs,
        )
        self._persist_graph()
        self._log(f"resuming run {run_id}")
        try:
            # finish decisions made while we were down, then settle pending ones
            for rec in state.approvals:
                req = ApprovalRequest.from_record(rec)
                if req.resolved and not req.payload.get("handled"):
                    self._handle_resolution(req)
            for req in self.gate.pending(run_id):
                self._set_status(RunStatus.AWAITING_APPROVAL)
                self.gate.announce_pending(req)
                if not self._handle_resolution(self._wait(req)) and self.status is RunStatus.HALTED:
                    return
            if not self.graph.nodes:
                self._log("run has no graph yet; re-planning")
                nodes = self._plan_initial()
                if nodes is None:
                    return
                for n in nodes:
                    self.graph.apply_change(AddNodeChange.of(n))
                self._persist_graph()
                if not self._approve_plan():
                    return
            self._set_status(RunStatus.RUNNING)
            self.run_loop()
        except ApprovalCancelled:
            self._pause()

    def _effective_run_ceiling(self, approvals) -> float | None:
        ceiling = self.config.budget.run_ceiling_usd
        for a in approvals:
            if a.kind == ApprovalKind.BUDGET_CEILING.value and a.status == "approved":
                new = a.payload.get("new_ceiling_usd")
                if new is not None and (ceiling is None or new > ceiling):
                    ceiling = float(new)
        return ceiling

    def _release_worktrees(self) -> None:
        if self.git is None:
            return
        try:
            self.git.release()
        except Exception:  # noqa: BLE001 - cleanup must never mask the run's outcome
            log.exception("failed to release worktrees")

    def _pause(self) -> None:
        if self.run is not None and self.status not in (RunStatus.COMPLETED, RunStatus.HALTED):
            self._set_status(RunStatus.PAUSED)
            self._log(f"run paused; continue with: claude-orch resume {self.run_id}")

    # ------------------------------------------------------------------
    # main loop
    # ------------------------------------------------------------------
    def run_loop(self) -> RunStatus:
        while not self.cancel.is_set():
            if self.status is RunStatus.HALTED:
                break
            self._drain_messages()
            if self.cancel.is_set() or self.status is RunStatus.HALTED:
                break
            if self.graph.is_complete():
                self._complete()
                break
            node = self.graph.topological_next()
            if node is None:
                if not self._unblock():
                    break
                continue
            if node.requested_tier is not None and node.requested_tier > node.permission_tier:
                req = self.permissions.request_escalation(
                    self.run_id, node, node.requested_tier, "planned tier for a node added by replanning")
                self._set_status(RunStatus.AWAITING_APPROVAL)
                self._handle_resolution(self._wait(req))
                self._set_status(RunStatus.RUNNING)
                continue
            self.execute_next_node(node)
        if self.cancel.is_set():
            self._pause()
        return self.status

    def _unblock(self) -> bool:
        """No node is runnable: settle approvals or halt. Returns False to stop the loop."""
        pending = self.gate.pending(self.run_id)
        if pending:
            self._set_status(RunStatus.AWAITING_APPROVAL)
            self._handle_resolution(self._wait(pending[0]))
            if self.status is not RunStatus.HALTED:
                self._set_status(RunStatus.RUNNING)
            return self.status is not RunStatus.HALTED
        blocked = self.graph.blocked_nodes()
        if blocked:
            node = blocked[0]
            return self.halt(self._retry_halt_reason(node))
        stuck = [n.id for n in self.graph.nodes.values() if not n.status.terminal]
        self._log(f"graph stalled: nodes {stuck} can never run (a dependency was cancelled)", "error")
        self._set_status(RunStatus.HALTED)
        self.bus.publish(RunHalted(self.run_id, reason=f"graph stalled: {stuck}"))
        return False

    def _complete(self) -> None:
        self._set_status(RunStatus.COMPLETED)
        self._release_worktrees()
        assert self.run is not None and self.budget is not None
        self._log(
            f"run complete: work is on branch {self.run.integration_branch}"
            f" (total cost ${self.budget.run_total_usd:.4f})"
        )
        self.bus.publish(RunCompleted(self.run_id))

    def _previous_failures(self, node: Node) -> str:
        lines = []
        for a in node.attempts[node.retry_base:]:
            if a.passed:
                continue
            vr = a.verification_result or {}
            sr = a.self_report or {}
            failed = [o for o in vr.get("outcomes", []) if not o.get("passed")]
            parts = [f"Attempt {a.attempt_number}: {vr.get('detail') or a.final_status}"]
            if sr.get("summary"):
                parts.append(f"  your summary: {sr['summary'][:500]}")
            for o in failed[:5]:
                parts.append(f"  failed check {o['name']}: {str(o.get('detail', ''))[:600]}")
            lines.append("\n".join(parts))
        return "\n".join(lines)

    def execute_next_node(self, node: Node | None = None) -> NodeStatus | None:
        """Scenario 1: worktree -> worker -> budget -> verify -> merge -> persist -> publish."""
        assert self.git is not None and self.budget is not None and self.artifacts is not None
        node = node or self.graph.topological_next()
        if node is None:
            return None
        attempt = Attempt(node.next_attempt_number, started_at=utcnow())
        node.mark_running()
        self._persist_node(node)
        attempt.attempt_id = self.store.append_attempt(attempt.to_record(self.run_id, node.id))
        self.bus.publish(NodeStarted(self.run_id, node_id=node.id, attempt_number=attempt.attempt_number))
        self._log(f"node {node.id} attempt {attempt.attempt_number} ({node.permission_tier.value})")

        base = self.git.integration_head()
        try:
            workdir = self.git.create_worktree(node)
            self._persist_node(node)
            tasks = {nid: n.task for nid, n in self.graph.nodes.items()}
            ctx = SessionContext(
                run_id=self.run_id, cwd=workdir, tier=node.permission_tier, task=node.task,
                node_id=node.id, role_name=node.role.name, role_prompt=node.role.system_prompt,
                dependency_summary=build_dependency_summary(self.artifacts, node.dependencies, tasks),
                artifacts_dir=self.artifacts.node_dir(node.id),
                max_budget_usd=self.budget.remaining_for(node.id),
                extra={"run_prompt": self.run.prompt if self.run else "",
                       "referenced_files": self._referenced_files(workdir),
                       "previous_failures": self._previous_failures(node)},
                on_output=self._output_cb(node.id),
            )
            with phase(self.bus, self.run_id, PHASE_NODE, node.id):
                result = self.worker.run(ctx)
        except GitError as e:
            workdir = None
            result = SessionResult("infrastructure_failure", error=f"git: {e}")
        self._record_cost(node.id, result)

        result_path = self.artifacts.write_result(node.id, result.to_dict())
        self.store.add_artifact(ArtifactRecord(self.run_id, node.id, str(result_path), "result"))
        for p in result.artifact_paths:
            self.store.add_artifact(ArtifactRecord(self.run_id, node.id, p, "declared"))

        node.mark_verifying()
        self._persist_node(node)
        vr = self.verifier.verify(node, result, VerifyEnv(
            workdir=workdir or self.git.integration_dir, base_ref=base,
            artifacts_dir=self.artifacts.node_dir(node.id),
        ), run_id=self.run_id)
        if vr.mismatch:
            self.bus.publish(VerificationMismatch(self.run_id, node_id=node.id, detail=vr.detail))
            self._log(f"node {node.id}: {vr.detail}", "warning")

        attempt.self_report = result.to_dict()
        attempt.verification_result = vr.to_dict()
        attempt.ended_at = utcnow()
        attempt.final_status = NodeStatus.SUCCESS.value if vr.passed else NodeStatus.FAILED.value

        merge_failed = None
        if vr.passed:
            try:
                self.git.commit_node_work(node, f"claude-orch: {node.id} ({node.role.name})\n\n{result.summary}")
                merge = self.git.merge_to_integration(node)
                if merge.status == "conflict":
                    self._log(f"node {node.id}: merge conflict in {merge.conflicted_files}; spawning resolver")
                    merge = self.git.spawn_conflict_resolution(
                        node, merge, self.resolver, self.gate, self._output_cb(node.id),
                        self.budget.remaining_for(node.id),
                    )
                    self._record_cost(node.id, merge.resolver_result)
                if not merge.ok:
                    merge_failed = merge
                    attempt.final_status = "merge_conflict"
            except GitError as e:
                self._log(f"node {node.id}: git error during merge: {e}", "error")
                attempt.final_status = NodeStatus.FAILED.value
                attempt.verification_result["detail"] = f"git error during merge: {e}"

        if merge_failed is not None:
            node.attempts.append(attempt)
            node.transition(NodeStatus.FAILED)
            node.transition(NodeStatus.AWAITING_APPROVAL)
            new_status = node.status
        else:
            new_status = node.record_attempt(attempt, self.config.retry_ceiling)
        # persist before acting on the outcome
        self.store.update_attempt(attempt.to_record(self.run_id, node.id))
        self._persist_node(node)

        if new_status is NodeStatus.SUCCESS:
            self.git.remove_worktree(node.id)
            self.bus.publish(NodeSucceeded(self.run_id, node_id=node.id, summary=result.summary))
            self._log(f"node {node.id} succeeded")
        else:
            reason = merge_failed and "merge conflict" or (result.error or vr.detail)
            self.bus.publish(NodeFailed(self.run_id, node_id=node.id, reason=reason, mismatch=vr.mismatch))
            self._log(f"node {node.id} attempt {attempt.attempt_number} failed: {reason}", "warning")

        if not self._check_budget(node.id):
            return node.status

        if merge_failed is not None:
            self._set_status(RunStatus.AWAITING_APPROVAL)
            self._handle_resolution(self._wait(merge_failed.approval))
        elif new_status is NodeStatus.PENDING and result.status == "needs_input":
            self._handle_needs_input(node, result)
        elif new_status is NodeStatus.AWAITING_APPROVAL:
            self._on_retries_exhausted(node)
        return node.status

    # ------------------------------------------------------------------
    # failure paths
    # ------------------------------------------------------------------
    def _handle_needs_input(self, node: Node, result: SessionResult) -> None:
        if result.requested_tier and result.requested_tier > node.permission_tier:
            req = self.permissions.request_escalation(
                self.run_id, node, result.requested_tier, result.summary)
            self._set_status(RunStatus.AWAITING_APPROVAL)
            self._handle_resolution(self._wait(req))
            if self.status is not RunStatus.HALTED:
                self._set_status(RunStatus.RUNNING)
        else:
            self.request_replan(ReplanTrigger(
                "node needs input", node.id, {"summary": result.summary, "self_report": result.self_report}))

    def _on_retries_exhausted(self, node: Node) -> None:
        trigger = ReplanTrigger(
            f"node failed {self.config.retry_ceiling} attempts", node.id,
            {"attempts": [a.to_dict() for a in node.attempts[node.retry_base:]][-3:]},
        )
        if self.request_replan(trigger) and node.id in self.graph:
            current = self.graph.get(node.id)
            if current.status is NodeStatus.AWAITING_APPROVAL:
                current.grant_more_retries()
                self._persist_node(current)
                self._log(f"graph changed by replanning; retrying {node.id} with a fresh retry window")
            return
        if node.id in self.graph and self.graph.get(node.id).status is NodeStatus.AWAITING_APPROVAL:
            self.halt(self._retry_halt_reason(node))

    def _retry_halt_reason(self, node: Node) -> HaltReason:
        last = node.attempts[-1] if node.attempts else None
        why = (last.verification_result or {}).get("detail") if last else "unknown"
        return HaltReason(
            ApprovalKind.RETRY_CEILING,
            f"Node {node.id} failed after {node.retries_used} attempt(s)",
            node_id=node.id,
            payload={
                "what": node.task, "role": node.role.name, "why": why,
                "attempts": [a.to_dict() for a in node.attempts],
            },
        )

    def _check_budget(self, node_id: str | None) -> bool:
        """Returns False if the run should stop after a budget halt was denied."""
        assert self.budget is not None
        if self.budget.check_ceiling(node_id).exceeded:
            return self._halt_for_budget(node_id)
        return True

    def _halt_for_budget(self, node_id: str | None) -> bool:
        assert self.budget is not None
        st = self.budget.check_ceiling(node_id)
        current = st.ceiling_usd or 0.0
        if st.scope == "run":
            new = round(self.budget.run_total_usd + (self.config.budget.run_ceiling_usd or current), 4)
        else:
            new = round(current * 2, 4)
        return self.halt(HaltReason(
            ApprovalKind.BUDGET_CEILING, st.describe(), node_id=node_id,
            payload={"scope": st.scope, "spent_usd": round(st.spent_usd, 4),
                     "ceiling_usd": current, "new_ceiling_usd": new,
                     "note": f"approving raises the {st.scope} ceiling to ${new:.4f}"},
        ))

    def halt(self, reason: HaltReason) -> bool:
        """Pause the graph and escalate. Blocks for the decision.

        Returns True if the human approved continuing, False if the run is HALTED.
        """
        payload = dict(reason.payload)
        if reason.node_id:
            payload["node_id"] = reason.node_id
        req = ApprovalRequest(self.run_id, reason.kind, reason.title, payload)
        self.gate.submit_for_approval(req)
        self._set_status(RunStatus.AWAITING_APPROVAL)
        self.bus.publish(RunHalted(self.run_id, reason=reason.title))
        self._log(f"waiting for approval {req.approval_id}: {reason.title}", "warning")
        ok = self._handle_resolution(self._wait(req))
        if ok and self.status is not RunStatus.HALTED:
            self._set_status(RunStatus.RUNNING)
        return ok

    # ------------------------------------------------------------------
    # replanning
    # ------------------------------------------------------------------
    def request_replan(self, trigger: ReplanTrigger, user_message: str | None = None) -> bool:
        """Bounded replanning round. Returns True if any change was applied.

        ``user_message`` is a follow-up message typed by the user; it is passed
        to the planner as part of the trigger. Such user-initiated rounds are
        counted in ``replans_used`` but are not refused by ``max_replans``,
        which only bounds automatic replanning. Proposed changes go through the
        approval policy either way.
        """
        assert self.run is not None and self.git is not None and self.budget is not None
        if user_message is not None:
            trigger.detail = {**trigger.detail, "user_message": user_message}
        elif self.run.replans_used >= self.config.max_replans:
            self._log("replan limit reached; not replanning", "warning")
            return False
        self.run.replans_used += 1
        self.store.update_run(self.run)
        self._log(f"replanning ({self.run.replans_used}/{self.config.max_replans}): {trigger.reason}")
        ctx = SessionContext(
            run_id=self.run_id, cwd=self.git.integration_dir, tier=PermissionTier.READ_ONLY,
            task=self.run.prompt, node_id=PLANNER_KEY, role_name="planner",
            max_budget_usd=self.budget.remaining_for(), on_output=self._output_cb(PLANNER_KEY),
        )
        self.planner.last_result = None
        try:
            with phase(self.bus, self.run_id, PHASE_PLANNING):
                changes = self.planner.propose_changes(ctx, trigger, self.graph)
            self._record_cost(None, self.planner.last_result)
        except PlannerError as e:
            self._record_cost(None, self.planner.last_result)
            self._log(f"replanning failed: {e}", "warning")
            return False
        if not self._check_budget(None):
            return False

        applied = False
        for change in changes:
            if self.cancel.is_set():
                raise ApprovalCancelled("replan")
            decision = self.gate.evaluate(change, self.graph)
            if decision is Decision.AUTO_APPLY:
                applied |= self._apply_change(change, ChangeDecision.AUTO_APPLIED)
            else:
                change.decision = ChangeDecision.PENDING
                self.store.append_change_log(change.to_record(self.run_id))
                req = self.gate.submit_for_approval(ApprovalRequest(
                    self.run_id, ApprovalKind.REPLAN, f"Replan: {change.describe()}",
                    {"change": change.to_log_entry(), "trigger": trigger.reason,
                     "node_id": change.target_node_id},
                ))
                self._set_status(RunStatus.AWAITING_APPROVAL)
                applied |= self._handle_resolution(self._wait(req))
                if self.status is not RunStatus.HALTED:
                    self._set_status(RunStatus.RUNNING)
        self._persist_graph()
        return applied

    def _apply_change(self, change: GraphChange, decision: ChangeDecision, logged: bool = False) -> bool:
        try:
            self.graph.apply_change(change)
        except GraphError as e:
            self._log(f"could not apply {change.describe()}: {e}", "warning")
            change.decision = ChangeDecision.DENIED
            if logged:
                self.store.update_change(change.to_record(self.run_id))
            else:
                self.store.append_change_log(change.to_record(self.run_id))
            return False
        change.decision = decision
        if logged:
            self.store.update_change(change.to_record(self.run_id))
        else:
            self.store.append_change_log(change.to_record(self.run_id))
        self._persist_graph()
        self._log(f"applied: {change.describe()} ({decision.value})")
        return True

    # ------------------------------------------------------------------
    # approvals
    # ------------------------------------------------------------------
    def _wait(self, req: ApprovalRequest) -> ApprovalRequest:
        return self.gate.wait(req.approval_id, self.config.approval_poll_interval_s, self.cancel)

    def _mark_handled(self, req: ApprovalRequest) -> None:
        req.payload["handled"] = True
        self.store.save_approval(req.to_record())

    def _handle_resolution(self, req: ApprovalRequest) -> bool:
        """Apply the effect of a resolved approval (idempotent). Returns approved."""
        if not req.resolved:
            return False
        if req.payload.get("handled"):
            return req.approved
        approved = req.approved
        node_id = req.payload.get("node_id")
        node = self.graph.nodes.get(node_id) if node_id else None
        kind = req.kind

        if kind is ApprovalKind.ESCALATION:
            grants = req.payload.get("grants", [])
            for g in grants:
                n = self.graph.nodes.get(g["node_id"])
                if n is None:
                    continue
                if approved:
                    self.permissions.apply_granted_tier(n, req)
                else:
                    n.requested_tier = None  # run at its current (lower) tier
                self._persist_node(n)
            is_plan = "plan_summary" in req.payload
            if is_plan and not approved:
                self._log("plan was not approved; halting run", "warning")
                self._set_status(RunStatus.HALTED)
                self.bus.publish(RunHalted(self.run_id, reason="plan not approved"))
            elif is_plan:
                self._set_status(RunStatus.RUNNING)
        elif kind is ApprovalKind.REPLAN:
            change = change_from_log_entry(req.payload["change"])
            if approved:
                self._apply_change(change, ChangeDecision.APPROVED, logged=True)
            else:
                change.decision = ChangeDecision.DENIED
                self.store.update_change(change.to_record(self.run_id))
                self._log(f"denied: {change.describe()}")
        elif kind in (ApprovalKind.RETRY_CEILING, ApprovalKind.MERGE_CONFLICT):
            if approved:
                if node is not None and node.status is NodeStatus.AWAITING_APPROVAL:
                    node.grant_more_retries()
                    self._persist_node(node)
            else:
                self._log(f"{kind.value} escalation denied; halting run", "warning")
                self._set_status(RunStatus.HALTED)
        elif kind is ApprovalKind.BUDGET_CEILING:
            if approved and self.budget is not None:
                new = req.payload.get("new_ceiling_usd")
                if new is not None:
                    self.budget.raise_ceiling(req.payload.get("scope") or "run", float(new))
                    self._log(f"budget ceiling raised to ${float(new):.4f}")
            elif not approved:
                self._log("budget ceiling reached and not extended; halting run", "warning")
                self._set_status(RunStatus.HALTED)
        self._mark_handled(req)
        return approved
