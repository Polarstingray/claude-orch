"""Textual TUI: an in-process EventBus observer.

Panes: graph/node status table, the running session's streamed output, a log,
and a blocking approval panel. The orchestrator runs in a background thread;
events are marshalled onto the UI thread with ``call_from_thread``. The only
way the TUI feeds back into the run is ``ApprovalGate.on_user_decision`` (the
same entry point as ``claude-orch approve``) and ``Orchestrator.stop``.
"""

from __future__ import annotations

import json
import threading
from typing import TYPE_CHECKING, Callable

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import DataTable, Footer, Header, RichLog, Static

from ..events import (
    ApprovalRequested,
    ApprovalResolved,
    Event,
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
)

if TYPE_CHECKING:
    from ..orchestrator import Orchestrator

STATUS_STYLE = {
    "pending": "dim",
    "running": "bold yellow",
    "verifying": "yellow",
    "success": "bold green",
    "failed": "red",
    "awaiting_approval": "bold magenta",
    "cancelled": "strike dim",
}


class OrchApp(App):
    CSS = """
    #top { height: 2fr; }
    #graph { width: 2fr; border: round $accent; }
    #output { width: 3fr; border: round $accent; }
    #log { height: 1fr; border: round $accent; }
    #approval { height: auto; max-height: 50%; border: double $warning; padding: 0 1; display: none; }
    #approval.visible { display: block; }
    #status { height: 1; padding: 0 1; background: $boost; }
    """
    BINDINGS = [
        Binding("a", "approve", "Approve"),
        Binding("d", "deny", "Deny"),
        Binding("q", "quit_run", "Pause & quit"),
    ]

    def __init__(self, orch: "Orchestrator", runner: Callable[[], object], title: str = "claude-orch") -> None:
        super().__init__()
        self.orch = orch
        self.runner = runner
        self.title = title
        self.pending: list[ApprovalRequested] = []
        self.current_node: str | None = None
        self.thread: threading.Thread | None = None
        self.error: BaseException | None = None

    # --- layout --------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("starting…", id="status")
        with Vertical():
            with VerticalScroll(id="approval"):
                yield Static("", id="approval-body")
            with Horizontal(id="top"):
                yield DataTable(id="graph", cursor_type="row", zebra_stripes=True)
                yield RichLog(id="output", wrap=True, markup=False, max_lines=5000)
            yield RichLog(id="log", wrap=True, markup=False, max_lines=2000)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#graph", DataTable)
        table.add_columns("node", "role", "tier", "status", "tries", "deps")
        self.query_one("#graph").border_title = "graph"
        self.query_one("#output").border_title = "session output"
        self.query_one("#log").border_title = "log"
        self.query_one("#approval").border_title = "approval required — [a]pprove / [d]eny"
        self._ui_thread = threading.get_ident()
        self.orch.bus.subscribe(self._from_thread)
        self.thread = threading.Thread(target=self._run, name="orchestrator", daemon=True)
        self.thread.start()
        self.set_interval(1.0, self._refresh_status)

    def _run(self) -> None:
        try:
            self.runner()
        except BaseException as e:  # noqa: BLE001 - surface in the UI rather than die silently
            self.error = e
            self.call_from_thread(self._log, f"orchestrator error: {type(e).__name__}: {e}", "error")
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

    def _refresh_status(self) -> None:
        o = self.orch
        if o.run is None:
            return
        cost = o.budget.run_total_usd if o.budget else 0.0
        ceiling = o.budget.run_ceiling_usd if o.budget else None
        budget = f"${cost:.3f}" + (f" / ${ceiling:.2f}" if ceiling else "")
        done = sum(1 for n in list(o.graph.nodes.values()) if n.status.value == "success")
        self.query_one("#status", Static).update(
            f"run {o.run.run_id}  •  {o.run.status}  •  {done}/{len(o.graph)} nodes  •  "
            f"{budget}  •  branch {o.run.integration_branch or '-'}"
            + (f"  •  {len(self.pending)} pending approval(s)" if self.pending else "")
        )

    def _show_approval(self) -> None:
        panel = self.query_one("#approval")
        if not self.pending:
            panel.remove_class("visible")
            return
        req = self.pending[0]
        payload = {k: v for k, v in req.payload.items() if k != "handled"}
        if "attempts" in payload:
            payload["attempts"] = [
                {"n": a.get("attempt_number"), "status": a.get("final_status"),
                 "detail": (a.get("verification_result") or {}).get("detail")}
                for a in payload["attempts"]
            ]
        body = Text()
        body.append(f"[{req.kind}] {req.title}\n", style="bold")
        body.append(f"id: {req.approval_id}\n", style="dim")
        body.append(json.dumps(payload, indent=2, default=str)[:6000])
        self.query_one("#approval-body", Static).update(body)
        panel.add_class("visible")

    def _on_finished(self) -> None:
        self._refresh_graph()
        self._refresh_status()
        status = self.orch.run.status if self.orch.run else "?"
        self._log(f"orchestrator stopped ({status}). press q to exit.", "info")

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

    def action_approve(self) -> None:
        self._decide(True)

    def action_deny(self) -> None:
        self._decide(False)

    def action_quit_run(self) -> None:
        self.orch.stop()
        self.exit()
