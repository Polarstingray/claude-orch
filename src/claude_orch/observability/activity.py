"""Activity indicator: a "working…" spinner while a phase runs with no output yet.

``ActivityTracker`` is a pure state machine fed with bus events; it says which
label (if any) should currently be animated. The TUI drives it from a Textual
timer; ``ConsoleSpinner`` draws it on a TTY from a background thread with
carriage-return redraws, and never draws when the stream is not a terminal.
"""

from __future__ import annotations

import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import IO, Iterator

from ..events import (
    ApprovalRequested,
    ApprovalResolved,
    Event,
    PhaseEnded,
    PhaseStarted,
    RunCompleted,
    RunHalted,
    SessionOutput,
    phase_label,
)

SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
CLEAR_LINE = "\r\x1b[K"


@dataclass
class _Frame:
    phase: str
    node_id: str | None
    has_output: bool = False


class ActivityTracker:
    """Tracks the active phase stack and whether it has produced output yet.

    Phases are kept on a stack so nested phases are handled (the innermost one
    is shown), although the current call sites run them one after another
    (merging ends before conflict resolution starts). Session output hides the indicator until the phase ends.
    A pending approval, a halt or completion also hides it.
    """

    def __init__(self) -> None:
        self._stack: list[_Frame] = []
        self._pending_approvals: set[str] = set()

    def on_event(self, event: Event) -> None:
        if isinstance(event, PhaseStarted):
            self._stack.append(_Frame(event.phase, event.node_id))
        elif isinstance(event, PhaseEnded):
            for i in range(len(self._stack) - 1, -1, -1):
                f = self._stack[i]
                if f.phase == event.phase and f.node_id == event.node_id:
                    del self._stack[i:]
                    break
        elif isinstance(event, SessionOutput):
            if self._stack:
                self._stack[-1].has_output = True
        elif isinstance(event, ApprovalRequested):
            self._pending_approvals.add(event.approval_id)
        elif isinstance(event, ApprovalResolved):
            self._pending_approvals.discard(event.approval_id)
        elif isinstance(event, (RunHalted, RunCompleted)):
            self._stack.clear()

    @property
    def phase(self) -> str | None:
        return self._stack[-1].phase if self._stack else None

    @property
    def label(self) -> str | None:
        """What to animate now, or ``None`` when the indicator should be hidden."""
        if not self._stack or self._pending_approvals:
            return None
        top = self._stack[-1]
        if top.has_output:
            return None
        return phase_label(top.phase, top.node_id)

    @property
    def active(self) -> bool:
        return self.label is not None

    def render(self, tick: int) -> str:
        """``"⠙ running node api…"`` for animation frame ``tick``; ``""`` when idle."""
        label = self.label
        if label is None:
            return ""
        return f"{SPINNER_FRAMES[tick % len(SPINNER_FRAMES)]} {label}…"


def _is_tty(stream: IO[str]) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


class ConsoleSpinner:
    """Carriage-return spinner for ``--no-tui`` output.

    Disabled (writes nothing, starts no thread) unless the stream is a TTY.
    All console printing must go through ``printing()``, which erases the
    spinner line under the same lock the drawing thread uses, so a log line is
    never interleaved with a spinner frame.
    """

    def __init__(self, stream: IO[str] | None = None, interval: float = 0.1,
                 enabled: bool | None = None) -> None:
        self.stream = stream if stream is not None else sys.stdout
        self.enabled = _is_tty(self.stream) if enabled is None else enabled
        self.interval = interval
        self.tracker = ActivityTracker()
        self.lock = threading.RLock()
        self._drawn = False
        self._tick = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- lifecycle -----------------------------------------------------
    def start(self) -> "ConsoleSpinner":
        if self.enabled and self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="spinner", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        with self.lock:
            self._clear()

    def __enter__(self) -> "ConsoleSpinner":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # --- events / printing --------------------------------------------
    def on_event(self, event: Event) -> None:
        with self.lock:
            self.tracker.on_event(event)
            if not self.tracker.active:
                self._clear()

    @contextmanager
    def printing(self) -> Iterator[None]:
        """Hold the lock and erase the spinner line while normal output is printed."""
        with self.lock:
            self._clear()
            yield

    # --- drawing -------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.draw()

    def draw(self) -> None:
        if not self.enabled:
            return
        with self.lock:
            text = self.tracker.render(self._tick)
            self._tick += 1
            if not text:
                self._clear()
                return
            self.stream.write(CLEAR_LINE + text)
            self.stream.flush()
            self._drawn = True

    def _clear(self) -> None:
        if self._drawn:
            self.stream.write(CLEAR_LINE)
            self.stream.flush()
            self._drawn = False
