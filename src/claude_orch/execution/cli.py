"""Low-level ``claude -p`` subprocess wrapper.

Runs the CLI with ``--output-format stream-json`` so the running session's
output can be streamed to observers, and captures the final ``result`` message
as the envelope (same shape as ``--output-format json``).
"""

from __future__ import annotations

import json
import logging
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..types import PermissionTier

log = logging.getLogger(__name__)

READ_TOOLS = ["Read", "Grep", "Glob"]
WRITE_TOOLS = ["Edit", "Write", "NotebookEdit"]
SHELL_TOOLS = ["Bash"]

TIER_TOOLS: dict[PermissionTier, list[str]] = {
    PermissionTier.READ_ONLY: READ_TOOLS,
    PermissionTier.WRITE: READ_TOOLS + WRITE_TOOLS,
    PermissionTier.SHELL: READ_TOOLS + WRITE_TOOLS + SHELL_TOOLS,
}


def tools_for_tier(tier: PermissionTier) -> list[str]:
    return list(TIER_TOOLS[tier])


@dataclass
class Invocation:
    prompt: str
    tier: PermissionTier
    cwd: Path
    system_prompt: str | None = None
    json_schema: dict[str, Any] | None = None
    add_dirs: list[Path] = field(default_factory=list)
    model: str | None = None
    max_budget_usd: float | None = None
    timeout_s: float | None = None


@dataclass
class RawOutput:
    exit_code: int
    envelope: dict[str, Any] | None
    stderr: str
    transcript: list[dict[str, Any]]
    duration_s: float
    timed_out: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and self.envelope is not None and not self.timed_out


OutputCallback = Callable[[str], None]


def build_argv(claude_bin: str, inv: Invocation) -> list[str]:
    tools = tools_for_tier(inv.tier)
    argv = [
        *shlex.split(claude_bin),
        "-p", inv.prompt,
        "--output-format", "stream-json",
        "--verbose",
        # Hard restriction: only the tier's tools exist in the session at all,
        # they are pre-approved, and anything else is denied without prompting.
        "--tools", ",".join(tools),
        "--allowedTools", ",".join(tools),
        "--permission-mode", "dontAsk",
        "--no-session-persistence",
    ]
    if inv.system_prompt:
        argv += ["--append-system-prompt", inv.system_prompt]
    if inv.json_schema is not None:
        argv += ["--json-schema", json.dumps(inv.json_schema)]
    for d in inv.add_dirs:
        argv += ["--add-dir", str(d)]
    if inv.model:
        argv += ["--model", inv.model]
    if inv.max_budget_usd is not None:
        argv += ["--max-budget-usd", f"{max(inv.max_budget_usd, 0.0):.4f}"]
    return argv


def describe_message(msg: dict[str, Any]) -> str | None:
    """Turn a stream-json message into a human-readable line for the TUI."""
    mtype = msg.get("type")
    if mtype == "assistant":
        parts: list[str] = []
        for block in (msg.get("message") or {}).get("content", []) or []:
            if block.get("type") == "text" and block.get("text"):
                parts.append(block["text"].strip())
            elif block.get("type") == "tool_use":
                inp = block.get("input") or {}
                hint = inp.get("file_path") or inp.get("command") or inp.get("pattern") or ""
                parts.append(f"[{block.get('name')}] {str(hint)[:120]}".rstrip())
        return "\n".join(p for p in parts if p) or None
    if mtype == "result":
        return f"[result] {msg.get('subtype', '')}".strip()
    return None


class ClaudeCli:
    def __init__(self, claude_bin: str = "claude") -> None:
        self.claude_bin = claude_bin

    def run(self, inv: Invocation, on_output: OutputCallback | None = None) -> RawOutput:
        argv = build_argv(self.claude_bin, inv)
        start = time.monotonic()
        try:
            proc = subprocess.Popen(
                argv, cwd=str(inv.cwd), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
            )
        except OSError as e:
            return RawOutput(-1, None, "", [], 0.0, error=f"failed to start claude: {e}")

        stderr_chunks: list[str] = []
        t_err = threading.Thread(
            target=lambda: stderr_chunks.append(proc.stderr.read() if proc.stderr else ""),
            daemon=True,
        )
        t_err.start()

        timed_out = threading.Event()
        timer = None
        if inv.timeout_s:
            def _kill() -> None:
                timed_out.set()
                proc.kill()
            timer = threading.Timer(inv.timeout_s, _kill)
            timer.daemon = True
            timer.start()

        transcript: list[dict[str, Any]] = []
        envelope: dict[str, Any] | None = None
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                if on_output:
                    on_output(line)
                continue
            if not isinstance(msg, dict):
                continue
            transcript.append(msg)
            if msg.get("type") == "result":
                envelope = msg
            if on_output:
                text = describe_message(msg)
                if text:
                    try:
                        on_output(text)
                    except Exception:  # noqa: BLE001
                        log.exception("output callback failed")
        code = proc.wait()
        if timer:
            timer.cancel()
        t_err.join(5)
        return RawOutput(
            exit_code=code, envelope=envelope, stderr="".join(stderr_chunks),
            transcript=transcript, duration_s=time.monotonic() - start,
            timed_out=timed_out.is_set(),
            error="session timed out" if timed_out.is_set() else None,
        )
