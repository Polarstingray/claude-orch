# claude-orch

Orchestrate a task as a graph of headless Claude Code sessions. A planner
session breaks your prompt into nodes. Each node runs as its own `claude -p`
session in its own git worktree, one at a time. The work is checked both from
the node's own report and by independent checks, then merged into an
integration branch. The run asks you for approval when a decision is needed.

The full design is in [`docs/claude-orch-design.tex`](docs/claude-orch-design.tex).

## Install

```sh
uv tool install --editable .   # or: uv sync && uv run claude-orch ...
```

Install with `--editable` so that the installed `claude-orch` keeps running
the current source. A plain `uv tool install .` copies a snapshot that goes
stale when the source changes, and you would have to reinstall after each
change.

It needs Python ≥ 3.11, git, and an authenticated `claude` CLI.

## Usage

```sh
cd /path/to/repo
claude-orch init                             # writes ./claude-orch.toml; set budget.run_ceiling_usd
claude-orch                                  # open the TUI and type the task (same as `claude-orch tui`)
claude-orch run "add input validation to the signup form, with tests"
claude-orch run "..." --budget 3 --no-tui    # plain console output instead of the TUI
claude-orch run "implement docs/spec.md" -y  # skip the uncommitted-file confirmation
claude-orch status [RUN_ID] [--json]
claude-orch approve APPROVAL_ID [--deny]     # from any terminal or a notification
claude-orch resume RUN_ID                    # after a crash, quit, or halt
claude-orch clean [RUN_ID] [--branches]      # remove leftover worktrees (keeps branches by default)
```

Configuration is layered. The global config at
`$XDG_CONFIG_HOME/claude-orch/config.toml` (default
`~/.config/claude-orch/config.toml`, written by `claude-orch init --global`)
is the baseline. The repo-local `claude-orch.toml` (or `--config FILE`)
overrides it key by key, and tables are merged. CLI flags such as `--budget`
override both. `claude-orch init` refuses to overwrite an existing file unless
you pass `--force`.

Runs work in worktrees checked out from `HEAD`. Before planning, `run` looks
for file paths in the prompt. If any of them is untracked, modified but not
committed, or outside the repository, it warns and asks whether to continue
(a dialog in the TUI, `y/N` in the console; `--yes` skips the question). It
also prints a note when the working tree is dirty. Repository files the prompt
mentions, such as a design document, are listed in every node's context. The
planner aims for at most `[planning] max_nodes` nodes (default 8).

TUI keys: `a` approve, `d` deny, `r` toggle the raw JSON payload of the
current approval (attempt histories are shortened to number, status and
detail; `claude-orch status RUN_ID --json` has the full payload), `m` focus the message input (`Esc` leaves it), `q` pause and
quit. You can resume a paused run later.

`claude-orch` with no arguments, `claude-orch tui`, or `claude-orch run`
without a prompt opens the TUI with a text input: type the task and press
Enter to start the run. The uncommitted-file check runs on the submitted task
and asks for confirmation in a dialog; declining puts the task back in the
input for editing. `tui` takes the same `--repo`, `--config`, `--budget` and
`-y` options as `run`. The run's initial prompt is always shown in a header
pane, including for resumed runs.

While a run is going, the same input sends follow-up messages. Each one is
queued and, at the run loop's next safe point (between nodes, once a pending
approval is settled), becomes a replanning round with your text as context.
The planner's proposed changes go through the normal approval policy.
User-initiated replans count toward `replans_used` but are not refused by
`max_replans`. Sending a message to a paused or halted run resumes it (like
`claude-orch resume`); the message is handled at the run loop's first safe
point, after any pending approval has been settled. A completed run does not
accept messages.

Approval requests are shown as readable text in the TUI, the `--no-tui`
console, `claude-orch status RUN_ID` and notifications: a plan lists each node
with its id, role, task, dependencies and tier; an escalation lists which nodes
ask for which tier; a replan lists each proposed change on one line. Use
`claude-orch status [RUN_ID] --json` for the raw payloads.

While a session is working and has not printed anything yet, a spinner shows
the current phase: planning, running node `<id>`, verifying, merging or
resolving a merge conflict. It appears in the TUI status bar and, with
`--no-tui`, on the console when stdout is a terminal. Nothing is drawn when
the output is piped or redirected.

When a run completes, the TUI opens a summary pane, and the same overview is
printed after the TUI exits, at the end of a `--no-tui` run, and by
`claude-orch status RUN_ID`. It lists each node with a one-line summary,
attempts and cost, the total cost and tokens, the integration branch
`orch/<run_id>` with a `git diff --stat` against the run's base commit, and
the commands to inspect and merge the work, e.g. `git log main..orch/<run_id>`
and `git switch main && git merge orch/<run_id>`. Costs of nodes that a replan
removed are listed separately. Runs without a recorded base branch fall back
to the base commit in these commands, and `git merge` is shown without the
`git switch`.

## How it works

- **Planning.** A read-only planner session proposes nodes (role, task,
  dependencies, permission tier, optional check commands).
- **Least privilege.** Every node starts at `read_only`. Before execution
  starts, you approve all the tier increases the plan asks for (`write`,
  `shell`) in one batch, together with any custom check commands. Tiers map
  to `--tools`/`--allowedTools` with `--permission-mode dontAsk`.
- **Git.** The run works on its own `orch/<run_id>` branch in its own
  worktree. Each node gets a `node/<run_id>/<node_id>` worktree branched from
  the integration tip. Your checkout is never touched. Merge conflicts go to a
  resolver session first, and to you only if that fails.
- **Verification.** A node passes only when its self-report says success *and*
  the checks pass: artifacts exist, the diff is non-empty when a change was
  expected, the logs show no uncaught errors, and any custom commands succeed.
  If the self-report and the checks disagree, the run flags it as a
  **mismatch**.
- **Retries and replanning.** A failed node is retried with feedback (3 times
  by default). Replanning starts when a node needs input or runs out of
  retries. Each proposed change goes through the per-change-type approval
  policy. If replanning doesn't help, the run halts and escalates with the
  full attempt history.
- **Budget.** Run and per-node ceilings in USD. Reaching either one halts the
  run until you approve an extension.
- **Persistence.** All state lives in `<repo>/.claude-orch/state.db` (SQLite).
  `resume` never re-runs a node that already succeeded.
- **Notifications.** Desktop (`notify-send`/macOS) and/or an ntfy-style webhook
  for every approval request, with the same readable summary (truncated to
  about 600 characters) and the approve/deny commands.

## Development

```sh
uv sync
uv run pytest
```

Tests use a scripted fake `claude` binary (`tests/fakes/fake_claude.py`), so
they never call the real CLI.
