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
class PlanningConfig:
    max_nodes: int = 8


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
    planning: PlanningConfig = field(default_factory=PlanningConfig)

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

    pl = data.get("planning", {})
    cfg.planning = PlanningConfig()
    if "max_nodes" in pl:
        try:
            cfg.planning.max_nodes = int(pl["max_nodes"])
        except (TypeError, ValueError) as e:
            raise ConfigError("planning.max_nodes must be an integer") from e
        if cfg.planning.max_nodes < 1:
            raise ConfigError("planning.max_nodes must be >= 1")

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


GLOBAL_CONFIG_NAME = "config.toml"
REPO_CONFIG_NAME = "claude-orch.toml"
EXAMPLE_CONFIG_NAME = "claude-orch.example.toml"


def global_config_path() -> Path:
    """``$XDG_CONFIG_HOME/claude-orch/config.toml``, else ``~/.config/claude-orch/config.toml``."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "claude-orch" / GLOBAL_CONFIG_NAME


def example_config_text() -> str:
    """The example config shipped as package data."""
    from importlib.resources import files

    return files(__package__).joinpath(EXAMPLE_CONFIG_NAME).read_text(encoding="utf-8")


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return ``base`` overridden key by key by ``override``; tables merge recursively."""
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"invalid TOML in {path}: {e}") from e


def load(path: Path | str | None = None, repo_path: Path | None = None) -> Config:
    """Load layered config.

    The global config (:func:`global_config_path`) is the baseline. ``path``, or
    if omitted ``claude-orch.toml`` (or ``.claude-orch/config.toml``) in the repo,
    overrides it key by key. CLI flags are applied on top by the caller.
    """
    repo = Path(repo_path or Path.cwd()).resolve()
    data: dict[str, Any] = {}
    global_path = global_config_path()
    if global_path.is_file():
        data = _read_toml(global_path)
    candidates = [Path(path)] if path else [repo / REPO_CONFIG_NAME, repo / STATE_DIR_NAME / "config.toml"]
    for candidate in candidates:
        if candidate.is_file():
            data = deep_merge(data, _read_toml(candidate))
            break
        if path:
            raise ConfigError(f"config file not found: {candidate}")
    return from_dict(data, repo_path=repo)
