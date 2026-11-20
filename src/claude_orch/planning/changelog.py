"""Append-only log of applied GraphChange commands, with rollback."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .changes import GraphChange
    from .graph import Graph


class ChangeLog:
    def __init__(self) -> None:
        self.entries: list["GraphChange"] = []

    def append(self, change: "GraphChange") -> None:
        self.entries.append(change)

    def load(self, change: "GraphChange") -> None:
        """Restore an already-applied change from persistence (no re-apply)."""
        self.entries.append(change)

    def __len__(self) -> int:
        return len(self.entries)

    @property
    def checkpoint(self) -> int:
        """A point that ``rollback_to`` can later return to."""
        return len(self.entries)

    def rollback_to(self, point: int, graph: "Graph") -> list["GraphChange"]:
        """Revert every change after ``point`` (newest first). Returns the reverted changes."""
        if not 0 <= point <= len(self.entries):
            raise ValueError(f"invalid checkpoint {point}")
        reverted: list["GraphChange"] = []
        while len(self.entries) > point:
            change = self.entries.pop()
            change.revert(graph)
            reverted.append(change)
        return reverted
