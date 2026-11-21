import asyncio
import sqlite3

from claude_orch import config as cfgmod
from claude_orch.cli import main
from claude_orch.observability.summary import (
    build_completion_summary,
    completion_summary_text,
    one_line,
    render_summary,
    summarize_state,
)
from claude_orch.observability.tui import OrchApp
from claude_orch.orchestrator import Orchestrator
from claude_orch.persistence import (
    AttemptRecord,
    CostEntry,
    NodeRecord,
    RunRecord,
    RunState,
    SqliteStateStore,
)
from claude_orch.types import RunStatus

from conftest import git
from test_orchestrator import make, node, plan, work  # noqa: F401 - fixture re-export


def write_config(repo):
    (repo / "claude-orch.toml").write_text(
        'approval_poll_interval_s = 0.05\n[budget]\nrun_ceiling_usd = 5\n'
        '[notifications]\ndesktop = false\n')


def auto_approve(monkeypatch):
    """Every Orchestrator built from now on approves its own requests (the plan grant)."""
    from claude_orch.events import ApprovalRequested

    init = Orchestrator.__init__

    def patched(self, *a, **kw):
        init(self, *a, **kw)
        self.bus.subscribe(lambda ev: self.gate.on_user_decision(ev.approval_id, True),
                           ApprovalRequested)

    monkeypatch.setattr(Orchestrator, "__init__", patched)


def _completed_run(make, fake_claude):
    fake_claude.set([
        plan(node("a"), node("b", ["a"])),
        work("a", writes={}, times=1, payload={"status": "success", "summary": "nothing yet",
                                                 "artifact_paths": [], "self_report": {}}),
        work("a", payload={"status": "success", "summary": "built a\nwith details",
                           "artifact_paths": [], "self_report": {}}),
        work("b"),
    ])
    o = make()
    run_id = o.start("make a and b")
    assert o.status is RunStatus.COMPLETED
    return o, run_id


def test_summary_after_completed_run(make, fake_claude, git_repo):
    o, run_id = _completed_run(make, fake_claude)
    run = o.store.get_run(run_id)
    assert run.base_branch == "main" and run.base_ref == git(git_repo, "rev-parse", "main").strip()

    s = build_completion_summary(o.store, run_id)
    assert s.completed and s.integration_branch == f"orch/{run_id}" and s.base_branch == "main"
    by_id = {n.node_id: n for n in s.nodes}
    assert by_id["a"].attempts == 2 and by_id["a"].retries == 1 and by_id["a"].summary == "built a"
    assert by_id["b"].attempts == 1 and by_id["b"].summary == "b done"
    assert s.attempts == 3 and s.retries == 1
    st = o.store.load_run_state(run_id)
    assert s.cost_usd == sum(c.cost_usd for c in st.costs) > 0
    assert s.tokens == sum(c.tokens for c in st.costs) > 0

    text = render_summary(s)
    assert f"Run {run_id} completed successfully" in text
    assert "built a" in text and "b done" in text and "with details" not in text
    assert "Attempts: 3 (1 retry)" in text
    assert f"Total cost: ${s.cost_usd:.4f}" in text and f"{s.tokens:,} tokens" in text
    assert f"Integration branch: orch/{run_id}" in text
    assert "a.txt" in text and "b.txt" in text and "2 files changed" in text
    assert f"git log main..orch/{run_id}" in text
    assert f"git merge orch/{run_id}" in text and "git switch main" in text


def test_status_shows_same_overview_for_completed_run(make, fake_claude, git_repo, capsys):
    o, run_id = _completed_run(make, fake_claude)
    expected = completion_summary_text(o.store, run_id)
    capsys.readouterr()
    assert main(["status", run_id, "--repo", str(git_repo)]) == 0
    assert capsys.readouterr().out.strip() == expected.strip()


def test_status_keeps_node_table_for_unfinished_runs(git_repo, capsys):
    db = git_repo / ".claude-orch" / "state.db"
    s = SqliteStateStore(db)
    s.create_run(RunRecord(run_id="run-p", prompt="p", status="paused", repo_path=str(git_repo)))
    s.close()
    assert main(["status", "run-p", "--repo", str(git_repo)]) == 0
    out = capsys.readouterr().out
    assert "[paused]" in out and "completed successfully" not in out


