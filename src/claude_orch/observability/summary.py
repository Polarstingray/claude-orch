"""End-of-run completion summary built from persisted state (StateStore) and git.

``summarize_state`` and ``render_summary`` are pure: the first turns a
``RunState`` (plus git facts) into a ``CompletionSummary``, the second turns
that into plain text. ``build_completion_summary`` is the impure wrapper that
loads state, asks git for the diff stat, and back-fills the base commit for
runs created before it was persisted.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from ..persistence import RunState, StateStore

MAX_SUMMARY_CHARS = 100


@dataclass
class NodeSummary:
    node_id: str
    role: str
    status: str
    summary: str
    attempts: int
    cost_usd: float
    tokens: int

    @property
    def retries(self) -> int:
        return max(0, self.attempts - 1)


@dataclass
class CompletionSummary:
    run_id: str
    status: str
    prompt: str
    integration_branch: str
    base_branch: str | None
    base_commit: str | None
    nodes: list[NodeSummary] = field(default_factory=list)
    cost_usd: float = 0.0
    tokens: int = 0
    planner_cost_usd: float = 0.0
    removed_cost_usd: float = 0.0  # spent on nodes a replan later removed
    replans: int = 0
    diff_stat: str | None = None  # None: git could not produce one

    @property
    def completed(self) -> bool:
        return self.status == "completed"

    @property
    def attempts(self) -> int:
        return sum(n.attempts for n in self.nodes)

    @property
    def retries(self) -> int:
        return sum(n.retries for n in self.nodes)

    @property
    def base_label(self) -> str:
        """What to diff/merge against: the base branch, else the base commit, else HEAD."""
        if self.base_branch:
            return self.base_branch
        if self.base_commit:
            return self.base_commit[:12]
        return "HEAD"

    @property
    def commands(self) -> list[tuple[str, str]]:
        b, i = self.base_label, self.integration_branch
        cmds = [
            ("inspect the commits", f"git log {b}..{i}"),
            ("review the changes", f"git diff {b}...{i}"),
        ]
        merge = f"git merge {i}"
        if self.base_branch:
            merge = f"git switch {self.base_branch} && {merge}"
        cmds.append(("merge the work", merge))
        return cmds


def one_line(text: str | None, limit: int = MAX_SUMMARY_CHARS) -> str:
    """First non-empty line of ``text``, truncated to ``limit`` characters."""
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if line:
            return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"
    return ""


def summarize_state(
    state: RunState, diff_stat: str | None = None, base_commit: str | None = None,
) -> CompletionSummary:
    """Pure: condense a persisted run into a ``CompletionSummary``."""
    run = state.run
    attempts_by_node: dict[str, list] = {}
    for a in state.attempts:
        attempts_by_node.setdefault(a.node_id, []).append(a)
    cost_by_node: dict[str | None, tuple[float, int]] = {}
    for c in state.costs:
        usd, tok = cost_by_node.get(c.node_id, (0.0, 0))
        cost_by_node[c.node_id] = (usd + c.cost_usd, tok + c.tokens)

    nodes = []
    for n in state.nodes:
        tries = attempts_by_node.get(n.node_id, [])
        line = ""
        # a node that succeeded is described by its successful attempt only;
        # otherwise by the latest attempt that reported a summary
        succeeded = [a for a in tries if a.final_status == "success"]
        for a in sorted(succeeded or tries, key=lambda a: a.attempt_number):
            text = one_line((a.self_report or {}).get("summary"))
            if text:
                line = text
        usd, tok = cost_by_node.get(n.node_id, (0.0, 0))
        nodes.append(NodeSummary(
            node_id=n.node_id, role=n.role_name, status=n.status,
            summary=line or one_line(n.task) or "(no summary)",
            attempts=len(tries), cost_usd=usd, tokens=tok,
        ))
    return CompletionSummary(
        run_id=run.run_id, status=run.status, prompt=run.prompt,
        integration_branch=run.integration_branch or f"orch/{run.run_id}",
        base_branch=run.base_branch, base_commit=base_commit or run.base_ref,
        nodes=nodes,
        cost_usd=sum(c.cost_usd for c in state.costs),
        tokens=sum(c.tokens for c in state.costs),
        planner_cost_usd=cost_by_node.get(None, (0.0, 0))[0],
        removed_cost_usd=sum(usd for nid, (usd, _) in cost_by_node.items()
                             if nid is not None and nid not in {n.node_id for n in state.nodes}),
        replans=run.replans_used, diff_stat=diff_stat,
    )


def render_summary(s: CompletionSummary) -> str:
    """Pure: the plain-text overview shown in the TUI, the console and ``status``."""
    out: list[str] = []
    if s.completed:
        out.append(f"✔ Run {s.run_id} completed successfully.")
    else:
        out.append(f"Run {s.run_id} is {s.status} (not completed).")
    out.append(f"  prompt: {one_line(s.prompt, 200)}")
    out.append("")
    out.append(f"Nodes ({len(s.nodes)}):")
    width = max((len(n.node_id) for n in s.nodes), default=0)
    for n in s.nodes:
        tries = f"{n.attempts} attempt{'s' if n.attempts != 1 else ''}"
        if n.retries:
            tries += f", {n.retries} retr{'ies' if n.retries != 1 else 'y'}"
        out.append(f"  {'✔' if n.status == 'success' else '•'} {n.node_id:<{width}}  [{n.role}] "
                   f"{n.status}, {tries}, ${n.cost_usd:.4f}")
        out.append(f"      {n.summary}")
    if not s.nodes:
        out.append("  (none)")
    out.append("")
    out.append(f"Total cost: ${s.cost_usd:.4f} ({s.tokens:,} tokens"
               + (f"; planning ${s.planner_cost_usd:.4f}" if s.planner_cost_usd else "")
               + (f"; removed nodes ${s.removed_cost_usd:.4f}" if s.removed_cost_usd else "") + ")")
    out.append(f"Attempts: {s.attempts} ({s.retries} retr{'ies' if s.retries != 1 else 'y'})"
               f"  •  replans: {s.replans}")
    out.append("")
    base = s.base_branch or "?"
    commit = f" @ {s.base_commit[:12]}" if s.base_commit else ""
    out.append(f"Integration branch: {s.integration_branch}  (base: {base}{commit})")
    out.append(f"Changes vs base{commit or ''}:")
    if s.diff_stat is None:
        out.append("  (diff unavailable: base commit unknown or branch not found)")
    elif not s.diff_stat.strip():
        out.append("  (no changes)")
    else:
        out.extend(f"  {line}" for line in s.diff_stat.rstrip().splitlines())
    out.append("")
    out.append("Next steps:")
    width = max(len(label) for label, _ in s.commands)
    for label, cmd in s.commands:
        out.append(f"  {label + ':':<{width + 1}} {cmd}")
    return "\n".join(out)


# --- git / store side ----------------------------------------------------
def _git(repo: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    except OSError:
        return None
    return proc.stdout if proc.returncode == 0 else None


def diff_stat(repo: Path, base_commit: str, branch: str) -> str | None:
    """``git diff --stat <base>..<branch>``; None if either side is missing."""
    return _git(repo, "diff", "--stat", f"{base_commit}..{branch}")


def infer_base_commit(repo: Path, branch: str, base_branch: str | None) -> str | None:
    """For runs that predate base-commit tracking: merge-base of the branch and the base.

    Returns None when the merge-base is the branch tip itself (the branch was
    already merged into the base, or has no commits): the original base can't
    be recovered then, and guessing it would report "no changes".
    """
    out = _git(repo, "merge-base", base_branch or "HEAD", branch)
    base = out.strip() if out else ""
    if not base:
        return None
    tip = (_git(repo, "rev-parse", "--verify", f"{branch}^{{commit}}") or "").strip()
    return None if base == tip else base


def build_completion_summary(
    store: StateStore, run_id: str, repo_path: Path | str | None = None,
) -> CompletionSummary:
    """Load ``run_id`` from the store, add git facts, and summarise it.

    If the run has no stored base commit (older runs) it is inferred from git
    and persisted so later summaries agree.
    """
    state = store.load_run_state(run_id)
    run = state.run
    repo = Path(repo_path or run.repo_path)
    branch = run.integration_branch or f"orch/{run.run_id}"
    base = run.base_ref
    if not base:
        base = infer_base_commit(repo, branch, run.base_branch)
        if base:
            run.base_ref = base
            store.update_run(run)
    stat = diff_stat(repo, base, branch) if base else None
    return summarize_state(state, diff_stat=stat, base_commit=base)


def completion_summary_text(store: StateStore, run_id: str, repo_path: Path | str | None = None) -> str:
    return render_summary(build_completion_summary(store, run_id, repo_path))
