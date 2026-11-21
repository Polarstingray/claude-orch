"""Interactive TUI: typing the task, the prompt header, and follow-up messages."""

import asyncio

from claude_orch import config as cfgmod
from claude_orch.cli import main
from claude_orch.events import ApprovalRequested
from claude_orch.observability.tui import NO_PROMPT, OrchApp
from claude_orch.orchestrator import Orchestrator
from claude_orch.planning.planner import ReplanTrigger
from claude_orch.types import RunStatus


def ok(summary="done", **report):
    return {"status": "success", "summary": summary, "artifact_paths": [], "self_report": report}


def node(nid, deps=()):
    return {"id": nid, "role": {"name": "impl", "system_prompt": "r"}, "task": f"build {nid}",
            "depends_on": list(deps), "permission_tier": "write"}


def plan(*nodes):
    return {"match": "Decompose the task", "times": 1, "payload": ok("plan", nodes=list(nodes))}


def work(nid):
    return {"match": f"node `{nid}`", "payload": ok(f"{nid} done"), "writes": {f"{nid}.txt": nid}}


def make_orch(repo, max_replans=None):
    data = {"budget": {"run_ceiling_usd": 5}, "approval_poll_interval_s": 0.05,
            "notifications": {"desktop": False}}
    if max_replans is not None:
        data["max_replans"] = max_replans
    return Orchestrator(cfgmod.from_dict(data, repo_path=repo))


def spy_replans(orch):
    """Record every request_replan call (trigger, user_message) and run the real one."""
    calls = []
    real = orch.request_replan

    def spy(trigger, user_message=None):
        calls.append((trigger, user_message))
        return real(trigger, user_message=user_message)

    orch.request_replan = spy
    return calls


async def wait_for(pilot, cond, rounds=300):
    for _ in range(rounds):
        if cond():
            return True
        await pilot.pause(0.05)
    return cond()


def header(app) -> str:
    return str(app.query_one("#prompt-header").render())


def test_prompt_submission_starts_run_after_confirmation(git_repo, fake_claude):
    fake_claude.set([plan(node("a")), work("a")])
    orch = make_orch(git_repo)
    seen = []

    def preflight(prompt):
        seen.append(prompt)
        return ["working tree has uncommitted changes"], "notes.md is untracked\n\nContinue anyway?"

    async def drive():
        app = OrchApp(orch, None, start=orch.start, preflight=preflight)
        async with app.run_test() as pilot:
            assert app.awaiting_task and app.thread is None
            assert app.focused is app.query_one("#input")
            assert NO_PROMPT in header(app)
            await pilot.press("enter")  # blank task: ignored
            assert app.awaiting_task
            await pilot.press(*"make a")
            await pilot.press("enter")
            assert seen == ["make a"] and app.thread is None  # waiting for the confirmation
            assert "make a" in header(app)
            await pilot.press("n")  # decline: back to editing, nothing started
            await pilot.pause()
            assert app.awaiting_task and not app.cancelled and app.thread is None
            assert app.query_one("#input").value == "make a"
            await pilot.press("enter")
            await pilot.press("y")
            assert await wait_for(pilot, lambda: app.pending)
            assert "make a" in header(app) and not app.awaiting_task
            await pilot.press("a")  # bindings work again: focus left the input
            assert await wait_for(pilot, lambda: not app.thread.is_alive())
            assert orch.run.prompt == "make a"
            assert app.query_one("#summary").has_class("visible")
            await pilot.press("q")

    asyncio.run(drive())
    assert orch.status is RunStatus.COMPLETED
    orch.store.close()


def test_header_shows_prompt_of_resumed_run(git_repo, fake_claude):
    fake_claude.set([plan(node("a")), work("a")])
    first = make_orch(git_repo)
    first.bus.subscribe(lambda e: first.gate.on_user_decision(e.approval_id, True), ApprovalRequested)
    run_id = first.start("the original task")
    first.store.close()

    orch = make_orch(git_repo)

    async def drive():
        app = OrchApp(orch, lambda: orch.resume(run_id))  # no prompt given: read from the run
        async with app.run_test() as pilot:
            assert await wait_for(pilot, lambda: "the original task" in header(app))
            await wait_for(pilot, lambda: not app.thread.is_alive())
            await pilot.press("q")

    asyncio.run(drive())
    orch.store.close()


def test_cli_resume_loads_prompt_from_store(git_repo, fake_claude, monkeypatch, capsys):
    from claude_orch.persistence import RunRecord, SqliteStateStore

    db = git_repo / ".claude-orch" / "state.db"
    db.parent.mkdir(parents=True)
    s = SqliteStateStore(db)
    s.create_run(RunRecord(run_id="run-r", prompt="stored prompt", status="paused", repo_path=str(git_repo)))
    s.close()
    shown = {}
    monkeypatch.setattr(OrchApp, "run", lambda self: shown.setdefault("header", self.prompt_text()))
    assert main(["resume", "run-r", "--repo", str(git_repo)]) == 0
    assert shown["header"] == "stored prompt"
    assert "no run was started" in capsys.readouterr().out


