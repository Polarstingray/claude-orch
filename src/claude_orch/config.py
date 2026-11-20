"""File-based run configuration (TOML).

Every policy knob the design calls configurable lives here: approval policy per
change type, retry ceiling, budgets, notification backends, and the claude CLI
binary/model.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .types import ChangeType, Decision

DEFAULT_APPROVAL_POLICY: dict[ChangeType, Decision] = {
    ChangeType.ADD_NODE: Decision.AUTO_APPLY,
    ChangeType.CHANGE_EDGE: Decision.AUTO_APPLY,
    ChangeType.REMOVE_NODE: Decision.REQUIRE_APPROVAL,
    ChangeType.CHANGE_ROLE: Decision.REQUIRE_APPROVAL,
    ChangeType.CHANGE_PERMISSION: Decision.REQUIRE_APPROVAL,
}

STATE_DIR_NAME = ".claude-orch"


class ConfigError(ValueError):
    pass


@dataclass
class BudgetConfig:
    run_ceiling_usd: float | None = None
    node_ceiling_usd: float | None = None


@dataclass
class NotificationConfig:
    desktop: bool = True
    webhook_url: str | None = None
    webhook_headers: dict[str, str] = field(default_factory=dict)


@dataclass
class Config:
    repo_path: Path = field(default_factory=Path.cwd)
    claude_bin: str = "claude"
    model: str | None = None
    retry_ceiling: int = 3
    max_replans: int = 5
    session_timeout_s: int = 3600
    approval_poll_interval_s: float = 2.0
    approval_policy: dict[ChangeType, Decision] = field(
        default_factory=lambda: dict(DEFAULT_APPROVAL_POLICY)
    )
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    notifications: NotificationConfig = field(default_factory=NotificationConfig)

    @property
    def state_dir(self) -> Path:
        return self.repo_path / STATE_DIR_NAME

    @property
    def db_path(self) -> Path:
        return self.state_dir / "state.db"

    def require_runnable(self) -> None:
        """A run may only start once the run-level budget ceiling is set."""
        if self.budget.run_ceiling_usd is None:
            raise ConfigError(
                "budget.run_ceiling_usd must be set before a run can start"
            )
        if self.retry_ceiling < 1:
            raise ConfigError("retry_ceiling must be >= 1")


def _parse_policy(raw: dict[str, Any]) -> dict[ChangeType, Decision]:
    policy = dict(DEFAULT_APPROVAL_POLICY)
    for key, value in raw.items():
        try:
            ct = ChangeType(key)
        except ValueError as e:
            raise ConfigError(f"unknown change type in approval_policy: {key!r}") from e
        try:
            policy[ct] = Decision(value)
        except ValueError as e:
            raise ConfigError(
                f"approval_policy.{key} must be 'auto_apply' or 'require_approval'"
            ) from e
    return policy


def from_dict(data: dict[str, Any], repo_path: Path | None = None) -> Config:
    cfg = Config()
    if repo_path is not None:
        cfg.repo_path = Path(repo_path).resolve()
    elif "repo_path" in data:
        cfg.repo_path = Path(data["repo_path"]).expanduser().resolve()

    for key in ("claude_bin", "model"):
        if key in data:
            setattr(cfg, key, data[key])
    for key in ("retry_ceiling", "max_replans", "session_timeout_s"):
        if key in data:
            setattr(cfg, key, int(data[key]))
    if "approval_poll_interval_s" in data:
        cfg.approval_poll_interval_s = float(data["approval_poll_interval_s"])

    cfg.approval_policy = _parse_policy(data.get("approval_policy", {}))

    b = data.get("budget", {})
    cfg.budget = BudgetConfig(
        run_ceiling_usd=float(b["run_ceiling_usd"]) if "run_ceiling_usd" in b else None,
        node_ceiling_usd=float(b["node_ceiling_usd"]) if "node_ceiling_usd" in b else None,
    )

    n = data.get("notifications", {})
    cfg.notifications = NotificationConfig(
        desktop=bool(n.get("desktop", True)),
        webhook_url=n.get("webhook_url"),
        webhook_headers=dict(n.get("webhook_headers", {})),
    )

    env_bin = os.environ.get("CLAUDE_ORCH_CLAUDE_BIN")
    if env_bin:
        cfg.claude_bin = env_bin
    return cfg


def load(path: Path | str | None = None, repo_path: Path | None = None) -> Config:
    """Load config from ``path``; if omitted, look for ``claude-orch.toml`` in the repo."""
    repo = Path(repo_path or Path.cwd()).resolve()
    candidates = [Path(path)] if path else [repo / "claude-orch.toml", repo / STATE_DIR_NAME / "config.toml"]
    for candidate in candidates:
        if candidate.is_file():
            with open(candidate, "rb") as fh:
                return from_dict(tomllib.load(fh), repo_path=repo)
        if path:
            raise ConfigError(f"config file not found: {candidate}")
    return from_dict({}, repo_path=repo)
