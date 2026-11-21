"""VerificationEngine: reconciles a node's self-report with independent checks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..events import PHASE_VERIFICATION, EventBus, phase
from ..execution.session import SessionResult
from ..planning.node import Node
from .checks import CheckOutcome, VerificationCheck, VerifyEnv, checks_for


@dataclass
class VerificationResult:
    passed: bool
    mismatch: bool
    self_status: str
    independent_passed: bool
    outcomes: list[CheckOutcome] = field(default_factory=list)
    detail: str = ""

    @property
    def failed_checks(self) -> list[CheckOutcome]:
        return [o for o in self.outcomes if not o.passed]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "mismatch": self.mismatch,
            "self_status": self.self_status,
            "independent_passed": self.independent_passed,
            "outcomes": [o.to_dict() for o in self.outcomes],
            "detail": self.detail,
        }


class VerificationEngine:
    """Runs every check for a node and compares the aggregate with the self-report.

    ``passed`` requires both the self-report and the independent checks to say
    success. ``mismatch`` is set when the two disagree; it is reported
    distinctly from an ordinary failure (where both agree the node failed).
    """

    def __init__(
        self, check_factory: Callable[[Node], list[VerificationCheck]] = checks_for,
        bus: EventBus | None = None,
    ) -> None:
        self.check_factory = check_factory
        self.bus = bus  # if set, verify(run_id=...) publishes a "verification" phase

    def verify(
        self, node: Node, result: SessionResult, env: VerifyEnv, run_id: str | None = None,
    ) -> VerificationResult:
        bus = self.bus if run_id else None
        with phase(bus, run_id or "", PHASE_VERIFICATION, node.id):
            return self._verify(node, result, env)

    def _verify(self, node: Node, result: SessionResult, env: VerifyEnv) -> VerificationResult:
        if result.infrastructure_failure:
            return VerificationResult(
                passed=False, mismatch=False, self_status=result.status,
                independent_passed=False,
                outcomes=[CheckOutcome("session", False, result.error or "infrastructure failure")],
                detail=f"infrastructure failure: {result.error}",
            )
        outcomes: list[CheckOutcome] = []
        for check in self.check_factory(node):
            try:
                outcomes.append(check.check(node, result, env))
            except Exception as e:  # noqa: BLE001 - a broken check is a failed check
                outcomes.append(CheckOutcome(getattr(check, "name", "check"), False, f"check raised: {e}"))
        independent = all(o.passed for o in outcomes)
        self_ok = result.status == "success"
        mismatch = self_ok != independent
        if self_ok and independent:
            detail = "self-report and independent checks agree: success"
        elif mismatch and self_ok:
            failed = ", ".join(o.name for o in outcomes if not o.passed)
            detail = f"MISMATCH: node reported success but independent checks failed ({failed})"
        elif mismatch:
            detail = f"MISMATCH: node reported {result.status} but independent checks passed"
        else:
            detail = f"node reported {result.status} and independent checks failed"
        return VerificationResult(
            passed=self_ok and independent, mismatch=mismatch, self_status=result.status,
            independent_passed=independent, outcomes=outcomes, detail=detail,
        )
