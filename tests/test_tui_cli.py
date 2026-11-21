import asyncio
import json

from claude_orch import config as cfgmod
from claude_orch.cli import main
from claude_orch.observability.tui import OrchApp
from claude_orch.orchestrator import Orchestrator
from claude_orch.types import RunStatus

PLAN = {"status": "success", "summary": "plan", "artifact_paths": [], "self_report": {"nodes": [
    {"id": "a", "role": {"name": "impl", "system_prompt": "r"}, "task": "build a",
     "depends_on": [], "permission_tier": "write"}]}}
WORK = {"status": "success", "summary": "a done", "artifact_paths": [], "self_report": {}}


def script(fake_claude):
    fake_claude.set([
        {"match": "Decompose the task", "payload": PLAN},
        {"match": "node `a`", "payload": WORK, "writes": {"a.txt": "a"}},
    ])


def write_config(repo):
    (repo / "claude-orch.toml").write_text(
        'approval_poll_interval_s = 0.05\n[budget]\nrun_ceiling_usd = 5\n[notifications]\ndesktop = false\n')


def test_tui_approve_with_keypress(git_repo, fake_claude):
    script(fake_claude)
    write_config(git_repo)
    cfg = cfgmod.load(repo_path=git_repo)
    orch = Orchestrator(cfg)

    async def drive():
        app = OrchApp(orch, lambda: orch.start("make a"))
        async with app.run_test() as pilot:
            for _ in range(200):
                await pilot.pause(0.05)
                if app.pending:
                    break
            assert app.pending and app.query_one("#approval").has_class("visible")
            readable = app.approval_text().plain
            assert "Plan (1 node)" in readable and "a [impl]" in readable
            assert "read_only -> write" in readable and '"grants"' not in readable
            await pilot.press("r")  # raw JSON toggle
            raw = app.approval_text().plain
            assert app.show_raw and '"grants"' in raw and '"plan"' in raw
            await pilot.press("r")
            assert not app.show_raw and "Plan (1 node)" in app.approval_text().plain
            await pilot.press("a")
            for _ in range(200):
                await pilot.pause(0.05)
                if not app.thread.is_alive():
                    break
            assert app.query_one("#graph").row_count == 1
            assert not app.pending
            await pilot.press("q")

    asyncio.run(drive())
    assert orch.status is RunStatus.COMPLETED
    orch.store.close()


