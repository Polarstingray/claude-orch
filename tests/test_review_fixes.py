"""Regression tests for confirmed review findings on the readable-approvals,
activity-indicator, completion-summary and interactive-TUI changes."""

import asyncio
import io
import sqlite3
import threading

from claude_orch import config as cfgmod
from claude_orch.cli import _console_observer, main
from claude_orch.events import (
    ApprovalRequested,
    ApprovalResolved,
    EventBus,
    PhaseStarted,
    SessionOutput,
)
from claude_orch.observability.activity import ConsoleSpinner
from claude_orch.observability.format import format_approval, format_payload, kind_label, summarize_approval
from claude_orch.observability.summary import build_completion_summary, render_summary, summarize_state
from claude_orch.observability.tui import OrchApp
from claude_orch.orchestrator import Orchestrator
from claude_orch.persistence import (
    ApprovalRecord,
    AttemptRecord,
    CostEntry,
    NodeRecord,
    RunRecord,
    RunState,
    SqliteStateStore,
)
from claude_orch.config import DEFAULT_APPROVAL_POLICY
from claude_orch.permissions import ApprovalGate

from conftest import git

R = "run-1"


# --- readable approvals ----------------------------------------------------
def test_format_payload_never_raises_on_non_dict_payload():
    for bad in ("oops plan", ["a", "b"], 42):
        assert isinstance(format_payload("escalation", bad), str)
        assert isinstance(format_approval("escalation", "t", bad), str)
        assert isinstance(summarize_approval("replan", "t", bad), str)
    assert kind_label("escalation", "a plan string") == "escalation"


def test_console_hint_names_real_run_id_and_repo(tmp_path, capsys):
    cfg = cfgmod.from_dict({"budget": {"run_ceiling_usd": 1}}, repo_path=tmp_path)
    show = _console_observer(cfg)
    show(ApprovalRequested("run-abc", approval_id="ap-1", kind="escalation", title="t", payload={}))
    out = capsys.readouterr().out
    assert "<run-id>" not in out
    assert f"claude-orch status run-abc --json --repo {cfg.repo_path}" in out


def test_status_labels_plan_approval(git_repo, capsys):
    (git_repo / "claude-orch.toml").write_text("[budget]\nrun_ceiling_usd = 1\n")
    db = git_repo / ".claude-orch" / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    s = SqliteStateStore(db)
    s.create_run(RunRecord(run_id="run-x", prompt="p", status="awaiting_approval", repo_path=str(git_repo)))
    s.save_approval(ApprovalRecord(approval_id="ap-x", run_id="run-x", kind="escalation",
                                   payload={"plan": [{"id": "a", "role": "impl", "task": "t"}]},
                                   status="pending", title="Approve plan"))
    s.close()
    assert main(["status", "run-x", "--repo", str(git_repo)]) == 0
    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if "ap-x" in ln)
    assert "plan approval" in line


# --- activity indicator ----------------------------------------------------
class _SpyLock:
    """RLock that calls ``on_release`` just before the outermost release."""

    def __init__(self):
        self._lock = threading.RLock()
        self.depth = 0
        self.on_release = None

    def __enter__(self):
        self._lock.acquire()
        self.depth += 1
        return self

    def __exit__(self, *exc):
        self.depth -= 1
        if self.depth == 0 and self.on_release:
            self.on_release()
        self._lock.release()


def test_spinner_state_updated_before_print_lock_is_released(tmp_path):
    cfg = cfgmod.from_dict({"budget": {"run_ceiling_usd": 1}}, repo_path=tmp_path)
    spinner = ConsoleSpinner(io.StringIO(), enabled=True)
    spinner.lock = _SpyLock()
    show = _console_observer(cfg, spinner)
    show(PhaseStarted(R, phase="node", node_id="a"))
    assert spinner.tracker.active
    frames = []
    spinner.lock.on_release = lambda: frames.append(spinner.tracker.render(0))
    show(SessionOutput(R, node_id="a", text="hello"))
    # whenever the drawing thread could grab the lock, there is nothing to draw
    assert frames and all(f == "" for f in frames)


def test_wait_announces_resolution_made_before_first_check(tmp_path):
    store = SqliteStateStore(tmp_path / "s.db")
    store.create_run(RunRecord(R, "p", "running", "/repo"))
    bus = EventBus()
    events = []
    bus.subscribe(events.append)
    gate = ApprovalGate(store, bus, DEFAULT_APPROVAL_POLICY)
    store.save_approval(ApprovalRecord(approval_id="ap-1", run_id=R, kind="escalation",
                                       payload={}, status="pending", title="t"))
    other = SqliteStateStore(tmp_path / "s.db")  # `claude-orch approve` in another process
    other.resolve_approval("ap-1", "approved")
    other.close()
    assert gate.wait("ap-1", poll_interval_s=0.01).approved
    assert [e.approval_id for e in events if isinstance(e, ApprovalResolved)] == ["ap-1"]
    # an in-process decision is not announced twice
    store.save_approval(ApprovalRecord(approval_id="ap-2", run_id=R, kind="escalation",
                                       payload={}, status="pending", title="t"))
    gate.on_user_decision("ap-2", False)
    gate.wait("ap-2", poll_interval_s=0.01)
    assert sum(isinstance(e, ApprovalResolved) and e.approval_id == "ap-2" for e in events) == 1
    store.close()


