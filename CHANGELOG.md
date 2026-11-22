# Changelog

All notable changes to claude-orch are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

The items under "Planned — later" have not been implemented yet. Each planned
item is meant to work as a self-contained task. Paths are relative to the
repository root (source paths are relative to `src/claude_orch/`).

### Planned — later

#### GitHub and CI integration (opt-in)
- When a run finishes, optionally push the integration branch, opening a PR if
  configured, and wait for CI. If CI fails, start a triage-and-fix loop: fetch
  the failing job logs, run a fix node, push, and wait again. The loop stops
  after a configured number of attempts or when the budget is reached. This is
  off by default because not every repo has CI, and it needs explicit approval
  before the first push.
- Creating CI tests should be something the planner naturally proposes when the
  repo has no CI and the feature is enabled.

#### Allow copying from the TUI (Patch)
- unable to copy from the TUI

#### TUI resizing
- The TUI can be difficult to see on a regular sized terminal. The user will be
  able to change the sizing of the TUI to more easily display its content.

## [0.2.0] - 2026-11-22

### Added
- **GitHub Actions:** `ci.yml` runs the test suite on Python 3.11–3.13 and
  builds the package on every push to `main` and every pull request.
  `release.yml` publishes a GitHub release (wheel, sdist and the matching
  changelog section) when a `v*` tag is pushed.
- **Layered configuration:** a global config at
  `$XDG_CONFIG_HOME/claude-orch/config.toml` (default
  `~/.config/claude-orch/config.toml`) is the baseline. The repo-local
  `claude-orch.toml` (or `--config FILE`) overrides it key by key, and tables
  are deep-merged. CLI flags such as `--budget` override both (`config.py`,
  `load`, `global_config_path`, `deep_merge`).
- **`claude-orch init`:** writes the example config to `./claude-orch.toml`
  (or to `--repo`). `--global` writes the global config instead and creates
  its parent directories. An existing file is never overwritten unless
  `--force` is given.
- **`claude-orch clean [RUN_ID]`:** removes leftover worktrees under
  `.claude-orch/worktrees/` for every run, or only RUN_ID, then runs
  `git worktree prune`. Branches are kept unless `--branches` is given, which
  deletes `orch/<run_id>` and `node/<run_id>/*` (`git/manager.py`,
  `clean_worktrees`).
- **Uncommitted-file warnings:** before planning, `claude-orch run` detects
  file paths mentioned in the prompt and classifies each with git as tracked,
  modified-uncommitted, untracked, missing or outside the repository
  (`prompt_files.py`, `scan_prompt`). If any is untracked, modified but
  uncommitted, or outside the repository, it warns and asks whether to
  continue: a confirmation dialog in the TUI (`observability/tui.py`,
  `ConfirmScreen`), a `y/N` prompt in the console, and `--yes`/`-y` to skip
  it. A general note is printed (and shown in the TUI log) when the working
  tree is dirty.
- **Design-document driven runs:**
  - the planner's node limit is configurable as `[planning] max_nodes`
    (default 8; see "Changed");
  - repository files referenced by the prompt (and present in the node's
    worktree) are listed in every node's prompt under "Files referenced by the
    run prompt" (`execution/context.py`, `build_referenced_files_section`), so
    nodes know a source spec exists.
- **Readable plans and approvals:** approval requests are shown as readable
  text instead of raw JSON in the TUI approval panel (`observability/tui.py`,
  `_show_approval`), the `--no-tui` console observer (`cli.py`,
  `_console_observer`) and `claude-orch status RUN_ID`. A plan lists each node
  with its id, role, task, dependencies and tier (the plan-approval payload now
  carries a structured `plan` list); an escalation shows which nodes ask for
  which tier and why; a replan shows each proposed change on one line; retry,
  budget and merge-conflict requests get their own summaries. The formatting
  lives in pure functions in `observability/format.py` (`format_payload`,
  `describe_change`, `summarize_approval`).
  - the raw payload stays available: `r` in the TUI toggles raw JSON (with
    attempt histories shortened to number, status and detail), and
    `claude-orch status --json` includes the raw pending approval payloads
    (for every run in the list view too).
  - notification bodies (`observability/notify.py`) use the same readable
    summary, truncated at a line boundary to about 600 characters.
