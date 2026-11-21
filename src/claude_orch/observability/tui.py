"""Textual TUI: an in-process EventBus observer.

Panes: a header with the run's initial prompt, graph/node status table, the
running session's streamed output, a log, a blocking approval panel, and a text
input. The orchestrator runs in a background thread; events are marshalled onto
the UI thread with ``call_from_thread``. The TUI feeds back into the run only
through thread-safe entry points: ``ApprovalGate.on_user_decision`` (the same
as ``claude-orch approve``), ``Orchestrator.send_message`` (a queue drained by
the run loop) and ``Orchestrator.stop``.

Without a ``runner`` the app is interactive: the input asks for the task, and
the run starts (via ``start(prompt)``) once it is submitted and, if
``preflight`` returns a warning, confirmed. Afterwards the same input sends
follow-up messages, each of which becomes a replanning round.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any, Callable

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Header, Input, RichLog, Static

from ..events import (
    ApprovalRequested,
    ApprovalResolved,
    Event,
    GraphUpdated,
    LogLine,
    NodeFailed,
    NodeStarted,
    NodeSucceeded,
    PhaseEnded,
    PhaseStarted,
    RunCompleted,
    RunHalted,
    RunStatusChanged,
    SessionOutput,
    VerificationMismatch,
)
from .activity import ActivityTracker
from .format import format_payload, kind_label, raw_payload_json

if TYPE_CHECKING:
    from ..orchestrator import Orchestrator

ACTIVITY_INTERVAL_S = 0.1  # spinner frame interval in the status bar
SUMMARY_TITLE = "run completed — press q to exit"
APPROVAL_TITLE = "approval required — [a]pprove / [d]eny / [r]aw JSON"
APPROVAL_TITLE_RAW = "approval required (raw payload) — [a]pprove / [d]eny / [r]eadable"
PROMPT_TITLE = "task"
TASK_PLACEHOLDER = "Describe the task and press Enter to start the run"
MESSAGE_PLACEHOLDER = "Message the planner (m to focus, Enter to send, Esc to leave)"
NO_PROMPT = "(no task yet — type it below and press Enter)"

# preflight(prompt) -> (notes to log, confirmation question or None)
Preflight = Callable[[str], "tuple[list[str], str | None]"]


def _compact_attempts(payload: dict[str, Any]) -> dict[str, Any]:
    """Raw payload with the (large) attempt history reduced to number/status/detail."""
    payload = dict(payload)
    if isinstance(payload.get("attempts"), list):
        payload["attempts"] = [
            {"n": a.get("attempt_number"), "status": a.get("final_status"),
             "detail": (a.get("verification_result") or {}).get("detail")}
            if isinstance(a, dict) else a
            for a in payload["attempts"]
        ]
    return payload


STATUS_STYLE = {
    "pending": "dim",
    "running": "bold yellow",
    "verifying": "yellow",
    "success": "bold green",
    "failed": "red",
    "awaiting_approval": "bold magenta",
    "cancelled": "strike dim",
}


class ConfirmScreen(ModalScreen[bool]):
    """Yes/No dialog shown before a run starts (e.g. uncommitted-file warnings)."""

    DEFAULT_CSS = """
    ConfirmScreen { align: center middle; }
    #confirm-box { width: 90; max-width: 95%; height: auto; max-height: 90%;
                   border: double $warning; background: $surface; padding: 1 2; }
    #confirm-message { height: auto; margin-bottom: 1; }
    #confirm-buttons { height: auto; align-horizontal: right; }
    #confirm-buttons Button { margin-left: 2; }
    """
    BINDINGS = [
        Binding("y", "answer(True)", "Continue"),
        Binding("n", "answer(False)", "Cancel"),
        Binding("escape", "answer(False)", "Cancel", show=False),
    ]

    def __init__(self, message: str, title: str = "continue?") -> None:
        super().__init__()
        self.message = message
        self.box_title = title

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box"):
            yield Static(Text(self.message), id="confirm-message")
            with Horizontal(id="confirm-buttons"):
                yield Button("Cancel [n]", id="confirm-no", variant="default")
                yield Button("Continue [y]", id="confirm-yes", variant="warning")

    def on_mount(self) -> None:
        self.query_one("#confirm-box").border_title = self.box_title
        self.query_one("#confirm-no", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm-yes")

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)


class OrchApp(App):
    CSS = """
    #top { height: 2fr; }
    #graph { width: 2fr; border: round $accent; }
    #output { width: 3fr; border: round $accent; }
    #log { height: 1fr; border: round $accent; }
    #approval { height: auto; max-height: 50%; border: double $warning; padding: 0 1; display: none; }
    #approval.visible { display: block; }
    #summary { height: auto; max-height: 60%; border: double $success; padding: 0 1; display: none; }
    #summary.visible { display: block; }
    #status { height: 1; padding: 0 1; background: $boost; }
    #prompt-header { height: auto; max-height: 8; border: round $primary; padding: 0 1; }
    #input { height: 3; }
    """
    BINDINGS = [
        Binding("a", "approve", "Approve"),
        Binding("d", "deny", "Deny"),
        Binding("r", "toggle_raw", "Raw JSON"),
        Binding("m", "focus_input", "Message"),
        Binding("q", "quit_run", "Pause & quit"),
        Binding("escape", "leave_input", "Leave input", show=False),
    ]

    def __init__(
        self, orch: "Orchestrator", runner: Callable[[], object] | None, title: str = "claude-orch",
        confirm: str | None = None, notes: list[str] | None = None, prompt: str | None = None,
        start: Callable[[str], object] | None = None, preflight: Preflight | None = None,
    ) -> None:
        super().__init__()
        self.orch = orch
        self.runner = runner
        self.title = title
        self.confirm = confirm          # if set, ask before starting the run
        self.notes = list(notes or [])  # shown in the log pane at start-up
        self.cancelled = False          # the user declined ``confirm``
        self.prompt = prompt            # the run's initial prompt (header pane)
        self.start_run = start          # interactive mode: start(prompt) runs the orchestrator
        self.preflight = preflight      # interactive mode: checks on the submitted prompt
        self.awaiting_task = runner is None  # the input asks for the task, no run yet
        self.messages_sent: list[str] = []
        self._started = False           # bus subscription and timers are set up
        self.pending: list[ApprovalRequested] = []
        self.show_raw = False           # approval panel shows the raw JSON payload
        self.current_node: str | None = None
        self.activity = ActivityTracker()  # "working…" indicator state
        self._activity_tick = 0
        self._activity_shown = False
        self.thread: threading.Thread | None = None
        self.error: BaseException | None = None
        self.summary_text: str | None = None  # completion overview, once the run completed

    # --- layout --------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static(Text(self.prompt or NO_PROMPT), id="prompt-header")
        yield Static("starting…", id="status")
        with Vertical():
            with VerticalScroll(id="summary"):
                yield Static("", id="summary-body")
            with VerticalScroll(id="approval"):
                yield Static("", id="approval-body")
            with Horizontal(id="top"):
                yield DataTable(id="graph", cursor_type="row", zebra_stripes=True)
                yield RichLog(id="output", wrap=True, markup=False, max_lines=5000)
            yield RichLog(id="log", wrap=True, markup=False, max_lines=2000)
        yield Input(placeholder=TASK_PLACEHOLDER if self.awaiting_task else MESSAGE_PLACEHOLDER, id="input")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#graph", DataTable)
        table.add_columns("node", "role", "tier", "status", "tries", "deps")
        self.query_one("#graph").border_title = "graph"
        self.query_one("#output").border_title = "session output"
        self.query_one("#log").border_title = "log"
        self.query_one("#approval").border_title = APPROVAL_TITLE
        self.query_one("#summary").border_title = SUMMARY_TITLE
        self.query_one("#prompt-header").border_title = PROMPT_TITLE
        self._ui_thread = threading.get_ident()
        for note in self.notes:
            self._log(note, "warning")
        if self.awaiting_task:
            self.query_one("#status", Static).update("waiting for a task…")
            self.query_one("#input", Input).focus()
            return
        self.query_one("#graph").focus()  # keep a/d/r/q bindings live; `m` focuses the input
        if self.confirm:
            self.query_one("#status", Static).update("waiting for confirmation…")
            self.push_screen(ConfirmScreen(self.confirm, "uncommitted / out-of-repo files"),
                             self._on_confirm)
            return
        self._start_runner()

    def _on_confirm(self, proceed: bool | None) -> None:
        if proceed:
            self._start_runner()
        elif self.start_run is not None:  # interactive: back to editing the task
            self._log("not started; edit the task and press Enter again (ctrl+q quits)", "warning")
            inp = self.query_one("#input", Input)
            inp.value = self.prompt or ""
            self.prompt = None
            self._set_prompt_header()
            self.awaiting_task = True
            inp.placeholder = TASK_PLACEHOLDER
            self.query_one("#status", Static).update("waiting for a task…")
            inp.focus()
        else:
            self.cancelled = True
            self.exit()

    def _start_runner(self) -> None:
        """Start ``self.runner`` on a fresh orchestrator thread."""
        if not self._started:
            self._started = True
            self.orch.bus.subscribe(self._from_thread)
            self.set_interval(1.0, self._refresh_status)
            self.set_interval(ACTIVITY_INTERVAL_S, self._tick_activity)
        self.error = None  # an earlier attempt's error no longer describes this run
        self.thread =threading.Thread(target=self._run, name="orchestrator", daemon=True)
        self.thread.start()

    # --- prompt and follow-up input -------------------------------------
    def prompt_text(self) -> str:
        """The run's initial prompt: as given, else from the orchestrator's run record."""
        if self.prompt:
            return self.prompt
        run = self.orch.run
        return run.prompt if run is not None and run.prompt else ""

    def _set_prompt_header(self) -> None:
        self.query_one("#prompt-header", Static).update(Text(self.prompt_text() or NO_PROMPT))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if not text:
            self.bell()
            return
        event.input.value = ""
        if self.awaiting_task:
            self._submit_task(text)
        else:
            self._send_message(text)

    def _submit_task(self, prompt: str) -> None:
        """Interactive mode: the user submitted the task; check it, then start the run."""
        assert self.start_run is not None
        self.awaiting_task = False
        self.prompt = prompt
        self._set_prompt_header()
        inp = self.query_one("#input", Input)
        inp.placeholder = MESSAGE_PLACEHOLDER
        self.query_one("#graph").focus()
        start = self.start_run
        self.runner = lambda: start(prompt)
        question: str | None = None
        if self.preflight is not None:
            try:
                notes, question = self.preflight(prompt)
            except Exception as e:  # noqa: BLE001 - a failed check must not kill the UI
                notes, question = [f"could not check the prompt's files: {e}"], None
            for note in notes:
                self._log(note, "warning")
        if question:
            self.query_one("#status", Static).update("waiting for confirmation…")
            self.push_screen(ConfirmScreen(question, "uncommitted / out-of-repo files"), self._on_confirm)
            return
        self._start_runner()

    def _send_message(self, text: str) -> None:
        """Follow-up message: queue it for the orchestrator loop (thread-safe)."""
        o = self.orch
        running = self.thread is not None and self.thread.is_alive()
        status = o.run.status if o.run is not None else None
        if not running and status not in ("paused", "halted"):
            why = "the run has completed" if status == "completed" else "no run is active"
            self._log(f"message not sent: {why}", "warning")
            return
        o.send_message(text)
        self.messages_sent.append(text)
        self._log(f"you: {text}", "info")
        if running:
            when = "after the pending approval" if self.pending else "at the next safe point"
            self._log(f"message queued; the planner will consider it {when}", "info")
        else:  # stopped (paused/halted): resume the run, which handles the message first
            run_id = o.run.run_id
            o.cancel.clear()
            self.runner = lambda: o.resume(run_id)
            self._log(f"resuming run {run_id} to handle the message", "info")
            self._start_runner()
        self.query_one("#graph").focus()

    def action_focus_input(self) -> None:
        self.query_one("#input", Input).focus()

    def action_leave_input(self) -> None:
        if self.focused is self.query_one("#input"):
            self.query_one("#graph").focus()

    def _run(self) -> None:
        try:
            self.runner()
        except BaseException as e:  # noqa: BLE001 - surface in the UI rather than die silently
            self.error = e
            try:
                self.call_from_thread(self._log, f"orchestrator error: {type(e).__name__}: {e}", "error")
            except Exception:  # noqa: BLE001 - app already gone; the CLI reports self.error
                pass
        finally:
            try:
                self.call_from_thread(self._on_finished)
            except Exception:  # noqa: BLE001 - app already gone
                pass

    def _from_thread(self, event: Event) -> None:
        if threading.get_ident() == getattr(self, "_ui_thread", None):
            self._on_event(event)  # published from the UI itself (e.g. an approval keypress)
            return
        try:
            self.call_from_thread(self._on_event, event)
        except Exception:  # noqa: BLE001 - app not running (yet / anymore)
            pass

    # --- event handling -----------------------------------------------
    def _on_event(self, event: Event) -> None:
        self.activity.on_event(event)
        if not self.prompt and self.orch.run is not None and self.orch.run.prompt:
            self.prompt = self.orch.run.prompt
            self._set_prompt_header()
        if isinstance(event, (PhaseStarted, PhaseEnded)):
            self._refresh_status()
            return
        if isinstance(event, SessionOutput):
            out = self.query_one("#output", RichLog)
            if event.node_id != self.current_node:
                self.current_node = event.node_id
                out.write(Text(f"── {event.node_id} ──", style="bold cyan"))
            out.write(event.text)
            return
        if isinstance(event, LogLine):
            self._log(event.message, event.level)
        elif isinstance(event, NodeStarted):
            self.query_one("#output", RichLog).write(
                Text(f"── {event.node_id} (attempt {event.attempt_number}) ──", style="bold cyan"))
            self.current_node = event.node_id
        elif isinstance(event, NodeSucceeded):
            self._log(f"✔ {event.node_id}: {event.summary[:200]}", "info")
        elif isinstance(event, NodeFailed):
            self._log(f"✘ {event.node_id}: {event.reason[:300]}", "warning")
        elif isinstance(event, VerificationMismatch):
            self._log(f"⚠ MISMATCH {event.node_id}: {event.detail}", "error")
        elif isinstance(event, ApprovalRequested):
            self.pending.append(event)
            self._show_approval()
            self.bell()
        elif isinstance(event, ApprovalResolved):
            self.pending = [p for p in self.pending if p.approval_id != event.approval_id]
            self._log(f"approval {event.approval_id}: {'approved' if event.approved else 'denied'}", "info")
            self._show_approval()
        elif isinstance(event, RunHalted):
            self._log(f"run paused: {event.reason}", "warning")
        elif isinstance(event, RunCompleted):
            self._log("run completed", "info")
        if isinstance(event, (GraphUpdated, NodeStarted, NodeSucceeded, NodeFailed, RunStatusChanged)):
            self._refresh_graph()
        self._refresh_status()

    def _log(self, message: str, level: str = "info") -> None:
        style = {"warning": "yellow", "error": "bold red"}.get(level, "")
        self.query_one("#log", RichLog).write(Text(message, style=style))

    def _refresh_graph(self) -> None:
        table = self.query_one("#graph", DataTable)
        try:
            nodes = list(self.orch.graph.topological_order())
        except Exception:  # noqa: BLE001 - graph mid-mutation on the other thread
            return
        table.clear()
        for n in nodes:
            tier = n.permission_tier.value
            if n.requested_tier and n.requested_tier > n.permission_tier:
                tier += f"→{n.requested_tier.value}"
            table.add_row(
                n.id, n.role.name, tier,
                Text(n.status.value, style=STATUS_STYLE.get(n.status.value, "")),
                str(len(n.attempts)), ",".join(n.dependencies),
            )

    def activity_text(self) -> str:
        """Current spinner frame + phase label (``""`` when nothing should animate)."""
        return self.activity.render(self._activity_tick)

    def _tick_activity(self) -> None:
        """Timer callback: advance the spinner; redraw only while it is (or was) visible."""
        self._activity_tick += 1
        if self.activity.active or self._activity_shown:
            self._refresh_status()

    def _refresh_status(self) -> None:
        o = self.orch
        if o.run is None:
            return
        cost = o.budget.run_total_usd if o.budget else 0.0
        ceiling = o.budget.run_ceiling_usd if o.budget else None
        budget = f"${cost:.3f}" + (f" / ${ceiling:.2f}" if ceiling else "")
        done = sum(1 for n in list(o.graph.nodes.values()) if n.status.value == "success")
        activity = self.activity_text()
        self._activity_shown = bool(activity)
        self.query_one("#status", Static).update(
            (f"{activity}  •  " if activity else "") +
            f"run {o.run.run_id}  •  {o.run.status}  •  {done}/{len(o.graph)} nodes  •  "
            f"{budget}  •  branch {o.run.integration_branch or '-'}"
            + (f"  •  {len(self.pending)} pending approval(s)" if self.pending else "")
        )

    def _show_approval(self) -> None:
        panel = self.query_one("#approval")
        if not self.pending:
            panel.remove_class("visible")
            return
        self.query_one("#approval-body", Static).update(self.approval_text())
        panel.add_class("visible")

    def approval_text(self) -> Text:
        """The approval panel's content for the oldest pending request."""
        body = Text()
        if not self.pending:
            return body
        req = self.pending[0]
        body.append(f"[{kind_label(req.kind, req.payload)}] {req.title}\n", style="bold")
        body.append(f"id: {req.approval_id}\n\n", style="dim")
        if self.show_raw:
            body.append(raw_payload_json(_compact_attempts(req.payload), limit=6000))
        else:
            body.append(format_payload(req.kind, req.payload))
        if len(self.pending) > 1:
            body.append(f"\n\n(+{len(self.pending) - 1} more pending)", style="dim")
        return body

    def _on_finished(self) -> None:
        self._refresh_graph()
        self._refresh_status()
        status = self.orch.run.status if self.orch.run else "?"
        if status == "completed":
            self._show_summary()
        left = self.orch.pending_messages()
        if left:
            self._log(f"{left} message(s) were not handled before the run stopped", "warning")
        hint = "; send a message to resume it" if status in ("paused", "halted") else ""
        self._log(f"orchestrator stopped ({status}). press q to exit{hint}.", "info")

    def _show_summary(self) -> None:
        """Fill and reveal the completion pane (built from the store and git)."""
        from .summary import completion_summary_text

        o = self.orch
        try:
            self.summary_text = completion_summary_text(o.store, o.run.run_id, o.config.repo_path)
        except Exception as e:  # noqa: BLE001 - never crash the UI over the report
            self._log(f"could not build completion summary: {type(e).__name__}: {e}", "warning")
            return
        self.query_one("#summary-body", Static).update(Text(self.summary_text))
        self.query_one("#summary").add_class("visible")

    # --- actions -------------------------------------------------------
    def _decide(self, approved: bool) -> None:
        if not self.pending:
            self.bell()
            return
        req = self.pending[0]
        try:
            self.orch.gate.on_user_decision(req.approval_id, approved)
        except (ValueError, KeyError) as e:  # already resolved elsewhere
            self.pending.pop(0)
            self._log(str(e), "warning")
            self._show_approval()
        except Exception as e:  # noqa: BLE001 - e.g. database locked: keep the request, retry later
            self._log(f"could not record the decision ({type(e).__name__}: {e}); try again", "error")

    def action_approve(self) -> None:
        self._decide(True)

    def action_deny(self) -> None:
        self._decide(False)

    def action_toggle_raw(self) -> None:
        if not self.pending:  # nothing to show; don't silently flip the next approval to raw
            self.bell()
            return
        self.show_raw = not self.show_raw
        self.query_one("#approval").border_title = APPROVAL_TITLE_RAW if self.show_raw else APPROVAL_TITLE
        self._show_approval()

    def action_quit_run(self) -> None:
        self.orch.stop()
        self.exit()