def test_bare_command_and_tui_open_interactive_tui(git_repo, monkeypatch, capsys):
    (git_repo / "claude-orch.toml").write_text('[budget]\nrun_ceiling_usd = 5\n')
    monkeypatch.chdir(git_repo)
    apps = []
    monkeypatch.setattr(OrchApp, "run", lambda self: apps.append(self))
    assert main([]) == 0
    assert main(["tui", "--repo", str(git_repo), "-y"]) == 0
    assert main(["run", "--repo", str(git_repo)]) == 0
    assert len(apps) == 3
    assert all(a.awaiting_task and a.runner is None and a.start_run is not None for a in apps)
    assert "no run was started" in capsys.readouterr().out
    # the preflight is the same uncommitted-file check `run PROMPT` does
    (git_repo / "notes.md").write_text("x")
    notes, question = apps[0].preflight("follow notes.md")
    assert question and "notes.md" in question and question.endswith("Continue anyway?")
    assert apps[1].preflight("follow notes.md")[1] is None  # -y skips the question
    assert main(["run", "--repo", str(git_repo), "--no-tui"]) == 2
    assert "prompt is required" in capsys.readouterr().err


def test_followup_message_triggers_replan_through_approval(git_repo, fake_claude):
    fake_claude.set([
        plan(node("a"), node("b", ["a"])),
        {"match": "replanning checkpoint", "times": 1,
         "payload": ok("drop b", changes=[{"type": "remove_node", "node_id": "b", "reason": "user asked"}])},
        work("a"), work("b"),
    ])
    orch = make_orch(git_repo)
    calls = spy_replans(orch)

    async def drive():
        app = OrchApp(orch, lambda: orch.start("make a and b"), prompt="make a and b")
        async with app.run_test() as pilot:
            assert "make a and b" in header(app)
            assert await wait_for(pilot, lambda: app.pending)  # plan approval: the run is waiting
            await pilot.press("m")
            assert app.focused is app.query_one("#input")
            await pilot.press(*"skip b")
            await pilot.press("enter")
            assert app.messages_sent == ["skip b"] and orch.pending_messages() == 1
            assert calls == []  # nothing happens on the UI thread
            await pilot.press("a")  # approve the plan; the loop then handles the message
            assert await wait_for(pilot, lambda: app.pending and app.pending[0].kind == "replan")
            await pilot.press("a")  # the removal needs approval under the default policy
            assert await wait_for(pilot, lambda: not app.thread.is_alive())
            await pilot.press("q")

    asyncio.run(drive())
    assert [m for _, m in calls] == ["skip b"]
    assert calls[0][0].detail["user_message"] == "skip b"
    assert orch.status is RunStatus.COMPLETED and set(orch.graph.nodes) == {"a"}
    replan_prompts = [c["argv"][c["argv"].index("-p") + 1] for c in fake_claude.calls()
                      if "replanning checkpoint" in c["argv"][c["argv"].index("-p") + 1]]
    assert len(replan_prompts) == 1 and "skip b" in replan_prompts[0]
    orch.store.close()


def test_message_to_halted_run_resumes_it(git_repo, fake_claude):
    fake_claude.set([
        plan(node("a")),
        {"match": "replanning checkpoint", "payload": ok("nothing to change", changes=[])},
        work("a"),
    ])
    orch = make_orch(git_repo)
    calls = spy_replans(orch)

    async def drive():
        app = OrchApp(orch, lambda: orch.start("make a"), prompt="make a")
        async with app.run_test() as pilot:
            assert await wait_for(pilot, lambda: app.pending)
            await pilot.press("d")  # deny the plan: the run halts and its thread ends
            assert await wait_for(pilot, lambda: not app.thread.is_alive())
            assert orch.status is RunStatus.HALTED
            first = app.thread
            await pilot.press("m", *"go ahead", "enter")
            assert app.thread is not first
            assert await wait_for(pilot, lambda: not app.thread.is_alive())
            await pilot.press("q")

    asyncio.run(drive())
    assert [m for _, m in calls] == ["go ahead"]
    assert orch.status is RunStatus.COMPLETED
    orch.store.close()


def test_message_after_completion_is_rejected(git_repo, fake_claude):
    fake_claude.set([plan(node("a")), work("a")])
    orch = make_orch(git_repo)
    orch.bus.subscribe(lambda e: orch.gate.on_user_decision(e.approval_id, True), ApprovalRequested)

    async def drive():
        app = OrchApp(orch, lambda: orch.start("make a"))
        async with app.run_test() as pilot:
            assert await wait_for(pilot, lambda: app.thread and not app.thread.is_alive()
                                  and orch.status is RunStatus.COMPLETED)
            await pilot.press("m", *"more", "enter")
            assert app.messages_sent == [] and orch.pending_messages() == 0
            await pilot.press("escape", "q")

    asyncio.run(drive())
    orch.store.close()


def test_send_message_is_queued_and_drained_by_run_loop(git_repo, fake_claude):
    """Orchestrator level: user messages bypass max_replans but still count as replans."""
    fake_claude.set([
        plan(node("a")),
        {"match": "replanning checkpoint", "payload": ok("no change", changes=[])},
        work("a"),
    ])
    orch = make_orch(git_repo, max_replans=0)
    orch.bus.subscribe(lambda e: orch.gate.on_user_decision(e.approval_id, True), ApprovalRequested)
    calls = spy_replans(orch)
    assert orch.send_message("   ") is False
    assert orch.send_message(" first ") and orch.send_message("second")
    assert orch.pending_messages() == 2
    orch.start("make a")
    assert [m for _, m in calls] == ["first", "second"]
    assert orch.pending_messages() == 0
    assert orch.status is RunStatus.COMPLETED and orch.run.replans_used == 2
    # automatic replans are still bounded by max_replans
    assert orch.request_replan(ReplanTrigger("automatic")) is False
    orch.store.close()