def test_older_run_without_base_commit_is_inferred_and_persisted(git_repo, tmp_path):
    base = git(git_repo, "rev-parse", "HEAD").strip()
    git(git_repo, "branch", "orch/run-old")
    git(git_repo, "switch", "-q", "orch/run-old")
    (git_repo / "x.txt").write_text("x\n")
    git(git_repo, "add", "x.txt")
    git(git_repo, "commit", "-q", "-m", "x")
    git(git_repo, "switch", "-q", "main")

    store = SqliteStateStore(tmp_path / "state.db")
    store.create_run(RunRecord(run_id="run-old", prompt="old", status="completed",
                               repo_path=str(git_repo), integration_branch="orch/run-old"))
    s = build_completion_summary(store, "run-old")
    assert s.base_commit == base and store.get_run("run-old").base_ref == base
    text = render_summary(s)
    assert "x.txt" in text and "1 file changed" in text
    # no base branch known: commands fall back to the base commit
    assert f"git log {base[:12]}..orch/run-old" in text and "git merge orch/run-old" in text
    store.close()


def test_missing_branch_degrades_gracefully(tmp_path):
    store = SqliteStateStore(tmp_path / "state.db")
    store.create_run(RunRecord(run_id="run-gone", prompt="p", status="completed",
                               repo_path=str(tmp_path)))
    text = completion_summary_text(store, "run-gone")
    assert "diff unavailable" in text and "git merge orch/run-gone" in text
    store.close()


def test_old_database_is_migrated(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, prompt TEXT NOT NULL, status TEXT NOT NULL,"
                 " repo_path TEXT NOT NULL, integration_branch TEXT, base_ref TEXT,"
                 " replans_used INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,"
                 " updated_at TEXT NOT NULL)")
    conn.execute("INSERT INTO runs VALUES ('run-1','p','completed','/r','orch/run-1','abc',0,'t','t')")
    conn.commit()
    conn.close()
    store = SqliteStateStore(db)
    run = store.get_run("run-1")
    assert run.base_branch is None and run.base_ref == "abc"
    run.base_branch = "main"
    store.update_run(run)
    assert store.get_run("run-1").base_branch == "main"
    store.close()


def test_summarize_state_is_pure():
    state = RunState(
        run=RunRecord(run_id="r", prompt="do it", status="completed", repo_path="/x",
                      integration_branch="orch/r", base_ref="0123456789abcdef", base_branch="dev",
                      replans_used=1),
        nodes=[NodeRecord(node_id="n", run_id="r", role_name="impl", role_prompt="",
                          permission_tier="write", status="success", task="task text")],
        attempts=[AttemptRecord(run_id="r", node_id="n", attempt_number=1, final_status="failed",
                                self_report={"summary": "first try"}),
                  AttemptRecord(run_id="r", node_id="n", attempt_number=2, final_status="success",
                                self_report={"summary": "second try"})],
        changes=[], approvals=[],
        costs=[CostEntry(run_id="r", node_id=None, tokens=10, cost_usd=0.5),
               CostEntry(run_id="r", node_id="n", tokens=5, cost_usd=0.25)],
        artifacts=[],
    )
    s = summarize_state(state, diff_stat=" f | 1 +\n 1 file changed, 1 insertion(+)\n")
    assert s.nodes[0].summary == "second try" and s.nodes[0].cost_usd == 0.25
    assert s.cost_usd == 0.75 and s.tokens == 15 and s.planner_cost_usd == 0.5 and s.replans == 1
    text = render_summary(s)
    assert "git log dev..orch/r" in text and "git switch dev && git merge orch/r" in text
    assert "replans: 1" in text and "1 file changed" in text
    assert one_line("  \n  a   b \nc", 10) == "a b"
    assert one_line("x" * 20, 10) == "x" * 9 + "…"


def test_cli_no_tui_prints_summary(git_repo, fake_claude, capsys, monkeypatch):
    auto_approve(monkeypatch)
    fake_claude.set([plan(node("a")), work("a")])
    write_config(git_repo)
    assert main(["run", "make a", "--repo", str(git_repo), "--no-tui"]) == 0
    out = capsys.readouterr().out
    assert "completed successfully" in out and "a done" in out
    assert "git log main..orch/run-" in out and "git merge orch/run-" in out


def test_tui_shows_summary_pane(git_repo, fake_claude, monkeypatch):
    auto_approve(monkeypatch)
    fake_claude.set([plan(node("a")), work("a")])
    write_config(git_repo)
    orch = Orchestrator(cfgmod.load(repo_path=git_repo))

    async def drive():
        app = OrchApp(orch, lambda: orch.start("make a"))
        async with app.run_test() as pilot:
            for _ in range(300):
                await pilot.pause(0.05)
                if app.summary_text:
                    break
            assert app.query_one("#summary").has_class("visible")
            assert "completed successfully" in app.summary_text
            assert f"git merge orch/{orch.run_id}" in app.summary_text
            assert app.query_one("#graph").row_count == 1  # main screen still queryable
            await pilot.press("q")

    asyncio.run(drive())
    assert orch.status is RunStatus.COMPLETED
    orch.store.close()