def test_cli_no_tui_with_external_approve(git_repo, fake_claude, capsys):
    """run --no-tui blocks on approval; `claude-orch approve` from 'another terminal' unblocks it."""
    import threading
    import time

    script(fake_claude)
    write_config(git_repo)
    result = {}
    t = threading.Thread(target=lambda: result.setdefault(
        "rc", main(["run", "make a", "--repo", str(git_repo), "--no-tui"])))
    t.start()
    db = git_repo / ".claude-orch" / "state.db"
    approval_id = None
    for _ in range(200):
        time.sleep(0.05)
        if db.exists():
            from claude_orch.persistence import SqliteStateStore
            s = SqliteStateStore(db)
            runs = s.list_runs()
            pend = s.list_pending_approvals(runs[0].run_id) if runs else []
            s.close()
            if pend:
                approval_id = pend[0].approval_id
                break
    assert approval_id
    assert main(["approve", approval_id, "--repo", str(git_repo)]) == 0
    t.join(30)
    assert result["rc"] == 0
    out = capsys.readouterr().out
    assert "APPROVAL REQUIRED (plan approval)" in out and "completed" in out
    assert "Plan (1 node):" in out and "1. a [impl]" in out and "task: build a" in out
    assert '"grants"' not in out  # readable text, not raw JSON

    assert main(["status", "--repo", str(git_repo)]) == 0
    assert "completed" in capsys.readouterr().out
    assert main(["status", "--repo", str(git_repo), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)[0]
    run_id = listed["run_id"]
    assert listed["pending_approvals"] == []
    assert main(["status", run_id, "--repo", str(git_repo)]) == 0
    assert "a " in capsys.readouterr().out
    assert main(["approve", approval_id, "--repo", str(git_repo)]) == 1  # already resolved


def test_cli_run_requires_budget(git_repo, capsys):
    assert main(["run", "x", "--repo", str(git_repo), "--no-tui"]) == 2
    assert "run_ceiling_usd" in capsys.readouterr().err


def test_cli_budget_flag_overrides_global_and_repo(git_repo, monkeypatch, tmp_path):
    from claude_orch.cli import _load_config, build_parser

    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    (xdg / "claude-orch").mkdir(parents=True)
    (xdg / "claude-orch" / "config.toml").write_text('[budget]\nrun_ceiling_usd = 9\n')
    args = build_parser().parse_args(["run", "x", "--repo", str(git_repo)])
    assert _load_config(args).budget.run_ceiling_usd == 9
    (git_repo / "claude-orch.toml").write_text('[budget]\nrun_ceiling_usd = 4\n')
    assert _load_config(args).budget.run_ceiling_usd == 4
    args = build_parser().parse_args(["run", "x", "--repo", str(git_repo), "--budget", "1.5"])
    assert _load_config(args).budget.run_ceiling_usd == 1.5


def test_cli_init_local(tmp_path, capsys):
    target = tmp_path / "claude-orch.toml"
    assert main(["init", "--repo", str(tmp_path)]) == 0
    assert target.read_text() == cfgmod.example_config_text()
    target.write_text("# mine\n")
    assert main(["init", "--repo", str(tmp_path)]) == 1
    assert "--force" in capsys.readouterr().err
    assert target.read_text() == "# mine\n"
    assert main(["init", "--repo", str(tmp_path), "--force"]) == 0
    assert target.read_text() == cfgmod.example_config_text()


def test_cli_init_global(tmp_path, monkeypatch):
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.chdir(tmp_path)
    target = xdg / "claude-orch" / "config.toml"
    assert main(["init", "--global"]) == 0
    assert target.read_text() == cfgmod.example_config_text()
    assert not (tmp_path / "claude-orch.toml").exists()
    target.write_text("# mine\n")
    assert main(["init", "--global"]) == 1
    assert target.read_text() == "# mine\n"
    assert main(["init", "--global", "--force"]) == 0
    assert target.read_text() == cfgmod.example_config_text()


def _leftover_run(repo, run_id):
    from claude_orch.git import GitManager
    from claude_orch.planning.node import Node, Role

    gm = GitManager(repo, run_id)
    gm.setup()
    gm.create_worktree(Node(id="n1", role=Role("impl", "r"), task="t"))
    return gm


def _branches(repo):
    from conftest import git

    return set(git(repo, "branch", "--format=%(refname:short)").split())


def _worktrees(repo):
    from conftest import git

    return [l for l in git(repo, "worktree", "list", "--porcelain").splitlines() if l.startswith("worktree ")]


def test_cli_clean_one_run_then_all(git_repo, capsys):
    a = _leftover_run(git_repo, "run-a")
    b = _leftover_run(git_repo, "run-b")
    assert len(_worktrees(git_repo)) == 5
    assert main(["clean", "run-a", "--repo", str(git_repo)]) == 0
    assert not a.worktree_root.exists() and b.worktree_root.exists()
    assert len(_worktrees(git_repo)) == 3
    assert {"orch/run-a", "node/run-a/n1"} <= _branches(git_repo)  # kept by default
    assert main(["clean", "--repo", str(git_repo)]) == 0
    assert "run-b" in capsys.readouterr().out
    assert not b.worktree_root.exists()
    assert len(_worktrees(git_repo)) == 1
    assert "orch/run-b" in _branches(git_repo)
    assert main(["clean", "--repo", str(git_repo)]) == 0
    assert "no leftover worktrees" in capsys.readouterr().out


def test_cli_clean_branches_and_stale_dirs(git_repo):
    import shutil

    a = _leftover_run(git_repo, "run-a")
    _leftover_run(git_repo, "run-b")
    # simulate a hard kill that lost the directory but left git's worktree entry
    shutil.rmtree(a.worktree_for("n1"))
    assert main(["clean", "--branches", "--repo", str(git_repo)]) == 0
    assert _branches(git_repo) == {"main"}
    assert len(_worktrees(git_repo)) == 1
    assert not (git_repo / ".claude-orch" / "worktrees" / "run-a").exists()


def test_status_shows_readable_and_raw_pending_approvals(git_repo, capsys):
    from claude_orch.persistence import ApprovalRecord, RunRecord, SqliteStateStore

    write_config(git_repo)
    db = git_repo / ".claude-orch" / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    s = SqliteStateStore(db)
    s.create_run(RunRecord(run_id="run-x", prompt="p", status="awaiting_approval",
                           repo_path=str(git_repo)))
    payload = {"grants": [{"node_id": "b", "role": "dev", "from": "read_only", "to": "shell",
                           "reason": "needs to run tests", "task": "t"}]}
    s.save_approval(ApprovalRecord(approval_id="ap-x", run_id="run-x", kind="escalation",
                                   payload=payload, status="pending", title="Node b requests shell access"))
    s.close()

    assert main(["status", "run-x", "--repo", str(git_repo)]) == 0
    out = capsys.readouterr().out
    assert "b [dev]: read_only -> shell — needs to run tests" in out and "--json" in out
    assert main(["status", "run-x", "--repo", str(git_repo), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["pending_approvals"][0]["payload"] == payload
    assert main(["status", "--repo", str(git_repo), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["pending_approvals"][0]["payload"] == payload
