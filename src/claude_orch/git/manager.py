"""GitManager: one branch/worktree per node, merged into a run integration branch.

Layout (all under ``<repo>/.claude-orch/``, which is added to .git/info/exclude):
  worktrees/<run_id>/_integration   integration branch ``orch/<run_id>`` checked out
  worktrees/<run_id>/<node_id>      node branch ``node/<run_id>/<node_id>``

The user's own working tree and current branch are never touched.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from ..events import PHASE_CONFLICT_RESOLUTION, PHASE_MERGING, EventBus, phase
from ..execution.session import SessionContext, SessionResult
from ..types import ApprovalKind, PermissionTier

if TYPE_CHECKING:
    from ..permissions.approval import ApprovalGate, ApprovalRequest
    from ..planning.node import Node
    from .resolver import ConflictResolverSessionRunner

log = logging.getLogger(__name__)

STATE_DIR_NAME = ".claude-orch"
ORCH_AUTHOR = ["-c", "user.name=claude-orch", "-c", "user.email=claude-orch@localhost"]


class GitError(RuntimeError):
    pass


@dataclass
class MergeResult:
    status: str  # "merged" | "nothing" | "conflict" | "resolved" | "unresolved"
    conflicted_files: list[str] = field(default_factory=list)
    commit: str | None = None
    resolver_result: SessionResult | None = None
    approval: "ApprovalRequest | None" = None

    @property
    def ok(self) -> bool:
        return self.status in ("merged", "nothing", "resolved")


class GitManager:
    def __init__(
        self, repo_path: Path, run_id: str, state_dir: Path | None = None, bus: EventBus | None = None,
    ) -> None:
        self.bus = bus  # if set, merges and conflict resolution publish phase events
        self.repo = Path(repo_path).resolve()
        self.run_id = run_id
        self.state_dir = Path(state_dir) if state_dir else self.repo / STATE_DIR_NAME
        self.worktree_root = self.state_dir / "worktrees" / run_id
        self.integration_branch = f"orch/{run_id}"
        self.integration_dir = self.worktree_root / "_integration"

    # --- plumbing ------------------------------------------------------
    def _git(self, *args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            ["git", *args], cwd=cwd or self.repo, capture_output=True, text=True
        )
        if check and proc.returncode != 0:
            raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc

    def _commit(self, cwd: Path, message: str, *extra: str) -> None:
        # Use the user's identity if configured, falling back to a fixed one.
        has_identity = self._git("config", "user.email", cwd=cwd, check=False).stdout.strip()
        prefix = [] if has_identity else ORCH_AUTHOR
        self._git(*prefix, "commit", "-q", "--no-verify", "-m", message, *extra, cwd=cwd)

    def branch_for(self, node_id: str) -> str:
        return f"node/{self.run_id}/{node_id}"

    def worktree_for(self, node_id: str) -> Path:
        return self.worktree_root / node_id

    def _branch_exists(self, branch: str) -> bool:
        return self._git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0

    def _exclude_state_dir(self) -> None:
        git_dir = Path(self._git("rev-parse", "--git-common-dir").stdout.strip())
        if not git_dir.is_absolute():
            git_dir = self.repo / git_dir
        exclude = git_dir / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text() if exclude.exists() else ""
        line = f"/{STATE_DIR_NAME}/"
        if line not in existing.splitlines():
            exclude.write_text(existing + ("" if existing.endswith("\n") or not existing else "\n") + line + "\n")

    # --- setup ---------------------------------------------------------
    def setup(self, base_ref: str = "HEAD") -> str:
        """Create (or reattach) the integration branch/worktree. Returns the base commit."""
        if self._git("rev-parse", "--is-inside-work-tree", check=False).returncode != 0:
            raise GitError(f"{self.repo} is not a git repository")
        if self._git("rev-parse", "--verify", "--quiet", "HEAD", check=False).returncode != 0:
            raise GitError("repository has no commits; make an initial commit first")
        self._exclude_state_dir()
        self._git("worktree", "prune", check=False)
        base = self._git("rev-parse", base_ref).stdout.strip()
        if not self._branch_exists(self.integration_branch):
            self._git("branch", self.integration_branch, base)
        if not (self.integration_dir / ".git").exists():
            self.worktree_root.mkdir(parents=True, exist_ok=True)
            if self.integration_dir.exists():
                shutil.rmtree(self.integration_dir)
            self._git("worktree", "add", "-q", str(self.integration_dir), self.integration_branch)
        else:
            # a crash may have left a merge half-done
            self._git("merge", "--abort", cwd=self.integration_dir, check=False)
            self._git("reset", "-q", "--hard", cwd=self.integration_dir, check=False)
        return base

    def current_branch(self) -> str | None:
        """The branch checked out in the user's repo, or None when HEAD is detached."""
        out = self._git("symbolic-ref", "--short", "-q", "HEAD", check=False).stdout.strip()
        return out or None

    def integration_head(self) -> str:
        return self._git("rev-parse", self.integration_branch).stdout.strip()

    # --- per-node worktrees -------------------------------------------
    def create_worktree(self, node: "Node") -> Path:
        """Fresh worktree on ``node/<run>/<id>`` branched from the integration tip."""
        self.remove_worktree(node.id, delete_branch=True)
        path = self.worktree_for(node.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        branch = self.branch_for(node.id)
        self._git("worktree", "add", "-q", "-b", branch, str(path), self.integration_branch)
        node.branch_name = branch
        return path

    def remove_worktree(self, node_id: str, delete_branch: bool = False) -> None:
        path = self.worktree_for(node_id)
        if path.exists():
            self._git("worktree", "remove", "--force", str(path), check=False)
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
        self._git("worktree", "prune", check=False)
        if delete_branch and self._branch_exists(self.branch_for(node_id)):
            self._git("branch", "-D", self.branch_for(node_id), check=False)

    def has_changes(self, node_id: str) -> bool:
        out = self._git("status", "--porcelain", cwd=self.worktree_for(node_id)).stdout
        return bool(out.strip())

    def commit_node_work(self, node: "Node", message: str) -> str | None:
        """Commit everything in the node's worktree. Returns the commit or None if clean."""
        wt = self.worktree_for(node.id)
        self._git("add", "-A", cwd=wt)
        if not self._git("status", "--porcelain", cwd=wt).stdout.strip():
            return None
        self._commit(wt, message)
        return self._git("rev-parse", "HEAD", cwd=wt).stdout.strip()

    # --- merging -------------------------------------------------------
    def _conflicted_files(self) -> list[str]:
        out = self._git("diff", "--name-only", "--diff-filter=U", cwd=self.integration_dir).stdout
        return [l for l in out.splitlines() if l.strip()]

    def merge_to_integration(self, node: "Node") -> MergeResult:
        with phase(self.bus, self.run_id, PHASE_MERGING, node.id):
            return self._merge_to_integration(node)

    def _merge_to_integration(self, node: "Node") -> MergeResult:
        branch = self.branch_for(node.id)
        ahead = self._git("rev-list", "--count", f"{self.integration_branch}..{branch}").stdout.strip()
        if ahead == "0":
            return MergeResult("nothing", commit=self.integration_head())
        proc = self._git(
            "merge", "--no-edit", "-m", f"claude-orch: merge node {node.id}", branch,
            cwd=self.integration_dir, check=False,
        )
        if proc.returncode == 0:
            return MergeResult("merged", commit=self.integration_head())
        conflicted = self._conflicted_files()
        if not conflicted:
            self._git("merge", "--abort", cwd=self.integration_dir, check=False)
            raise GitError(f"merge of {branch} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return MergeResult("conflict", conflicted_files=conflicted)

    def _has_markers(self, files: list[str]) -> list[str]:
        bad = []
        for f in files:
            p = self.integration_dir / f
            try:
                text = p.read_text(errors="replace")
            except OSError:
                continue
            if "<<<<<<<" in text and ">>>>>>>" in text:
                bad.append(f)
        return bad

    def spawn_conflict_resolution(
        self,
        node: "Node",
        merge: MergeResult,
        resolver: "ConflictResolverSessionRunner",
        gate: "ApprovalGate | None" = None,
        on_output: Callable[[str], None] | None = None,
        max_budget_usd: float | None = None,
    ) -> MergeResult:
        """Run a resolver session on the in-progress merge; escalate only if it fails."""
        from ..permissions.approval import ApprovalRequest

        ctx = SessionContext(
            run_id=self.run_id, cwd=self.integration_dir, tier=PermissionTier.WRITE,
            task=node.task, node_id=node.id, role_name="conflict-resolver",
            max_budget_usd=max_budget_usd, on_output=on_output,
            extra={
                "conflicted_files": merge.conflicted_files,
                "branch": self.branch_for(node.id),
                "integration_branch": self.integration_branch,
            },
        )
        with phase(self.bus, self.run_id, PHASE_CONFLICT_RESOLUTION, node.id):
            result = resolver.run(ctx)
        leftover = self._has_markers(merge.conflicted_files)
        if result.succeeded and not leftover:
            self._git("add", "-A", cwd=self.integration_dir)
            if not self._conflicted_files():
                self._commit(self.integration_dir, f"claude-orch: merge node {node.id} (conflicts resolved)")
                return MergeResult("resolved", merge.conflicted_files, self.integration_head(), result)
        self._git("merge", "--abort", cwd=self.integration_dir, check=False)
        out = MergeResult("unresolved", merge.conflicted_files, resolver_result=result)
        if gate is not None:
            reason = result.error or result.summary or "conflict markers remain"
            out.approval = gate.submit_for_approval(ApprovalRequest(
                run_id=self.run_id, kind=ApprovalKind.MERGE_CONFLICT,
                title=f"Merge conflict for node {node.id} could not be resolved automatically",
                payload={
                    "node_id": node.id, "branch": self.branch_for(node.id),
                    "integration_branch": self.integration_branch,
                    "conflicted_files": merge.conflicted_files, "resolver_status": result.status,
                    "reason": reason, "unresolved_markers": leftover,
                },
            ))
        return out

    def cleanup(self) -> None:
        """Remove node worktrees (branches are kept for inspection)."""
        if not self.worktree_root.exists():
            return
        for child in self.worktree_root.iterdir():
            if child.name != "_integration":
                self.remove_worktree(child.name)

    def release(self) -> None:
        """Remove every worktree for this run, including the integration one.

        Called whenever the orchestrator stops driving the run (completed,
        paused, halted, crashed). While a worktree has ``orch/<run_id>``
        checked out, git refuses to check that branch out anywhere else, so it
        must not outlive the run. Branches are kept; ``setup()`` re-creates the
        integration worktree on resume.
        """
        self.cleanup()
        if self.integration_dir.exists():
            self._git("merge", "--abort", cwd=self.integration_dir, check=False)
            self._git("worktree", "remove", "--force", str(self.integration_dir), check=False)
            if self.integration_dir.exists():
                shutil.rmtree(self.integration_dir, ignore_errors=True)
        self._git("worktree", "prune", check=False)
        try:
            self.worktree_root.rmdir()
        except OSError:
            pass


def clean_worktrees(
    repo_path: Path, run_id: str | None = None, branches: bool = False, state_dir: Path | None = None,
) -> list[str]:
    """Remove leftover worktrees under ``.claude-orch/worktrees/`` and prune git's list.

    Cleans every run found there, or only ``run_id``. With ``branches``, the
    run's ``orch/<run_id>`` and ``node/<run_id>/*`` branches are deleted too;
    otherwise they are kept. Returns the run ids that were cleaned.
    """
    repo = Path(repo_path).resolve()
    root = (Path(state_dir) if state_dir else repo / STATE_DIR_NAME) / "worktrees"
    if run_id is not None:
        run_ids = [run_id]
    else:
        run_ids = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    for rid in run_ids:
        gm = GitManager(repo, rid, state_dir=state_dir)
        gm.release()
        if gm.worktree_root.exists():
            shutil.rmtree(gm.worktree_root, ignore_errors=True)
        if branches:
            refs = gm._git("for-each-ref", "--format=%(refname:short)", f"refs/heads/node/{rid}/").stdout
            for branch in [gm.integration_branch, *refs.split()]:
                if gm._branch_exists(branch):
                    gm._git("branch", "-D", branch, check=False)
    subprocess.run(["git", "worktree", "prune"], cwd=repo, capture_output=True, text=True)
    return run_ids
