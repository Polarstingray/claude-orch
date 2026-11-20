# claude-orch

Orchestrate a task as a graph of headless Claude Code sessions. A planner
session breaks your prompt into nodes. Each node runs as its own `claude -p`
session in its own git worktree, one at a time. The work is checked both from
the node's own report and by independent checks, then merged into an
integration branch. The run asks you for approval when a decision is needed.

The full design is in [`docs/claude-orch-design.tex`](docs/claude-orch-design.tex).

## Install

```sh
uv tool install .          # or: uv sync && uv run claude-orch ...
```

It needs Python ≥ 3.11, git, and an authenticated `claude` CLI.

## Usage

```sh
cp claude-orch.example.toml /path/to/repo/claude-orch.toml   # set budget.run_ceiling_usd
cd /path/to/repo
claude-orch run "add input validation to the signup form, with tests"
claude-orch run "..." --budget 3 --no-tui    # plain console output instead of the TUI
claude-orch status [RUN_ID] [--json]
claude-orch approve APPROVAL_ID [--deny]     # from any terminal or a notification
claude-orch resume RUN_ID                    # after a crash, quit, or halt
```

TUI keys: `a` approve, `d` deny, `q` pause and quit. You can resume a paused
run later.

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
  for every approval request.

## Development

```sh
uv sync
uv run pytest
```

Tests use a scripted fake `claude` binary (`tests/fakes/fake_claude.py`), so
they never call the real CLI.
