"""ConflictResolverSessionRunner: resolves one merge conflict in place."""

from __future__ import annotations

from ..execution.session import SessionContext, SessionRunner
from ..types import PermissionTier

RESOLVER_ROLE = """\
You are a merge-conflict resolver for claude-orch. You resolve exactly one merge
in progress, preserving the intent of both sides. You do not make unrelated
changes."""

RESOLVER_INSTRUCTIONS = """\
The current directory contains a git merge in progress with conflicts. The
branch `{branch}` (work for node `{node_id}`) is being merged into the
integration branch `{integration}`.

Node task, for context:
{task}

Conflicted files:
{files}

Edit each conflicted file to remove all conflict markers (<<<<<<<, =======,
>>>>>>>) and produce a correct combined result. Do NOT run git commands; the
orchestrator stages and commits once you report success.

Respond with status "success" only if every conflict is resolved, otherwise
"failure"; a summary of how you resolved them; artifact_paths = []; and
self_report = {{"resolved_files": [...], "notes": "..."}}.
"""


class ConflictResolverSessionRunner(SessionRunner):
    def effective_tier(self, context: SessionContext) -> PermissionTier:
        # Needs to edit files, but never needs shell: git is driven by GitManager.
        return PermissionTier.WRITE

    def system_prompt(self, context: SessionContext) -> str | None:
        return RESOLVER_ROLE

    def build_command(self, context: SessionContext) -> str:
        files = context.extra.get("conflicted_files") or []
        return RESOLVER_INSTRUCTIONS.format(
            branch=context.extra.get("branch", "?"),
            node_id=context.node_id,
            integration=context.extra.get("integration_branch", "?"),
            task=context.task,
            files="\n".join(f"- {f}" for f in files) or "(unknown)",
        )