# --- completion summary ----------------------------------------------------
def _state(attempts, costs, nodes=None):
    return RunState(
        run=RunRecord(run_id="r", prompt="p", status="completed", repo_path="/x",
                      integration_branch="orch/r", base_ref="0123456789abcdef", base_branch="main"),
        nodes=nodes or [NodeRecord(node_id="n", run_id="r", role_name="impl", role_prompt="",
                                   permission_tier="write", status="success", task="task text")],
        attempts=attempts, changes=[], approvals=[], costs=costs, artifacts=[],
    )


def test_successful_node_does_not_show_failed_attempt_summary():
    s = summarize_state(_state(
        [AttemptRecord(run_id="r", node_id="n", attempt_number=1, final_status="failed",
                       self_report={"summary": "could not do it"}),
         AttemptRecord(run_id="r", node_id="n", attempt_number=2, final_status="success",
                       self_report={})],
        [],
    ))
    assert s.nodes[0].summary == "task text"


def test_cost_of_removed_nodes_is_shown_separately():
    s = summarize_state(_state(
        [], [CostEntry(run_id="r", node_id=None, tokens=1, cost_usd=0.5),
             CostEntry(run_id="r", node_id="n", tokens=1, cost_usd=0.25),
             CostEntry(run_id="r", node_id="gone", tokens=1, cost_usd=0.125)],
    ))
    assert s.removed_cost_usd == 0.125
    assert s.planner_cost_usd + s.removed_cost_usd + sum(n.cost_usd for n in s.nodes) == s.cost_usd
    assert "removed nodes $0.1250" in render_summary(s)


def test_merged_branch_is_not_guessed_as_no_changes(git_repo, tmp_path):
    git(git_repo, "switch", "-q", "-c", "orch/run-old")
    (git_repo / "x.txt").write_text("x\n")
    git(git_repo, "add", "x.txt")
    git(git_repo, "commit", "-q", "-m", "x")
    git(git_repo, "switch", "-q", "main")
    git(git_repo, "merge", "-q", "--ff-only", "orch/run-old")  # the user merged the work

    store = SqliteStateStore(tmp_path / "state.db")
    store.create_run(RunRecord(run_id="run-old", prompt="old", status="completed",
                               repo_path=str(git_repo), integration_branch="orch/run-old"))
    s = build_completion_summary(store, "run-old")
    assert s.diff_stat is None  # unknown, not "(no changes)"
    assert store.get_run("run-old").base_ref is None  # nothing wrong was persisted
    assert "(no changes)" not in render_summary(s)
    store.close()


# --- interactive TUI -------------------------------------------------------
def _orch(repo):
    return Orchestrator(cfgmod.from_dict(
        {"budget": {"run_ceiling_usd": 5}, "notifications": {"desktop": False}}, repo_path=repo))


def test_runner_error_after_app_exit_does_not_escape_thread(git_repo):
    orch = _orch(git_repo)

    def boom():
        raise RuntimeError("late failure")

    app = OrchApp(orch, boom)  # never run: call_from_thread fails
    app._run()  # must not raise
    assert isinstance(app.error, RuntimeError)
    orch.store.close()


def test_tui_approval_db_error_does_not_crash_and_raw_toggle_needs_pending(git_repo):
    orch = _orch(git_repo)

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    orch.gate.on_user_decision = locked

    async def drive():
        app = OrchApp(orch, None)
        async with app.run_test() as pilot:
            app.action_toggle_raw()
            assert not app.show_raw  # nothing to show raw
            app.pending.append(ApprovalRequested(R, approval_id="ap-1", kind="escalation",
                                                 title="t", payload={}))
            app.action_approve()
            await pilot.pause()
            assert app.is_running and len(app.pending) == 1  # still pending, app alive
            app.action_toggle_raw()
            assert app.show_raw
            app.exit()

    asyncio.run(drive())
    orch.store.close()


def test_restart_clears_previous_error(git_repo):
    orch = _orch(git_repo)

    async def drive():
        app = OrchApp(orch, None)
        async with app.run_test() as pilot:
            app.error = RuntimeError("earlier")
            app.runner = lambda: None
            app._start_runner()
            app.thread.join(5)
            await pilot.pause()
            assert app.error is None
            app.exit()

    asyncio.run(drive())
    orch.store.close()
