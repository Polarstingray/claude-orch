"""Context passing between nodes (design section 3.1.3).

Primary channel: artifacts on disk under a run-scoped directory.
Supplementary: the orchestrator reads dependency artifacts and synthesizes a
condensed prompt section (raw transcripts are never forwarded).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

RESULT_FILE = "result.json"
MAX_SUMMARY_CHARS = 6000
MAX_ARTIFACT_PREVIEW = 1500


class ArtifactManager:
    def __init__(self, state_dir: Path, run_id: str) -> None:
        self.root = Path(state_dir) / "runs" / run_id / "artifacts"

    def node_dir(self, node_id: str) -> Path:
        d = self.root / node_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def result_path(self, node_id: str) -> Path:
        return self.node_dir(node_id) / RESULT_FILE

    def write_result(self, node_id: str, result: dict[str, Any]) -> Path:
        """Persist the node's structured result as its authoritative artifact."""
        p = self.result_path(node_id)
        p.write_text(json.dumps(result, indent=2))
        return p

    def read_result(self, node_id: str) -> dict[str, Any] | None:
        p = self.root / node_id / RESULT_FILE
        if not p.is_file():
            return None
        try:
            return json.loads(p.read_text())
        except (OSError, json.JSONDecodeError):
            return None

    def resolve(self, node_id: str, path: str, cwd: Path | None = None) -> Path:
        """Resolve an artifact path reported by a session (absolute, or relative to cwd/node dir)."""
        p = Path(path)
        if p.is_absolute():
            return p
        if cwd is not None and (cwd / p).exists():
            return cwd / p
        return self.node_dir(node_id) / p


def _preview(path: Path) -> str:
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return ""
    if len(text) > MAX_ARTIFACT_PREVIEW:
        text = text[:MAX_ARTIFACT_PREVIEW] + "\n...[truncated]"
    return text


def build_dependency_summary(
    artifacts: ArtifactManager, dependency_ids: Iterable[str], tasks: dict[str, str] | None = None
) -> str:
    """Condense each dependency's result artifact into a prompt section."""
    sections: list[str] = []
    for dep in dependency_ids:
        res = artifacts.read_result(dep)
        header = f"### Dependency `{dep}`"
        if tasks and dep in tasks:
            header += f" — task: {tasks[dep][:200]}"
        if res is None:
            sections.append(f"{header}\n(no result artifact recorded)")
            continue
        lines = [header, f"Summary: {res.get('summary', '').strip()}"]
        report = res.get("self_report") or {}
        if report:
            lines.append("Self-report: " + json.dumps(report)[:1200])
        for ap in res.get("artifact_paths", [])[:5]:
            p = Path(ap)
            if p.is_file() and p.name != RESULT_FILE:
                lines.append(f"Artifact `{ap}`:\n```\n{_preview(p)}\n```")
            else:
                lines.append(f"Artifact: `{ap}`")
        sections.append("\n".join(lines))
    text = "\n\n".join(sections)
    if len(text) > MAX_SUMMARY_CHARS:
        text = text[:MAX_SUMMARY_CHARS] + "\n...[context truncated]"
    return text


MAX_REFERENCED_FILES = 30


def build_referenced_files_section(paths: Iterable[str]) -> str:
    """List repository files the run prompt mentions, so every node knows they exist.

    Nodes see only their own task and their dependencies' summaries; without this
    a node has no way to know a source spec or design document exists.
    """
    paths = list(dict.fromkeys(paths))
    if not paths:
        return ""
    shown = paths[:MAX_REFERENCED_FILES]
    lines = [
        "The run prompt refers to these files in the repository. They are present in",
        "your worktree (paths relative to its root); read any that are relevant to your",
        "task, e.g. as the source specification:",
    ]
    lines += [f"- `{p}`" for p in shown]
    if len(paths) > len(shown):
        lines.append(f"- ...and {len(paths) - len(shown)} more")
    return "\n".join(lines)
