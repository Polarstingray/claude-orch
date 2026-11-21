import asyncio

import pytest

from claude_orch import cli
from claude_orch import config as cfgmod
from claude_orch.cli import main
from claude_orch.execution.context import build_referenced_files_section
from claude_orch.execution.session import SessionContext
from claude_orch.execution.worker import WorkerSessionRunner
from claude_orch.observability.tui import OrchApp
from claude_orch.orchestrator import Orchestrator
from claude_orch.planning.planner import PlannerSession
from claude_orch.prompt_files import (
    PathStatus,
    classify_paths,
    extract_candidate_paths,
    referenced_repo_paths,
    scan_prompt,
)
from claude_orch.types import PermissionTier, RunStatus

from conftest import git


# --- extraction --------------------------------------------------------------
def test_extract_candidate_paths():
    text = ("Implement `docs/spec.md` (see src/app/main.py:12, and README.md). "
            "Also ~/notes/todo.txt, ../other/x.py; not https://example.com/a.md, "
            "user@example.com, 0.1.0, e.g. this, y/N, --yes or plain words. docs/spec.md again.")
    assert extract_candidate_paths(text) == [
        "docs/spec.md", "src/app/main.py", "README.md", "~/notes/todo.txt", "../other/x.py",
    ]


# --- classification ----------------------------------------------------------
@pytest.fixture
def repo_with_files(git_repo, tmp_path):
    (git_repo / "docs").mkdir()
    (git_repo / "docs" / "spec.md").write_text("spec\n")
    (git_repo / "src").mkdir()
    (git_repo / "src" / "a.py").write_text("a = 1\n")
    git(git_repo, "add", ".")
    git(git_repo, "commit", "-q", "-m", "files")
    (git_repo / "src" / "a.py").write_text("a = 2\n")          # modified
    (git_repo / "new.md").write_text("draft\n")                 # untracked
    (git_repo / "notes").mkdir()
    (git_repo / "notes" / "n.txt").write_text("n\n")            # untracked dir
    (git_repo / "staged.md").write_text("s\n")
    git(git_repo, "add", "staged.md")                            # staged, never committed
    outside = tmp_path / "outside.md"
    outside.write_text("elsewhere\n")
    return git_repo, outside


def test_classify_paths(repo_with_files):
    repo, outside = repo_with_files
    got = {p.text: p.status for p in classify_paths(
        ["docs/spec.md", "src/a.py", "new.md", "notes/", "staged.md", str(outside),
         "missing.py", "/no/such/file.md", "docs/", "src", "README.md"], repo)}
    assert got == {
        "docs/spec.md": PathStatus.TRACKED,
        "src/a.py": PathStatus.MODIFIED,
        "new.md": PathStatus.UNTRACKED,
        "notes/": PathStatus.UNTRACKED,
        "staged.md": PathStatus.MODIFIED,
        str(outside): PathStatus.OUTSIDE,
        "missing.py": PathStatus.MISSING,
        "/no/such/file.md": PathStatus.MISSING,
        "docs/": PathStatus.TRACKED,
        "src": PathStatus.MODIFIED,
        "README.md": PathStatus.TRACKED,
    }


def test_classify_absolute_path_inside_repo(repo_with_files):
    repo, _ = repo_with_files
    [p] = classify_paths([str(repo / "docs" / "spec.md")], repo)
    assert p.status is PathStatus.TRACKED and p.rel == "docs/spec.md"


def test_scan_prompt_warnings_and_dirty(repo_with_files):
    repo, outside = repo_with_files
    scan = scan_prompt(f"build docs/spec.md and src/a.py using new.md and {outside}; skip gone.md", repo)
    assert scan.dirty
    assert [p.display for p in scan.warnings] == ["src/a.py", "new.md", str(outside)]
    assert scan.repo_paths == ["docs/spec.md", "src/a.py"]


def test_scan_clean_tree(git_repo):
    scan = scan_prompt("update README.md", git_repo)
    assert not scan.dirty and not scan.warnings and scan.repo_paths == ["README.md"]
    # claude-orch's own state directory never counts as dirt
    (git_repo / ".claude-orch").mkdir()
    (git_repo / ".claude-orch" / "x").write_text("x")
    assert not scan_prompt("x", git_repo).dirty


