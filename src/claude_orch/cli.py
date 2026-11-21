"""claude-orch command-line entry point: run / tui / resume / status / approve / init / clean.

``claude-orch`` with no arguments (or ``run`` without a prompt) is ``claude-orch tui``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import threading
from pathlib import Path
from typing import Callable

from . import __version__
from . import config as cfgmod
from .events import ApprovalRequested, Event, LogLine, RunHalted, SessionOutput
from .observability.activity import ConsoleSpinner
from .observability.format import format_payload, kind_label
from .persistence import RunNotFound, SqliteStateStore


def _setup_logging(cfg: cfgmod.Config, verbose: bool) -> None:
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=str(cfg.state_dir / "claude-orch.log"),
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _load_config(args: argparse.Namespace) -> cfgmod.Config:
    repo = Path(args.repo).resolve() if getattr(args, "repo", None) else Path.cwd()
    cfg = cfgmod.load(getattr(args, "config", None), repo_path=repo)
    if getattr(args, "budget", None) is not None:
        cfg.budget.run_ceiling_usd = args.budget
    return cfg


_PRINTED = (LogLine, SessionOutput, ApprovalRequested, RunHalted)  # events the console prints


def _console_observer(cfg: cfgmod.Config, spinner: ConsoleSpinner | None = None) -> Callable[[Event], None]:
    """Print run events; with a ``spinner`` every print first erases its line."""

    def show(event: Event) -> None:
        if spinner is None:
            _print(event)
            return
        if isinstance(event, _PRINTED):
            with spinner.printing():  # erase the spinner line, print, redraw on next tick
                _print(event)
                # update the spinner state before the lock is released, so the
                # drawing thread never redraws an out-of-date frame after output
                spinner.on_event(event)
        else:
            spinner.on_event(event)

    def _print(event: Event) -> None:
        if isinstance(event, LogLine):
            print(f"[{event.level}] {event.message}", flush=True)
        elif isinstance(event, SessionOutput):
            for line in event.text.splitlines():
                print(f"    {event.node_id} | {line}", flush=True)
        elif isinstance(event, ApprovalRequested):
            print(f"\n*** APPROVAL REQUIRED ({kind_label(event.kind, event.payload)}): {event.title}",
                  flush=True)
            for line in format_payload(event.kind, event.payload).splitlines():
                print(f"    {line}" if line else "")
            print(f"    (raw payload: claude-orch status {event.run_id} --json --repo {cfg.repo_path})")
            print(f"    approve: claude-orch approve {event.approval_id} --repo {cfg.repo_path}")
            print(f"    deny:    claude-orch approve {event.approval_id} --deny --repo {cfg.repo_path}\n",
                  flush=True)
        elif isinstance(event, RunHalted):
            print(f"[halt] {event.reason}", flush=True)
    return show


def _ask_yes_no(question: str) -> bool:
    """``y/N`` console prompt; anything but y/yes (including EOF) means no."""
    try:
        answer = input(f"{question} [y/N] ")
    except EOFError:
        print()
        return False
    return answer.strip().lower() in ("y", "yes")


def _drive(cfg: cfgmod.Config, args: argparse.Namespace,
           action: Callable[["Orchestrator"], object] | None,  # noqa: F821
           confirm: str | None = None, notes: list[str] | None = None, prompt: str | None = None,
           preflight: Callable[[str], tuple[list[str], str | None]] | None = None) -> int:
    """Run ``action`` under the TUI or the console. ``action=None`` is the interactive
    TUI: it asks for the task, checks it with ``preflight`` and starts the run itself."""
    from .observability import NotificationService, backends_from_config
    from .orchestrator import Orchestrator

    _setup_logging(cfg, args.verbose)
    orch = Orchestrator(cfg)
    NotificationService(backends_from_config(cfg.notifications), orch.bus, cfg.repo_path)

    if args.no_tui:
        spinner = ConsoleSpinner(sys.stdout)  # draws only when stdout is a TTY
        orch.bus.subscribe(_console_observer(cfg, spinner))
        try:
            with spinner:
                action(orch)
        except KeyboardInterrupt:
            orch.stop()
            print("\ninterrupted; resume with: claude-orch resume", orch.run.run_id if orch.run else "")
            return 130
    else:
        from .observability.tui import OrchApp

        if action is None:
            app = OrchApp(orch, None, notes=notes, start=orch.start, preflight=preflight)
        else:
            app = OrchApp(orch, lambda: action(orch), confirm=confirm, notes=notes,
                          prompt=prompt or getattr(args, "prompt", None))
        app.run()
        orch.stop()
        if app.cancelled:
            print("cancelled; no run was started.")
            return 1
        if app.thread is None:
            print("no run was started.")
            return 0
        t = app.thread
        if t is not None and t.is_alive():
            print("waiting for the current session to reach a safe point (Ctrl-C to abort)…", flush=True)
            try:
                t.join()
            except KeyboardInterrupt:
                print("aborted; the run can be resumed later.")
                return 130
        if app.error is not None:
            print(f"error: {type(app.error).__name__}: {app.error}", file=sys.stderr)
            return 1

    run = orch.run
    if run is None:
        return 1
    if run.status == "completed":
        _print_completion_summary(orch.store, run.run_id, cfg.repo_path)
        return 0
    print(f"run {run.run_id}: {run.status}")
    if run.integration_branch:
        print(f"integration branch: {run.integration_branch}")
    if run.status in ("paused", "halted", "awaiting_approval"):
        print(f"continue with: claude-orch resume {run.run_id}")
    return 0 if run.status == "completed" else 2


def _print_completion_summary(store, run_id: str, repo_path: Path | None = None) -> None:
    from .observability.summary import completion_summary_text

    try:
        text = completion_summary_text(store, run_id, repo_path)
    except Exception as e:  # noqa: BLE001 - a summary failure must not change the exit code
        print(f"run {run_id}: completed (could not build summary: {e})")
        return
    print()
    print(text, flush=True)


def _check_prompt(prompt: str, cfg: cfgmod.Config, yes: bool) -> tuple[list[str], str | None]:
    """Notes to show and, unless ``yes``, the warning to confirm for files the prompt names."""
    from .prompt_files import format_dirty_note, format_warning, scan_prompt

    scan = scan_prompt(prompt, cfg.repo_path)
    notes = [format_dirty_note(scan)] if scan.dirty else []
    warning = format_warning(scan) if scan.warnings and not yes else None
    return notes, warning


def cmd_run(args: argparse.Namespace) -> int:
    cfg = _load_config(args)
    try:
        cfg.require_runnable()
    except cfgmod.ConfigError as e:
        print(f"error: {e} (set it in claude-orch.toml or pass --budget)", file=sys.stderr)
        return 2
    if not getattr(args, "prompt", None):  # interactive: the TUI asks for the task
        if getattr(args, "no_tui", False):
            print("error: a prompt is required with --no-tui", file=sys.stderr)
            return 2

        def preflight(prompt: str) -> tuple[list[str], str | None]:
            notes, warning = _check_prompt(prompt, cfg, args.yes)
            return notes, (warning + "\n\nContinue anyway?") if warning else None

        return _drive(cfg, args, None, preflight=preflight)
    confirm: str | None = None
    notes, warning = _check_prompt(args.prompt, cfg, args.yes)
    for note in notes:
        print(note, file=sys.stderr)
    if warning:
        if args.no_tui:
            print(warning, file=sys.stderr)
            if not _ask_yes_no("Continue anyway?"):
                print("cancelled; no run was started.", file=sys.stderr)
                return 1
        else:
            confirm = warning + "\n\nContinue anyway?"
    return _drive(cfg, args, lambda o: o.start(args.prompt), confirm=confirm, notes=notes)


def cmd_resume(args: argparse.Namespace) -> int:
    cfg = _load_config(args)
    store = SqliteStateStore(cfg.db_path)
    try:
        prompt = store.get_run(args.run_id).prompt  # shown in the TUI's header pane
    except RunNotFound:
        print(f"error: no run {args.run_id} in {cfg.db_path}", file=sys.stderr)
        return 2
    finally:
        store.close()
    return _drive(cfg, args, lambda o: o.resume(args.run_id), prompt=prompt)


def _open_store(args: argparse.Namespace) -> SqliteStateStore | None:
    cfg = _load_config(args)
    if not cfg.db_path.exists():
        print(f"no claude-orch state found at {cfg.db_path}", file=sys.stderr)
        return None
    return SqliteStateStore(cfg.db_path)


def cmd_status(args: argparse.Namespace) -> int:
    store = _open_store(args)
    if store is None:
        return 2
    try:
        if not args.run_id:
            runs = store.list_runs()
            if args.json:
                print(json.dumps([
                    {**r.__dict__,
                     "pending_approvals": [a.__dict__ for a in store.list_pending_approvals(r.run_id)]}
                    for r in runs
                ], indent=2, default=str))
                return 0
            for r in runs:
                pending = len(store.list_pending_approvals(r.run_id))
                flag = f"  ({pending} pending approval(s))" if pending else ""
                print(f"{r.run_id}  {r.status:<18} {r.created_at[:19]}  {r.prompt[:60]!r}{flag}")
            if not runs:
                print("no runs yet")
            return 0
        try:
            st = store.load_run_state(args.run_id)
        except RunNotFound:
            print(f"no run {args.run_id}", file=sys.stderr)
            return 2
        cost = sum(c.cost_usd for c in st.costs)
        tokens = sum(c.tokens for c in st.costs)
        pending = [a for a in st.approvals if a.status == "pending"]
        if args.json:
            print(json.dumps({
                "run": st.run.__dict__, "nodes": [n.__dict__ for n in st.nodes],
                "cost_usd": cost, "tokens": tokens, "pending_approvals": [a.__dict__ for a in pending],
            }, indent=2, default=str))
            return 0
        if st.run.status == "completed":
            from .observability.summary import completion_summary_text

            print(completion_summary_text(store, args.run_id))
            return 0
        r = st.run
        print(f"run {r.run_id}  [{r.status}]  branch {r.integration_branch}")
        print(f"prompt: {r.prompt}")
        print(f"cost: ${cost:.4f} ({tokens} tokens)  replans: {r.replans_used}")
        print("nodes:")
        attempts: dict[str, int] = {}
        for a in st.attempts:
            attempts[a.node_id] = attempts.get(a.node_id, 0) + 1
        for n in st.nodes:
            deps = f" <- {', '.join(n.dependency_ids)}" if n.dependency_ids else ""
            print(f"  {n.node_id:<20} {n.status:<18} {n.permission_tier:<10} "
                  f"tries={attempts.get(n.node_id, 0)} [{n.role_name}]{deps}")
        if pending:
            print("pending approvals:")
            for a in pending:
                print(f"  {a.approval_id}  {kind_label(a.kind, a.payload):<15} {a.title}")
                for line in format_payload(a.kind, a.payload).splitlines():
                    print(f"      {line}" if line else "")
            print("(use --json for the raw approval payloads)")
        return 0
    finally:
        store.close()


def cmd_approve(args: argparse.Namespace) -> int:
    store = _open_store(args)
    if store is None:
        return 2
    try:
        status = "denied" if args.deny else "approved"
        try:
            rec = store.resolve_approval(args.approval_id, status)
        except KeyError:
            print(f"no approval {args.approval_id}", file=sys.stderr)
            return 2
        except ValueError as e:
            print(str(e), file=sys.stderr)
            return 1
        print(f"{rec.approval_id} {status}: {rec.title}")
        run = store.get_run(rec.run_id)
        if run.status in ("paused", "halted"):
            print(f"run is {run.status}; continue it with: claude-orch resume {run.run_id}")
        return 0
    finally:
        store.close()


def cmd_init(args: argparse.Namespace) -> int:
    if args.use_global:
        target = cfgmod.global_config_path()
    else:
        repo = Path(args.repo).resolve() if args.repo else Path.cwd()
        target = repo / cfgmod.REPO_CONFIG_NAME
    if target.exists() and not args.force:
        print(f"error: {target} already exists (use --force to overwrite)", file=sys.stderr)
        return 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(cfgmod.example_config_text(), encoding="utf-8")
    print(f"wrote {target}")
    if not args.use_global:
        print("set budget.run_ceiling_usd (or pass --budget) before starting a run")
    return 0


def cmd_clean(args: argparse.Namespace) -> int:
    from .git.manager import GitError, clean_worktrees

    cfg = _load_config(args)
    try:
        cleaned = clean_worktrees(cfg.repo_path, args.run_id, branches=args.branches,
                                  state_dir=cfg.state_dir)
    except GitError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    for rid in cleaned:
        print(f"cleaned worktrees for {rid}" + (" (branches deleted)" if args.branches else ""))
    if not cleaned:
        print("no leftover worktrees")
    print("pruned git worktree list")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="claude-orch", description="Orchestrate graphs of headless Claude Code sessions.")
    p.add_argument("--version", action="version", version=f"claude-orch {__version__}")
    sub = p.add_subparsers(dest="cmd")  # no command: interactive TUI (see main)

    def common(sp: argparse.ArgumentParser, config: bool = True) -> None:
        sp.add_argument("--repo", help="repository to operate on (default: current directory)")
        if config:
            sp.add_argument("--config", help="config file (default: <repo>/claude-orch.toml); layered over the global config")

    def drive(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--no-tui", action="store_true", help="plain console output instead of the TUI")
        sp.add_argument("-v", "--verbose", action="store_true", help="debug logging to .claude-orch/claude-orch.log")

    def run_opts(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--budget", type=float, help="run-level cost ceiling in USD (overrides config)")
        sp.add_argument("-y", "--yes", action="store_true",
                        help="don't ask for confirmation when the prompt references uncommitted, "
                             "untracked or out-of-repo files")
        common(sp)

    sp = sub.add_parser("run", help="start a new run (without a prompt: like `tui`)")
    sp.add_argument("prompt", nargs="?", help="the task; omit it to type it in the TUI")
    run_opts(sp)
    drive(sp)
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("tui", help="open the TUI, type the task, and start the run (the default)")
    run_opts(sp)
    sp.add_argument("-v", "--verbose", action="store_true", help="debug logging to .claude-orch/claude-orch.log")
    sp.set_defaults(func=cmd_run, prompt=None, no_tui=False)

    sp = sub.add_parser("resume", help="resume a run from persisted state")
    sp.add_argument("run_id")
    common(sp)
    drive(sp)
    sp.set_defaults(func=cmd_resume)

    sp = sub.add_parser("status", help="print a summary of runs or one run")
    sp.add_argument("run_id", nargs="?")
    sp.add_argument("--json", action="store_true",
                    help="machine-readable output, including raw pending approval payloads")
    common(sp)
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("approve", help="resolve a pending approval request")
    sp.add_argument("approval_id")
    sp.add_argument("--deny", action="store_true")
    common(sp)
    sp.set_defaults(func=cmd_approve)

    sp = sub.add_parser("init", help="write the example config to ./claude-orch.toml (or the global config)")
    sp.add_argument("--global", dest="use_global", action="store_true",
                    help="write $XDG_CONFIG_HOME/claude-orch/config.toml (default ~/.config/...) instead")
    sp.add_argument("--force", action="store_true", help="overwrite an existing config file")
    common(sp, config=False)
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("clean", help="remove leftover worktrees of stopped runs and prune git's worktree list")
    sp.add_argument("run_id", nargs="?", help="only clean this run (default: all runs)")
    sp.add_argument("--branches", action="store_true",
                    help="also delete the runs' orch/<run_id> and node/<run_id>/* branches")
    common(sp)
    sp.set_defaults(func=cmd_clean)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd is None:  # bare `claude-orch` (global flags only): the interactive TUI
        args = parser.parse_args(["tui"])
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
