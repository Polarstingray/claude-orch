"""Detect file paths mentioned in a run prompt and classify them with git.

Runs execute in worktrees checked out from ``HEAD``, so a file that is
untracked, modified but uncommitted, or outside the repository is invisible (or
stale) to the planner and every node. :func:`scan_prompt` finds candidate paths
in the prompt text and classifies each one so the CLI can warn before planning,
and the orchestrator can tell every node which repository files the prompt
refers to.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class PathStatus(str, Enum):
    TRACKED = "tracked"        # tracked and identical to HEAD: visible to every node
    MODIFIED = "modified"      # tracked (or staged) with uncommitted changes
    UNTRACKED = "untracked"    # exists in the repo directory but not tracked (incl. ignored)
    MISSING = "missing"        # does not exist (probably not a path after all)
    OUTSIDE = "outside"        # exists, but outside the repository


#: statuses that make a referenced file invisible or stale for the run
WARN_STATUSES = frozenset({PathStatus.MODIFIED, PathStatus.UNTRACKED, PathStatus.OUTSIDE})
#: statuses whose paths exist in the run's worktrees (``HEAD``)
IN_REPO_STATUSES = frozenset({PathStatus.TRACKED, PathStatus.MODIFIED})

_STATUS_TEXT = {
    PathStatus.MODIFIED: "modified but not committed (nodes see the HEAD version)",
    PathStatus.UNTRACKED: "untracked (not visible to the planner or nodes)",
    PathStatus.OUTSIDE: "outside the repository (not visible to the planner or nodes)",
}

_TOKEN_RE = re.compile(r"[^\s`'\"()\[\]{}<>,;|*]+")
_EXT_RE = re.compile(r"^[\w.+-]*\w\.[A-Za-z][A-Za-z0-9_]{0,9}$")
_LINE_SUFFIX_RE = re.compile(r":\d+(?::\d+)?$")
_STOPWORDS = {"e.g", "i.e", "etc", "vs", "a.k.a", "n/a", "and/or", "y/n", "yes/no"}


def extract_candidate_paths(text: str) -> list[str]:
    """Return tokens in ``text`` that look like file paths, in order, de-duplicated.

    A token counts if it contains a ``/`` (or starts with ``~``), or looks like
    ``name.ext``. URLs, e-mail addresses and bare numbers are skipped; trailing
    punctuation and ``:line[:col]`` suffixes are stripped.
    """
    seen: set[str] = set()
    out: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        token = raw.rstrip(".:!?")
        token = _LINE_SUFFIX_RE.sub("", token)
        if not token or "://" in token or "@" in token or token.startswith("-"):
            continue
        if token.lower() in _STOPWORDS:
            continue
        if not re.search(r"[A-Za-z]", token):
            continue  # numbers, dates, "/" ...
        if "/" in token or token.startswith("~"):
            if token.strip("/~.") == "":
                continue
        elif not _EXT_RE.match(token):
            continue
        if token not in seen:
            seen.add(token)
            out.append(token)
    return out


@dataclass
class PromptPath:
    text: str                   # as written in the prompt
    path: Path                  # resolved absolute path
    status: PathStatus
    rel: str | None = None      # repo-relative POSIX path when inside the repo

    @property
    def display(self) -> str:
        return self.rel if self.rel is not None else str(self.path)


@dataclass
class PromptScan:
    paths: list[PromptPath] = field(default_factory=list)
    dirty_entries: list[str] = field(default_factory=list)
    is_git_repo: bool = True

    @property
    def dirty(self) -> bool:
        return bool(self.dirty_entries)

    @property
    def warnings(self) -> list[PromptPath]:
        return [p for p in self.paths if p.status in WARN_STATUSES]

    @property
    def repo_paths(self) -> list[str]:
        """Repo-relative paths of referenced files that exist at ``HEAD``."""
        return [p.rel for p in self.paths if p.status in IN_REPO_STATUSES and p.rel is not None]


def _git(repo: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)
    except OSError:
        return None
    return proc.stdout if proc.returncode == 0 else None


@dataclass
class _GitState:
    tracked: set[str]
    changed: set[str]           # tracked paths with uncommitted changes (incl. staged adds, deletes)
    untracked: set[str]
    status_entries: list[str]


def _git_state(repo: Path) -> _GitState | None:
    ls = _git(repo, "ls-files", "-z")
    status = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if ls is None or status is None:
        return None
    tracked = {p for p in ls.split("\0") if p}
    changed: set[str] = set()
    untracked: set[str] = set()
    entries: list[str] = []
    parts = status.split("\0")
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        xy, path = entry[:2], entry[3:]
        if xy[0] in "RC":
            i += 1  # the rename/copy source follows as its own field
        if path.startswith(".claude-orch/") or path == ".claude-orch":
            continue  # claude-orch's own state never counts as dirt
        entries.append(entry)
        if xy == "??":
            untracked.add(path)
        else:
            changed.add(path)
    return _GitState(tracked, changed, untracked, entries)


def _under(prefix: str, paths: set[str]) -> bool:
    prefix = prefix.rstrip("/") + "/"
    return any(p.startswith(prefix) for p in paths)


def _classify_rel(rel: str, exists: bool, state: _GitState) -> PathStatus:
    if rel in ("", "."):
        return PathStatus.MODIFIED if state.status_entries else PathStatus.TRACKED
    if rel in state.changed:
        return PathStatus.MODIFIED
    if rel in state.tracked:
        return PathStatus.TRACKED
    if rel in state.untracked:
        return PathStatus.UNTRACKED
    # directories: classify by their contents
    if _under(rel, state.tracked) or _under(rel, state.changed):
        return PathStatus.MODIFIED if (_under(rel, state.changed) or _under(rel, state.untracked)) \
            else PathStatus.TRACKED
    if exists:
        return PathStatus.UNTRACKED  # untracked dir, or an ignored file
    return PathStatus.MISSING


def classify_paths(candidates: list[str], repo: Path, state: _GitState | None = None) -> list[PromptPath]:
    """Classify each candidate path relative to ``repo`` (a git work tree)."""
    repo = Path(repo).resolve()
    if state is None:
        state = _git_state(repo)
    out: list[PromptPath] = []
    for text in candidates:
        p = Path(text).expanduser()
        p = p if p.is_absolute() else repo / p
        try:
            resolved = p.resolve()
        except (OSError, RuntimeError):
            resolved = p
        exists = resolved.exists()
        try:
            rel = resolved.relative_to(repo).as_posix()
        except ValueError:
            status = PathStatus.OUTSIDE if exists else PathStatus.MISSING
            out.append(PromptPath(text, resolved, status))
            continue
        if rel == ".git" or rel.startswith(".git/"):
            out.append(PromptPath(text, resolved, PathStatus.OUTSIDE if exists else PathStatus.MISSING))
            continue
        if state is None:
            status = PathStatus.UNTRACKED if exists else PathStatus.MISSING
        else:
            status = _classify_rel("" if rel == "." else rel, exists, state)
        out.append(PromptPath(text, resolved, status, rel))
    return out


def scan_prompt(prompt: str, repo: Path) -> PromptScan:
    """Find paths mentioned in ``prompt`` and classify them; also record working-tree dirt."""
    repo = Path(repo).resolve()
    state = _git_state(repo)
    candidates = extract_candidate_paths(prompt)
    paths = classify_paths(candidates, repo, state) if state is not None else []
    return PromptScan(
        paths=paths,
        dirty_entries=state.status_entries if state is not None else [],
        is_git_repo=state is not None,
    )


def referenced_repo_paths(prompt: str, repo: Path, worktree: Path | None = None) -> list[str]:
    """Repo-relative paths mentioned in ``prompt`` that exist in the repository.

    If ``worktree`` is given, only paths present in that checkout are returned
    (e.g. a file staged but never committed is not in a node's worktree).
    """
    paths = scan_prompt(prompt, repo).repo_paths
    if worktree is not None:
        paths = [p for p in paths if (Path(worktree) / p).exists()]
    return paths


def format_warning(scan: PromptScan) -> str:
    """Human-readable warning about referenced files the run will not see."""
    lines = ["The prompt references files the run cannot see as you have them:"]
    for p in scan.warnings:
        lines.append(f"  - {p.display}: {_STATUS_TEXT[p.status]}")
    lines.append("Runs work in worktrees checked out from HEAD. Commit the files "
                 "(or move them into the repository) first, or continue anyway.")
    return "\n".join(lines)


def format_dirty_note(scan: PromptScan) -> str:
    n = len(scan.dirty_entries)
    return (f"note: the working tree has {n} uncommitted change(s); the run starts from HEAD "
            "and will not see them.")