def test_scan_outside_git_repo(tmp_path):
    scan = scan_prompt("read a.md", tmp_path)
    assert not scan.is_git_repo and not scan.paths and not scan.dirty


def test_referenced_repo_paths_filters_by_worktree(repo_with_files, tmp_path):
    repo, _ = repo_with_files
    prompt = "see docs/spec.md, src/a.py, staged.md, new.md"
    assert referenced_repo_paths(prompt, repo) == ["docs/spec.md", "src/a.py", "staged.md"]
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", str(wt), "HEAD")
    assert referenced_repo_paths(prompt, repo, wt) == ["docs/spec.md", "src/a.py"]


# --- CLI: y/N prompt and --yes -----------------------------------------------
@pytest.fixture
def cli_repo(git_repo, monkeypatch):
    (git_repo / "claude-orch.toml").write_text('[budget]\nrun_ceiling_usd = 5\n[notifications]\ndesktop = false\n')
    git(git_repo, "add", ".")
    git(git_repo, "commit", "-q", "-m", "config")
    (git_repo / "draft.md").write_text("draft\n")
    calls = []

    def fake_drive(cfg, args, action, confirm=None, notes=None):
        calls.append({"prompt": args.prompt, "confirm": confirm, "notes": notes})
        return 0

    monkeypatch.setattr(cli, "_drive", fake_drive)
    return git_repo, calls


def _answers(monkeypatch, *answers):
    asked = []
    it = iter(answers)

    def fake_input(prompt=""):
        asked.append(prompt)
        ans = next(it)
        if ans is EOFError:
            raise EOFError
        return ans

    monkeypatch.setattr("builtins.input", fake_input)
    return asked


@pytest.mark.parametrize("answer", ["", "n", "no", EOFError])
def test_cli_declines_on_no(cli_repo, monkeypatch, capsys, answer):
    repo, calls = cli_repo
    asked = _answers(monkeypatch, answer)
    assert main(["run", "implement draft.md", "--repo", str(repo), "--no-tui"]) == 1
    assert asked == ["Continue anyway? [y/N] "]
    assert calls == []
    err = capsys.readouterr().err
    assert "draft.md: untracked" in err and "cancelled" in err
    assert "working tree has 1 uncommitted change" in err


@pytest.mark.parametrize("answer", ["y", "YES"])
def test_cli_continues_on_yes(cli_repo, monkeypatch, answer):
    repo, calls = cli_repo
    _answers(monkeypatch, answer)
    assert main(["run", "implement draft.md", "--repo", str(repo), "--no-tui"]) == 0
    assert len(calls) == 1 and calls[0]["confirm"] is None


def test_cli_yes_flag_skips_prompt(cli_repo, monkeypatch):
    repo, calls = cli_repo
    asked = _answers(monkeypatch)
    assert main(["run", "implement draft.md", "--repo", str(repo), "--no-tui", "--yes"]) == 0
    assert asked == [] and len(calls) == 1


def test_cli_no_prompt_for_committed_files(cli_repo, monkeypatch, capsys):
    repo, calls = cli_repo
    asked = _answers(monkeypatch)
    assert main(["run", "update README.md", "--repo", str(repo), "--no-tui"]) == 0
    assert asked == [] and len(calls) == 1
    # the general dirty-tree note is still printed and handed to the TUI
    assert "uncommitted change" in capsys.readouterr().err
    assert calls[0]["notes"] and "uncommitted" in calls[0]["notes"][0]


def test_cli_tui_mode_passes_confirmation(cli_repo, monkeypatch):
    repo, calls = cli_repo
    asked = _answers(monkeypatch)
    assert main(["run", "implement draft.md", "--repo", str(repo)]) == 0
    assert asked == []
    assert "draft.md" in calls[0]["confirm"] and "Continue anyway?" in calls[0]["confirm"]
    calls.clear()
    assert main(["run", "implement draft.md", "--repo", str(repo), "-y"]) == 0
    assert calls[0]["confirm"] is None


