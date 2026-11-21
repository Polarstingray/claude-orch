"""WorkerSessionRunner: executes one node's task in its worktree."""

from __future__ import annotations

from .context import build_referenced_files_section
from .session import SessionContext, SessionRunner

WORKER_INSTRUCTIONS = """\
You are one node in an orchestrated graph of Claude Code sessions. Complete ONLY
the task below, working in the current directory (a dedicated git worktree for
this node). Do not commit; the orchestrator commits and merges your changes.

When finished, respond with a JSON object matching the required schema:
- "status": "success" if the task is fully done, "failure" if you could not do it,
  or "needs_input" if you are blocked (e.g. you need more permissions or a decision).
- "summary": one human-readable paragraph describing what you did.
- "artifact_paths": paths of any reports/files you produced for later nodes.
  Write such files into the artifacts directory: {artifacts_dir}
- "self_report": role-specific structured details (files changed, tests run, notes
  for downstream nodes, open questions).
- "requested_tier" (optional): if blocked on permissions, one of
  "read_only", "write", "shell". Your current tier is "{tier}".
"""


class WorkerSessionRunner(SessionRunner):
    def build_command(self, context: SessionContext) -> str:
        parts = [
            WORKER_INSTRUCTIONS.format(
                artifacts_dir=context.artifacts_dir or "(none)", tier=context.tier.value
            ),
        ]
        if context.dependency_summary:
            parts.append("## Context from completed upstream nodes\n" + context.dependency_summary)
        run_prompt = context.extra.get("run_prompt")
        if run_prompt:
            parts.append(f"## Overall goal of this run (for orientation only)\n{run_prompt}")
        referenced = build_referenced_files_section(context.extra.get("referenced_files") or [])
        if referenced:
            parts.append("## Files referenced by the run prompt\n" + referenced)
        feedback = context.extra.get("previous_failures")
        if feedback:
            parts.append("## Previous attempts at this task failed\n" + feedback)
        parts.append(f"## Your task (node `{context.node_id}`, role: {context.role_name})\n{context.task}")
        return "\n\n".join(parts)
