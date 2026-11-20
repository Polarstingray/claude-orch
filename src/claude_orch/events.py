"""Observer-pattern event bus and the run events published on it.

Subscribers (TUI, notifications, the orchestrator itself) receive events
synchronously; a subscriber exception is logged and never propagated back into
the publisher's control flow.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Event:
    run_id: str
    at: str = field(default_factory=_now, kw_only=True)


@dataclass
class RunStatusChanged(Event):
    status: str


@dataclass
class GraphUpdated(Event):
    """Graph structure or a node status changed; observers should re-read the graph."""


@dataclass
class NodeStarted(Event):
    node_id: str
    attempt_number: int


@dataclass
class NodeSucceeded(Event):
    node_id: str
    summary: str = ""


@dataclass
class NodeFailed(Event):
    node_id: str
    reason: str = ""
    mismatch: bool = False


@dataclass
class VerificationMismatch(Event):
    node_id: str
    detail: str = ""


@dataclass
class ApprovalRequested(Event):
    approval_id: str
    kind: str
    title: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class ApprovalResolved(Event):
    approval_id: str
    approved: bool


@dataclass
class RunHalted(Event):
    reason: str


@dataclass
class RunCompleted(Event):
    pass


@dataclass
class SessionOutput(Event):
    """A chunk of output from the currently running session."""

    node_id: str
    text: str


@dataclass
class LogLine(Event):
    message: str
    level: str = "info"


Subscriber = Callable[[Event], None]


class EventBus:
    def __init__(self) -> None:
        self._subscribers: list[tuple[type[Event], Subscriber]] = []
        self._lock = threading.Lock()

    def subscribe(self, subscriber: Subscriber, event_type: type[Event] = Event) -> None:
        with self._lock:
            self._subscribers.append((event_type, subscriber))

    def unsubscribe(self, subscriber: Subscriber) -> None:
        with self._lock:
            self._subscribers = [(t, s) for t, s in self._subscribers if s is not subscriber]

    def publish(self, event: Event) -> None:
        with self._lock:
            targets = [s for t, s in self._subscribers if isinstance(event, t)]
        for sub in targets:
            try:
                sub(event)
            except Exception:  # noqa: BLE001 - subscribers must never break the loop
                log.exception("event subscriber %r failed on %s", sub, type(event).__name__)
