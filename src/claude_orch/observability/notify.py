"""Push notifications for anything that blocks a run (Adapter pattern).

Backends never raise into the orchestrator: every failure is caught and logged
(without the webhook URL, which may embed a secret topic or token).
"""

from __future__ import annotations

import json
import logging
import platform
import shutil
import subprocess
import threading
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import NotificationConfig
from ..events import ApprovalRequested, Event, EventBus, RunCompleted
from .format import summarize_approval

log = logging.getLogger(__name__)


@dataclass
class ApprovalNotice:
    run_id: str
    title: str
    body: str
    approval_id: str | None = None
    kind: str = "info"
    urgent: bool = True


class NotificationBackend(ABC):
    name = "backend"

    @abstractmethod
    def send(self, notice: ApprovalNotice) -> None: ...


class DesktopBackend(NotificationBackend):
    name = "desktop"

    def send(self, notice: ApprovalNotice) -> None:
        title = f"claude-orch: {notice.title}"
        if shutil.which("notify-send"):
            urgency = "critical" if notice.urgent else "normal"
            subprocess.run(
                ["notify-send", "-a", "claude-orch", "-u", urgency, title, notice.body],
                check=True, capture_output=True, timeout=10,
            )
        elif platform.system() == "Darwin" and shutil.which("osascript"):
            script = f"display notification {json.dumps(notice.body)} with title {json.dumps(title)}"
            subprocess.run(["osascript", "-e", script], check=True, capture_output=True, timeout=10)
        else:
            raise RuntimeError("no desktop notifier available (install notify-send)")


class WebhookBackend(NotificationBackend):
    """ntfy-compatible: POSTs the body as text with Title/Priority/Tags headers."""

    name = "webhook"

    def __init__(self, url: str, headers: dict[str, str] | None = None, timeout_s: float = 10) -> None:
        self._url = url
        self.headers = dict(headers or {})
        self.timeout_s = timeout_s

    def __repr__(self) -> str:  # never leak the URL
        return "WebhookBackend(<redacted>)"

    def send(self, notice: ApprovalNotice) -> None:
        headers = {
            "Title": f"claude-orch: {notice.title}"[:250],
            "Priority": "high" if notice.urgent else "default",
            "Tags": "robot" if not notice.urgent else "warning,robot",
            "Content-Type": "text/plain; charset=utf-8",
            **self.headers,
        }
        # header values must be latin-1 encodable
        headers = {k: v.encode("latin-1", "replace").decode("latin-1") for k, v in headers.items()}
        req = urllib.request.Request(self._url, data=notice.body.encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:  # noqa: S310
            if resp.status >= 400:
                raise RuntimeError(f"webhook returned HTTP {resp.status}")


def backends_from_config(cfg: NotificationConfig) -> list[NotificationBackend]:
    backends: list[NotificationBackend] = []
    if cfg.desktop:
        backends.append(DesktopBackend())
    if cfg.webhook_url:
        backends.append(WebhookBackend(cfg.webhook_url, cfg.webhook_headers))
    return backends


#: max characters of readable summary in a notification body (desktop
#: notifiers and phone push services truncate long bodies badly)
SUMMARY_LIMIT = 600


def _short(kind: str, title: str, payload: dict[str, Any], limit: int = SUMMARY_LIMIT) -> str:
    """Readable approval summary (same text as the TUI/console), line-truncated."""
    return summarize_approval(kind, title, payload, limit)


class NotificationService:
    """EventBus observer fanning blocking events out to every backend."""

    def __init__(
        self, backends: list[NotificationBackend], bus: EventBus, repo_path: Path | None = None,
        background: bool = True,
    ) -> None:
        self.backends = backends
        self.repo_path = repo_path
        self.background = background
        bus.subscribe(self._on_event)

    def _on_event(self, event: Event) -> None:
        if isinstance(event, ApprovalRequested):
            repo = f" --repo {self.repo_path}" if self.repo_path else ""
            body = (
                f"{_short(event.kind, event.title, event.payload)}\n\n"
                f"approve: claude-orch approve {event.approval_id}{repo}\n"
                f"deny:    claude-orch approve {event.approval_id} --deny{repo}"
            )
            self.notify(ApprovalNotice(event.run_id, event.title, body, event.approval_id, event.kind))
        elif isinstance(event, RunCompleted):
            self.notify(ApprovalNotice(event.run_id, "run completed", f"run {event.run_id} finished", urgent=False))

    def notify(self, notice: ApprovalNotice) -> None:
        if self.background:
            threading.Thread(target=self._deliver, args=(notice,), daemon=True).start()
        else:
            self._deliver(notice)

    def _deliver(self, notice: ApprovalNotice) -> None:
        for backend in self.backends:
            try:
                backend.send(notice)
            except Exception as e:  # noqa: BLE001 - a channel failure must never block the run
                log.warning("%s notification failed: %s", backend.name, type(e).__name__)
