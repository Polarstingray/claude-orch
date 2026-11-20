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
    assert "APPROVAL REQUIRED" in out and "completed" in out

    assert main(["status", "--repo", str(git_repo)]) == 0
    assert "completed" in capsys.readouterr().out
    assert main(["status", "--repo", str(git_repo), "--json"]) == 0
    run_id = json.loads(capsys.readouterr().out)[0]["run_id"]
    assert main(["status", run_id, "--repo", str(git_repo)]) == 0
    assert "a " in capsys.readouterr().out
    assert main(["approve", approval_id, "--repo", str(git_repo)]) == 1  # already resolved


def test_cli_run_requires_budget(git_repo, capsys):
    assert main(["run", "x", "--repo", str(git_repo), "--no-tui"]) == 2
    assert "run_ceiling_usd" in capsys.readouterr().err
