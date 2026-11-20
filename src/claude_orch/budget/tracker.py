"""BudgetTracker + CostLedger: per-node and run-level cost enforcement."""

from __future__ import annotations

from dataclasses import dataclass

from ..persistence import CostEntry, StateStore


class CostLedger:
    """In-memory view of the append-only cost_ledger table (write-through)."""

    def __init__(self, store: StateStore, run_id: str, entries: list[CostEntry] | None = None) -> None:
        self.store = store
        self.run_id = run_id
        self.entries: list[CostEntry] = list(entries or [])

    def append(self, node_id: str | None, tokens: int, cost_usd: float) -> CostEntry:
        entry = CostEntry(self.run_id, node_id, int(tokens), float(cost_usd))
        self.store.append_cost_entry(entry)  # persisted before it counts
        self.entries.append(entry)
        return entry


@dataclass
class CeilingStatus:
    exceeded: bool
    scope: str | None = None  # "run" | "node"
    spent_usd: float = 0.0
    ceiling_usd: float | None = None

    def describe(self) -> str:
        if not self.exceeded:
            return "within budget"
        return f"{self.scope} budget exceeded: ${self.spent_usd:.4f} of ${self.ceiling_usd:.4f}"


class BudgetTracker:
    def __init__(
        self,
        store: StateStore,
        run_id: str,
        run_ceiling_usd: float | None,
        node_ceiling_usd: float | None = None,
        entries: list[CostEntry] | None = None,
    ) -> None:
        self.run_ceiling_usd = run_ceiling_usd
        self.node_ceiling_usd = node_ceiling_usd
        self.ledger = CostLedger(store, run_id, entries)
        self.run_total_usd = 0.0
        self.run_tokens = 0
        self.node_totals_usd: dict[str, float] = {}
        for e in self.ledger.entries:
            self._accumulate(e.node_id, e.tokens, e.cost_usd)

    def _accumulate(self, node_id: str | None, tokens: int, cost: float) -> None:
        self.run_total_usd += cost
        self.run_tokens += tokens
        if node_id is not None:
            self.node_totals_usd[node_id] = self.node_totals_usd.get(node_id, 0.0) + cost

    def record_usage(self, node_id: str | None, tokens: int, cost_usd: float) -> None:
        self.ledger.append(node_id, tokens, cost_usd)
        self._accumulate(node_id, tokens, cost_usd)

    def node_total(self, node_id: str) -> float:
        return self.node_totals_usd.get(node_id, 0.0)

    def check_ceiling(self, node_id: str | None = None) -> CeilingStatus:
        """Called after every subprocess invocation. Exceeding either ceiling halts the run."""
        if self.run_ceiling_usd is not None and self.run_total_usd >= self.run_ceiling_usd:
            return CeilingStatus(True, "run", self.run_total_usd, self.run_ceiling_usd)
        if node_id is not None and self.node_ceiling_usd is not None:
            spent = self.node_total(node_id)
            if spent >= self.node_ceiling_usd:
                return CeilingStatus(True, "node", spent, self.node_ceiling_usd)
        return CeilingStatus(False, spent_usd=self.run_total_usd, ceiling_usd=self.run_ceiling_usd)

    def remaining_for(self, node_id: str | None = None) -> float | None:
        """Headroom to pass as ``--max-budget-usd`` to the next session."""
        caps = []
        if self.run_ceiling_usd is not None:
            caps.append(self.run_ceiling_usd - self.run_total_usd)
        if node_id is not None and self.node_ceiling_usd is not None:
            caps.append(self.node_ceiling_usd - self.node_total(node_id))
        return max(min(caps), 0.0) if caps else None

    def raise_ceiling(self, scope: str, new_ceiling_usd: float) -> None:
        """Used when a human approves continuing past a budget halt."""
        if scope == "run":
            self.run_ceiling_usd = new_ceiling_usd
        else:
            self.node_ceiling_usd = new_ceiling_usd