- **Activity indicator:** while a phase is running and its session has printed
  nothing yet, a spinner shows what is happening: "planning", "running node
  `<id>`", "verifying `<id>`", "merging `<id>`" or "resolving merge conflict
  for `<id>`". It is hidden when output arrives, when the phase ends, and while
  an approval is pending.
  - new `PhaseStarted` / `PhaseEnded` events and a `phase(bus, run_id, name,
    node_id)` context manager (`events.py`). They are published by the
    orchestrator (planning, replanning and node execution), the
    `VerificationEngine` (verification), and `GitManager` (merging, and
    conflict resolution around the resolver session). Both components take an
    optional `bus`.
  - `observability/activity.py`: `ActivityTracker`, a pure state machine fed
    with bus events, and `ConsoleSpinner`.
  - TUI: the status bar is animated by a Textual timer (`OrchApp.activity_text`).
  - `--no-tui`: the spinner draws only when `sys.stdout.isatty()`, from a
    background thread with carriage-return redraws. Every console line is
    printed under the spinner's lock after its line has been erased, so log
    lines are never corrupted.
- **Completion summary:** when a run completes, claude-orch shows a success
  message and an overview: each node with a one-line summary, its status,
  attempts, retries and cost; total cost and tokens (planning cost included);
  attempts, retries and replans; the integration branch `orch/<run_id>`; a
  `git diff --stat` of that branch against the run's base commit; and the
  exact commands to inspect or merge the work (`git log <base>..orch/<run_id>`,
  `git diff <base>...orch/<run_id>`, `git switch <base> && git merge
  orch/<run_id>`), using the run's actual base branch. If no base branch was
  recorded (older runs or a detached HEAD), the base commit is used instead
  and the merge command is a plain `git merge orch/<run_id>`. Cost spent on
  nodes that a replan removed is listed separately.
  - `observability/summary.py`: pure `summarize_state` (a `RunState` to a
    `CompletionSummary`) and `render_summary` (plain text), plus
    `build_completion_summary`, which loads the run from the StateStore and
    asks git for the diff stat.
  - the base branch is now stored as `runs.base_branch` (new column, added
    automatically to existing databases). For older runs without a stored base
    commit, it is inferred with `git merge-base` and persisted, unless the
    merge-base is the branch tip itself (the branch was already merged), in
    which case nothing is guessed. If the base is unknown or the branch or
    commit is gone, the summary says the diff is unavailable.
  - shown in a dedicated TUI pane when the run completes, printed after the
    TUI exits and at the end of `--no-tui` runs, and printed by
    `claude-orch status <run_id>` for completed runs.
- **Interactive prompt in the TUI:** `claude-orch` with no arguments, the new
  `claude-orch tui` command, or `claude-orch run` without a prompt opens the
  TUI with a text input for the task. The run starts when the task is
  submitted. The uncommitted-file check and config layering are the same as
  for `run PROMPT` (`cli.py`, `_check_prompt`); its warning is a confirmation
  dialog, and declining puts the task back in the input.
  - a header pane always shows the run's initial prompt; for resumed runs it
    is loaded from the StateStore.
  - follow-up messages: while a run is going (or paused/halted), the same
    input (`m` to focus) sends a message. `Orchestrator.send_message` queues
    it thread-safely; the run loop drains the queue at its next safe point and
    calls `request_replan(trigger, user_message=text)` (new keyword), which
    passes the text to the planner. Proposed changes go through the normal
    approval policy. User-initiated replans count toward `replans_used` but
    are not refused by `max_replans`. A message to a paused or halted run
    resumes it, and is handled once any pending approval has been settled;
    completed runs do not accept messages.

