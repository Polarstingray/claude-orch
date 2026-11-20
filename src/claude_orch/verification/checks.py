"""VerificationCheck strategies: the baseline set plus planner-defined custom checks."""

from __future__ import annotations

import re
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..execution.session import SessionResult
from ..planning.node import Node


@dataclass
class VerifyEnv:
    """Where to look when independently checking a node's work."""

    workdir: Path
    base_ref: str | None = None
    artifacts_dir: Path | None = None
    timeout_s: float = 600


@dataclass
class CheckOutcome:
    name: str
    passed: bool
    detail: str = ""
    skipped: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail, "skipped": self.skipped}


class VerificationCheck(ABC):
    name: str = "check"

    @abstractmethod
    def check(self, node: Node, result: SessionResult, env: VerifyEnv) -> CheckOutcome: ...


def _git(workdir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=workdir, capture_output=True, text=True)


class ArtifactExistsCheck(VerificationCheck):
    """Every artifact the session claims to have produced must exist on disk."""

    name = "artifact_exists"

    def check(self, node: Node, result: SessionResult, env: VerifyEnv) -> CheckOutcome:
        missing = []
        for p in result.artifact_paths:
            path = Path(p)
            candidates = [path] if path.is_absolute() else [env.workdir / path]
            if env.artifacts_dir and not path.is_absolute():
                candidates.append(env.artifacts_dir / path)
            if not any(c.exists() for c in candidates):
                missing.append(p)
        if env.artifacts_dir and not (env.artifacts_dir / "result.json").is_file():
            missing.append("result.json")
        if missing:
            return CheckOutcome(self.name, False, f"missing artifacts: {', '.join(missing)}")
        return CheckOutcome(self.name, True, f"{len(result.artifact_paths)} declared artifact(s) present")


class GitDiffNonEmptyCheck(VerificationCheck):
    """A node expected to change the repo must leave a non-empty diff."""

    name = "git_diff_non_empty"

    def check(self, node: Node, result: SessionResult, env: VerifyEnv) -> CheckOutcome:
        if not node.expects_change:
            return CheckOutcome(self.name, True, "no change expected", skipped=True)
        status = _git(env.workdir, "status", "--porcelain")
        if status.returncode != 0:
            return CheckOutcome(self.name, False, f"git status failed: {status.stderr.strip()}")
        if status.stdout.strip():
            return CheckOutcome(self.name, True, "working tree has changes")
        if env.base_ref:
            ahead = _git(env.workdir, "rev-list", "--count", f"{env.base_ref}..HEAD")
            if ahead.returncode == 0 and int(ahead.stdout.strip() or 0) > 0:
                return CheckOutcome(self.name, True, "branch has new commits")
        return CheckOutcome(self.name, False, "expected changes but the diff is empty")


_ERROR_PATTERNS = re.compile(
    r"Traceback \(most recent call last\)|Unhandled(?:Promise)?Rejection|"
    r"uncaught exception|^panic: |Segmentation fault|FATAL ERROR",
    re.I | re.M,
)


class NoUncaughtErrorsCheck(VerificationCheck):
    """The session's own logs must not show an uncaught error/crash."""

    name = "no_uncaught_errors"

    def check(self, node: Node, result: SessionResult, env: VerifyEnv) -> CheckOutcome:
        if result.infrastructure_failure:
            return CheckOutcome(self.name, False, result.error or "infrastructure failure")
        m = _ERROR_PATTERNS.search(result.stderr or "")
        if m:
            start = max(m.start() - 200, 0)
            return CheckOutcome(self.name, False, "error in session log: " + result.stderr[start:m.end() + 300])
        return CheckOutcome(self.name, True, "no uncaught errors in session log")


@dataclass
class CustomCheck(VerificationCheck):
    """A planner-defined shell command run in the node's worktree; exit 0 passes.

    Commands come from the plan, which a human approves before any custom check
    can enter the graph (see ApprovalGate).
    """

    command: str
    description: str = ""
    name: str = field(default="custom")

    def check(self, node: Node, result: SessionResult, env: VerifyEnv) -> CheckOutcome:
        label = f"{self.name}: {self.description or self.command}"
        try:
            proc = subprocess.run(
                self.command, shell=True, cwd=env.workdir, capture_output=True, text=True,
                timeout=env.timeout_s,
            )
        except subprocess.TimeoutExpired:
            return CheckOutcome(label, False, f"timed out after {env.timeout_s}s")
        out = (proc.stdout + proc.stderr)[-2000:]
        return CheckOutcome(label, proc.returncode == 0, f"exit {proc.returncode}\n{out}".strip())


BASELINE_CHECKS: tuple[type[VerificationCheck], ...] = (
    ArtifactExistsCheck, GitDiffNonEmptyCheck, NoUncaughtErrorsCheck,
)


def checks_for(node: Node) -> list[VerificationCheck]:
    checks: list[VerificationCheck] = [cls() for cls in BASELINE_CHECKS]
    for spec in node.checks:
        if spec.get("kind", "command") == "command" and spec.get("command"):
            checks.append(CustomCheck(spec["command"], spec.get("description", "")))
    return checks