# --- TUI confirmation dialog -------------------------------------------------
@pytest.mark.parametrize("key,started", [("n", False), ("y", True)])
def test_tui_confirmation_dialog(git_repo, key, started):
    cfg = cfgmod.from_dict({"budget": {"run_ceiling_usd": 1}}, repo_path=git_repo)
    orch = Orchestrator(cfg)
    ran = []

    async def drive():
        app = OrchApp(orch, lambda: ran.append(True), confirm="draft.md is untracked\n\nContinue anyway?",
                      notes=["note: dirty"])
        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            assert app.thread is None and ran == []  # nothing runs before the answer
            await pilot.press(key)
            for _ in range(50):
                await pilot.pause(0.05)
                if not started or ran:
                    break
            if started:
                await pilot.press("q")
        return app

    app = asyncio.run(drive())
    assert app.cancelled is (not started)
    assert bool(ran) is started
    orch.store.close()


# --- [planning] max_nodes ----------------------------------------------------
def test_max_nodes_config():
    assert cfgmod.from_dict({}).planning.max_nodes == 8
    assert cfgmod.from_dict({"planning": {"max_nodes": 3}}).planning.max_nodes == 3
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.from_dict({"planning": {"max_nodes": 0}})
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.from_dict({"planning": {"max_nodes": "many"}})
    assert "max_nodes = 8" in cfgmod.example_config_text()


def test_planner_prompt_uses_max_nodes(tmp_path):
    planner = PlannerSession(cli=None)
    ctx = SessionContext(run_id="r", cwd=tmp_path, tier=PermissionTier.READ_ONLY, task="t")
    assert "prefer 1-8" in planner.build_command(ctx)
    planner.max_nodes = 3
    text = planner.build_command(ctx)
    assert "prefer 1-3" in text and "never more than 3" in text


def _prompt_of(call):
    argv = call["argv"]
    return argv[argv.index("-p") + 1]


def _ok(summary="done", **report):
    return {"status": "success", "summary": summary, "artifact_paths": [], "self_report": report}


def _node(nid):
    return {"id": nid, "role": {"name": "impl", "system_prompt": "r"}, "task": f"build {nid}",
            "depends_on": [], "permission_tier": "read_only", "expects_change": False}


def test_max_nodes_and_referenced_files_reach_sessions(git_repo, fake_claude):
    (git_repo / "docs").mkdir()
    (git_repo / "docs" / "design.md").write_text("design\n")
    git(git_repo, "add", ".")
    git(git_repo, "commit", "-q", "-m", "design")
    fake_claude.set([
        {"match": "Decompose the task", "times": 1, "payload": _ok("plan", nodes=[_node("a"), _node("b")])},
        {"match": "node `a`", "payload": _ok("a done")},
        {"match": "node `b`", "payload": _ok("b done")},
    ])
    cfg = cfgmod.from_dict({"budget": {"run_ceiling_usd": 5}, "planning": {"max_nodes": 4},
                            "notifications": {"desktop": False}}, repo_path=git_repo)
    cfg.claude_bin = fake_claude.bin
    orch = Orchestrator(cfg)
    try:
        orch.start("implement the program described in docs/design.md (also see notes.md)")
        assert orch.status is RunStatus.COMPLETED
    finally:
        orch.store.close()
    prompts = [_prompt_of(c) for c in fake_claude.calls()]
    planner = [p for p in prompts if "Decompose the task" in p]
    assert planner and "prefer 1-4" in planner[0]
    workers = [p for p in prompts if "## Your task (node" in p]
    assert len(workers) == 2
    for p in workers:
        assert "## Files referenced by the run prompt" in p
        assert "- `docs/design.md`" in p
        assert "notes.md" not in p.split("## Files referenced by the run prompt")[1].split("##")[0]


def test_worker_prompt_without_referenced_files(tmp_path):
    ctx = SessionContext(run_id="r", cwd=tmp_path, tier=PermissionTier.WRITE, task="t", node_id="n")
    assert "Files referenced" not in WorkerSessionRunner(cli=None).build_command(ctx)
    assert build_referenced_files_section([]) == ""
    section = build_referenced_files_section(["a.md", "a.md", "b/c.tex"])
    assert section.count("- `a.md`") == 1 and "- `b/c.tex`" in section