### Changed
- `claude-orch` with no arguments now opens the interactive TUI instead of
  exiting with a usage error, and the `PROMPT` argument of `claude-orch run` is optional
  (`--no-tui` still requires it).
- Approval requests are shown as readable text instead of raw JSON in the TUI,
  the console observer, `claude-orch status RUN_ID` and notifications.
- The planner's "prefer 1-8 nodes" instruction (`planning/planner.py`,
  `INITIAL_INSTRUCTIONS`) now uses `[planning] max_nodes`.
- `claude-orch.example.toml` now ships as package data under
  `src/claude_orch/` and is loaded with `importlib.resources`.
- `claude-orch status RUN_ID` prints the completion summary for completed
  runs.
- README: recommends `uv tool install --editable .`, and documents config
  layering, `init`, `clean`, prompt-file warnings, `max_nodes`, readable
  approvals, the activity indicator, the completion summary and the
  interactive TUI.

### Fixed
- **Resuming a run paused at an approval:** an approval still pending when the
  run paused is announced again on `claude-orch resume`. Before, the TUI never
  showed it, `a`/`d` did nothing, `--no-tui` printed no approve command, and
  the run waited forever (`orchestrator.py`, `_resume_loaded`;
  `permissions/approval.py`, `ApprovalGate.announce_pending`).

## [0.1.0] - 2026-11-20

The first version, implementing `docs/claude-orch-design.tex`.

### Added
- **Core:** shared enums and ids, a synchronous `EventBus` with event
  dataclasses, and TOML configuration. A run budget is required, and
  `CLAUDE_ORCH_CLAUDE_BIN` overrides the `claude` binary.
- **Persistence:** a `StateStore` interface with a SQLite implementation (WAL
  mode, one transaction per write) covering runs, nodes, attempts, the change
  log, approvals, costs and artifacts.
- **Graph model:**
  - nodes with a state-transition table;
  - a DAG with cycle rejection and topological ordering;
  - five `GraphChange` commands with apply and revert, and a change log with
    rollback.
- **Sessions:**
  - a Template Method `SessionRunner` around headless `claude -p` with
    stream-json output and permission tiers mapped to `--tools` and
    `--allowedTools`;
  - worker, planner and conflict-resolver runners;
  - artifact-based context passing between dependent nodes.
- **Verification:** artifact-exists, non-empty-diff, no-uncaught-errors and
  custom command checks. If a node's self-report disagrees with the checks, the
  run flags a mismatch.
- **Permissions and approval:**
  - every node starts read-only;
  - tier escalations are approved in one batch at plan time;
  - approval policies are set per change type;
  - approvals are idempotent, can be resolved from another process, and
    decisions made while the orchestrator is down are re-applied on resume.
- **Git:**
  - an integration branch `orch/<run_id>` and a worktree per node;
  - merges into the integration branch, with conflicts going to a resolver
    session first and to the user only if that fails;
  - `.claude-orch/` is added to `.git/info/exclude`.
- **Budget:** run and per-node USD ceilings. Reaching either one halts the run
  until the user approves an extension.
- **Orchestrator:**
  - run loop with retries and feedback;
  - replanning when a node needs input or runs out of retries;
  - halt and escalate with the full attempt history;
  - resume that never re-runs a node that already succeeded.
- **Observability:** desktop (`notify-send`/macOS) and ntfy-style webhook
  notifications, and a Textual TUI with graph, session output, log and approval
  panes.
- **CLI:** `run`, `resume`, `status` and `approve`, plus
  `claude-orch.example.toml`.

### Fixed
- The integration worktree is now released whenever a run stops (completed,
  paused, halted or crashed). Before this fix, `orch/<run_id>` stayed checked
  out under `.claude-orch/worktrees/` after completion, so
  `git checkout orch/<run_id>` failed with "already used by worktree".
  Resuming a completed run now cleans up a stale worktree.

[Unreleased]: https://github.com/Polarstingray/claude-orch/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/Polarstingray/claude-orch/releases/tag/v0.2.0
