"""Activity indicator: phase tracking, console spinner (TTY / non-TTY) and TUI status bar."""

import asyncio
import io
import threading
from types import SimpleNamespace

from claude_orch import config as cfgmod
from claude_orch.cli import _console_observer
from claude_orch.events import (
    ApprovalRequested,
    ApprovalResolved,
    EventBus,
    LogLine,
    PhaseEnded,
    PhaseStarted,
    RunCompleted,
    SessionOutput,
    phase,
    phase_label,
)
from claude_orch.observability.activity import CLEAR_LINE, SPINNER_FRAMES, ActivityTracker, ConsoleSpinner
from claude_orch.planning import Graph

R = "run1"


class FakeTTY(io.StringIO):
    def isatty(self):
        return True


def test_phase_labels():
    assert phase_label("planning") == "planning"
    assert phase_label("node", "api") == "running node api"
    assert phase_label("verification", "api") == "verifying api"
    assert phase_label("merging", "api") == "merging api"
    assert phase_label("conflict_resolution", "api") == "resolving merge conflict for api"
    assert PhaseStarted(R, phase="node", node_id="x").label == "running node x"


def test_phase_context_manager_pairs_events_even_on_error():
    bus, seen = EventBus(), []
    bus.subscribe(seen.append)
    try:
        with phase(bus, R, "node", "a"):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert [type(e) for e in seen] == [PhaseStarted, PhaseEnded]
    assert seen[1].phase == "node" and seen[1].node_id == "a"
    with phase(None, R, "node"):  # no bus: no-op
        pass


def test_tracker_shows_until_output_and_clears_on_end():
    t = ActivityTracker()
    assert t.label is None and t.render(0) == ""
    t.on_event(PhaseStarted(R, phase="node", node_id="a"))
    assert t.label == "running node a"
    assert t.render(1) == f"{SPINNER_FRAMES[1]} running node a…"
    t.on_event(SessionOutput(R, node_id="a", text="hello"))
    assert t.label is None and not t.active  # output arrived: hide
    t.on_event(PhaseEnded(R, phase="node", node_id="a"))
    t.on_event(PhaseStarted(R, phase="verification", node_id="a"))
    assert t.label == "verifying a"
    t.on_event(PhaseEnded(R, phase="verification", node_id="a"))
    assert t.label is None


def test_tracker_nested_phases_approvals_and_completion():
    # synthetic nesting: the orchestrator ends "merging" before "conflict_resolution"
    # starts, but the tracker must still handle nested phases correctly
    t = ActivityTracker()
    t.on_event(PhaseStarted(R, phase="merging", node_id="a"))
    t.on_event(PhaseStarted(R, phase="conflict_resolution", node_id="a"))
    assert t.label == "resolving merge conflict for a"
    t.on_event(PhaseEnded(R, phase="conflict_resolution", node_id="a"))
    assert t.label == "merging a"
    t.on_event(ApprovalRequested(R, approval_id="x", kind="escalation", title="t"))
    assert t.label is None  # waiting on a human, not working
    t.on_event(ApprovalResolved(R, approval_id="x", approved=True))
    assert t.label == "merging a"
    t.on_event(RunCompleted(R))
    assert t.label is None


def _cfg(tmp_path):
    return cfgmod.from_dict({"budget": {"run_ceiling_usd": 1}}, repo_path=tmp_path)


def test_console_spinner_disabled_when_not_a_tty(tmp_path):
    out = io.StringIO()  # not a TTY
    spinner = ConsoleSpinner(out, interval=0.01)
    assert not spinner.enabled
    with spinner:
        assert spinner._thread is None  # no drawing thread at all
        show = _console_observer(_cfg(tmp_path), spinner)
        show(PhaseStarted(R, phase="planning"))
        spinner.draw()
        show(LogLine(R, message="hello"))
        show(PhaseEnded(R, phase="planning"))
    text = out.getvalue()
    assert "\r" not in text and "\x1b" not in text
    assert not any(f in text for f in SPINNER_FRAMES)
    assert "planning…" not in text


def test_cli_spinner_uses_stdout_isatty(monkeypatch):
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert not ConsoleSpinner().enabled
    monkeypatch.setattr("sys.stdout", FakeTTY())
    assert ConsoleSpinner().enabled


def test_console_spinner_on_tty_redraws_and_never_splits_log_lines(tmp_path):
    out = FakeTTY()
    spinner = ConsoleSpinner(out)
    assert spinner.enabled
    show = _console_observer(_cfg(tmp_path), spinner)
    show(PhaseStarted(R, phase="node", node_id="a"))
    spinner.draw()
    assert out.getvalue() == CLEAR_LINE + f"{SPINNER_FRAMES[0]} running node a…"

    import contextlib
    with contextlib.redirect_stdout(out):  # print() inside the observer goes to `out`
        show(LogLine(R, message="hello"))
    # the spinner line was erased before the log line was printed
    assert out.getvalue().endswith(f"running node a…{CLEAR_LINE}[info] hello\n")
    spinner.draw()
    assert out.getvalue().endswith(f"[info] hello\n{CLEAR_LINE}{SPINNER_FRAMES[1]} running node a…")

    with contextlib.redirect_stdout(out):
        show(SessionOutput(R, node_id="a", text="working on it"))
    before = out.getvalue()
    spinner.draw()  # output arrived: nothing more to draw
    assert out.getvalue() == before and before.endswith("a | working on it\n")


def test_console_spinner_thread_animates_and_stops_clean():
    out = FakeTTY()
    spinner = ConsoleSpinner(out, interval=0.01)
    drawn = threading.Event()
    spinner.on_event(PhaseStarted(R, phase="planning"))
    orig = spinner.draw

    def draw():
        orig()
        if out.getvalue().count("planning…") >= 2:
            drawn.set()
    spinner.draw = draw
    with spinner:
        assert drawn.wait(2)
    assert out.getvalue().endswith(CLEAR_LINE)  # stop() erases the spinner line


def test_tui_status_bar_animates_phase_and_clears_on_output():
    from claude_orch.observability.tui import OrchApp

    bus = EventBus()
    release = threading.Event()
    orch = SimpleNamespace(
        bus=bus, budget=None, graph=Graph(), stop=release.set,
        run=SimpleNamespace(run_id=R, status="running", integration_branch="orch/run1"),
    )

    def runner():
        bus.publish(PhaseStarted(R, phase="node", node_id="a"))
        release.wait(10)

    async def drive():
        app = OrchApp(orch, runner)
        async with app.run_test() as pilot:
            for _ in range(100):
                await pilot.pause(0.05)
                if app.activity.active:
                    break
            assert "running node a…" in app.activity_text()
            first = app.activity_text()
            await pilot.pause(0.3)
            assert app.activity_text() != first  # the timer advanced the frame
            status = str(app.query_one("#status").render())
            assert "running node a…" in status and "run run1" in status
            bus.publish(SessionOutput(R, node_id="a", text="out"))
            await pilot.pause(0.2)
            assert app.activity_text() == ""
            assert "running node a" not in str(app.query_one("#status").render())
            release.set()
            await pilot.press("q")

    asyncio.run(drive())
