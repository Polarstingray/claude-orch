"""SessionRunner: Template Method base for every headless Claude Code invocation.

``run(context)`` is fixed: build_command -> invoke -> parse_output. Concrete
runners (worker, planner, conflict resolver) override prompt construction and
result interpretation only; ``invoke`` is the single choke point that applies
the permission tier's tool restrictions.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..types import PermissionTier
from .cli import ClaudeCli, Invocation, OutputCallback, RawOutput

SESSION_STATUSES = ("success", "failure", "needs_input")
INFRA_FAILURE = "infrastructure_failure"

# The output contract every node session must satisfy (design section 3.1.2).
RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": list(SESSION_STATUSES)},
        "summary": {"type": "string"},
        "artifact_paths": {"type": "array", "items": {"type": "string"}},
        "self_report": {"type": "object"},
        "requested_tier": {"type": "string", "enum": [t.value for t in PermissionTier]},
    },
    "required": ["status", "summary", "artifact_paths", "self_report"],
}


@dataclass
class SessionContext:
    run_id: str
    cwd: Path
    tier: PermissionTier
    task: str = ""
    node_id: str | None = None
    role_name: str = ""
    role_prompt: str = ""
    dependency_summary: str = ""
    artifacts_dir: Path | None = None
    max_budget_usd: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    on_output: OutputCallback | None = None


@dataclass
class SessionResult:
    status: str
    summary: str = ""
    artifact_paths: list[str] = field(default_factory=list)
    self_report: dict[str, Any] = field(default_factory=dict)
    requested_tier: PermissionTier | None = None
    tokens: int = 0
    cost_usd: float = 0.0
    duration_s: float = 0.0
    error: str | None = None
    stderr: str = ""
    result_text: str = ""

    @property
    def infrastructure_failure(self) -> bool:
        return self.status == INFRA_FAILURE

    @property
    def succeeded(self) -> bool:
        return self.status == "success"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "summary": self.summary,
            "artifact_paths": self.artifact_paths,
            "self_report": self.self_report,
            "requested_tier": self.requested_tier.value if self.requested_tier else None,
            "tokens": self.tokens,
            "cost_usd": self.cost_usd,
            "duration_s": round(self.duration_s, 3),
            "error": self.error,
        }


def usage_tokens(envelope: dict[str, Any]) -> int:
    usage = envelope.get("usage") or {}
    keys = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return int(sum(int(usage.get(k) or 0) for k in keys))


_FENCE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.S)


def extract_payload(envelope: dict[str, Any]) -> dict[str, Any] | None:
    """Find the structured result object in a claude result envelope."""
    so = envelope.get("structured_output")
    if isinstance(so, dict):
        return so
    text = envelope.get("result")
    if isinstance(text, dict):
        return text
    if not isinstance(text, str):
        return None
    candidates = [text.strip()]
    m = _FENCE.search(text)
    if m:
        candidates.insert(0, m.group(1))
    first, last = text.find("{"), text.rfind("}")
    if 0 <= first < last:
        candidates.append(text[first:last + 1])
    for c in candidates:
        try:
            obj = json.loads(c)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


class SessionRunner(ABC):
    """Template Method base. Subclasses implement build_command / parse_payload."""

    output_schema: dict[str, Any] = RESULT_SCHEMA

    def __init__(
        self, cli: ClaudeCli, model: str | None = None, timeout_s: float | None = None
    ) -> None:
        self.cli = cli
        self.model = model
        self.timeout_s = timeout_s

    # --- hooks ---------------------------------------------------------
    @abstractmethod
    def build_command(self, context: SessionContext) -> str:
        """Render the final prompt string."""

    def system_prompt(self, context: SessionContext) -> str | None:
        return context.role_prompt or None

    def effective_tier(self, context: SessionContext) -> PermissionTier:
        return context.tier

    def validate_payload(self, payload: dict[str, Any]) -> str | None:
        """Return an error message if the payload breaks the contract."""
        status = payload.get("status")
        if status not in SESSION_STATUSES:
            return f"invalid or missing status: {status!r}"
        if not isinstance(payload.get("summary", ""), str):
            return "summary must be a string"
        if not isinstance(payload.get("artifact_paths", []), list):
            return "artifact_paths must be a list"
        if not isinstance(payload.get("self_report", {}), dict):
            return "self_report must be an object"
        return None

    # --- fixed steps ---------------------------------------------------
    def invoke(self, command: str, tier: PermissionTier, context: SessionContext) -> RawOutput:
        add_dirs = [context.artifacts_dir] if context.artifacts_dir else []
        inv = Invocation(
            prompt=command, tier=tier, cwd=context.cwd,
            system_prompt=self.system_prompt(context), json_schema=self.output_schema,
            add_dirs=add_dirs, model=self.model, max_budget_usd=context.max_budget_usd,
            timeout_s=self.timeout_s,
        )
        return self.cli.run(inv, on_output=context.on_output)

    def parse_output(self, raw: RawOutput) -> SessionResult:
        env = raw.envelope or {}
        base = SessionResult(
            status=INFRA_FAILURE, tokens=usage_tokens(env),
            cost_usd=float(env.get("total_cost_usd") or 0.0), duration_s=raw.duration_s,
            stderr=raw.stderr[-4000:],
            result_text=env.get("result") if isinstance(env.get("result"), str) else "",
        )
        if not raw.ok:
            base.error = raw.error or (
                f"claude exited with code {raw.exit_code}" if raw.exit_code != 0
                else "no result message in claude output"
            )
            return base
        if env.get("is_error"):
            base.error = f"claude reported an error: {env.get('subtype') or base.result_text[:300]}"
            return base
        payload = extract_payload(env)
        if payload is None:
            base.error = "session output did not contain a JSON result object"
            return base
        err = self.validate_payload(payload)
        if err:
            base.error = f"malformed session output: {err}"
            return base
        req = payload.get("requested_tier")
        try:
            base.requested_tier = PermissionTier(req) if req else None
        except ValueError:
            base.requested_tier = None
        base.status = payload["status"]
        base.summary = payload.get("summary", "")
        base.artifact_paths = [str(p) for p in payload.get("artifact_paths", [])]
        base.self_report = dict(payload.get("self_report", {}))
        return base

    def run(self, context: SessionContext) -> SessionResult:
        command = self.build_command(context)
        raw = self.invoke(command, self.effective_tier(context), context)
        return self.parse_output(raw)
