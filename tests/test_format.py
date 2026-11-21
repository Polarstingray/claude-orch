import json

from claude_orch.observability.format import (
    describe_change,
    format_approval,
    format_payload,
    kind_label,
    one_line,
    raw_payload_json,
    summarize_approval,
    truncate,
    truncate_lines,
)
from claude_orch.planning.changes import (
    AddNodeChange,
    ChangeEdgeChange,
    ChangePermissionChange,
    ChangeRoleChange,
    RemoveNodeChange,
)
from claude_orch.planning.node import Node, Role
from claude_orch.types import ApprovalKind, PermissionTier

PLAN_PAYLOAD = {
    "grants": [{"node_id": "impl", "role": "engineer", "from": "read_only", "to": "write",
                "reason": "planned tier", "task": "write code"}],
    "plan_summary": "- legacy",
    "plan": [
        {"id": "spec", "role": "planner", "task": "read\nthe spec", "dependencies": [],
         "permission_tier": "read_only", "requested_tier": None},
        {"id": "impl", "role": "engineer", "task": "write code", "dependencies": ["spec"],
         "permission_tier": "read_only", "requested_tier": "write"},
    ],
    "checks": [{"node_id": "impl", "command": "pytest -q"}],
}


def test_plan_lists_every_node_with_role_task_deps_and_tier():
    text = format_payload("escalation", PLAN_PAYLOAD)
    assert text.splitlines()[:7] == [
        "Plan (2 nodes):",
        "  1. spec [planner]  tier: read_only",
        "    deps: none",
        "    task: read the spec",
        "  2. impl [engineer]  tier: read_only -> write (needs approval)",
        "    deps: spec",
        "    task: write code",
    ]
    assert "Elevated access requested:\n  impl [engineer]: read_only -> write" in text
    assert "planned tier" not in text  # boilerplate reason is noise
    assert "Custom check commands (run by the orchestrator):\n  impl: pytest -q" in text
    assert kind_label("escalation", PLAN_PAYLOAD) == "plan approval"


def test_plan_falls_back_to_legacy_summary_and_notes_no_escalation():
    text = format_payload("escalation", {"grants": [], "plan_summary": "- a [x] tier=read_only\n- b"})
    assert text.splitlines() == ["Plan:", "  - a [x] tier=read_only", "  - b", "",
                                 "No elevated access requested."]


def test_single_escalation_shows_node_tier_reason_and_task():
    payload = {"grants": [{"node_id": "b", "role": "dev", "from": "write", "to": "shell",
                           "reason": "needs to run\nthe tests", "task": "fix it"}]}
    text = format_payload(ApprovalKind.ESCALATION, payload)
    assert text.splitlines() == [
        "Elevated access requested:",
        "  b [dev]: write -> shell — needs to run the tests",
        "    task: fix it",
    ]
    assert kind_label("escalation", payload) == "escalation"


def test_describe_change_one_line_per_type():
    node = Node(id="n2", role=Role("tester", "p"), task="write\ntests", dependencies=["n1"],
                requested_tier=PermissionTier.SHELL)
    entries = [
        AddNodeChange.of(node, dependents=["n3"]).to_log_entry(),
        RemoveNodeChange.of("n4", "obsolete").to_log_entry(),
        ChangeEdgeChange.of("add", "n1", "n3").to_log_entry(),
        ChangeEdgeChange.of("remove", "n1", "n5").to_log_entry(),
        ChangeRoleChange.of("n1", Role("reviewer", "x"), task="review").to_log_entry(),
        ChangePermissionChange.of("n1", PermissionTier.WRITE).to_log_entry(),
    ]
    lines = [describe_change(e) for e in entries]
    assert lines == [
        "add node n2 [tester] tier=shell deps=n1 before n3: write tests",
        "remove node n4 (obsolete)",
        "add dependency n1 -> n3",
        "remove dependency n1 -> n5",
        "change role of n1 to [reviewer], new task: review",
        "set tier of n1 to write",
    ]
    assert all("\n" not in ln for ln in lines)
    assert describe_change({"change_type": "change_permission",
                            "payload": {"node_id": "a", "tier": "shell", "previous": "write"}}) \
        == "set tier of a write -> shell"


def test_replan_shows_each_change_on_one_line_and_trigger():
    payload = {"change": RemoveNodeChange.of("x").to_log_entry(), "trigger": "node x\nfailed",
               "node_id": "x"}
    assert format_payload("replan", payload) == "Proposed change:\n  - remove node x\nTrigger: node x failed"
    many = {"changes": [ChangeEdgeChange.of("add", "a", "b").to_log_entry(),
                        RemoveNodeChange.of("c").to_log_entry()]}
    assert format_payload("replan", many).splitlines() == [
        "Proposed changes:", "  - add dependency a -> b", "  - remove node c"]


def test_retry_budget_and_merge_conflict():
    retry = format_payload("retry_ceiling", {
        "node_id": "a", "what": "build", "role": "impl", "why": "tests fail",
        "attempts": [{"attempt_number": 1, "final_status": "failed",
                      "verification_result": {"detail": "pytest: 2 failed"}}],
    })
    assert "Node: a [impl]" in retry and "Why: tests fail" in retry
    assert "  #1 failed: pytest: 2 failed" in retry
    planning = format_payload("retry_ceiling", {"stage": "planning", "last_error": "bad json"})
    assert "Stage: planning" in planning and "Last error: bad json" in planning

    budget = format_payload("budget_ceiling", {"scope": "run", "spent_usd": 4.99, "ceiling_usd": 5,
                                               "new_ceiling_usd": 7.5, "note": "n"})
    assert budget.splitlines() == ["Scope: run", "Spent: $4.9900 of $5.0000",
                                   "Approving raises the run ceiling to $7.5000."]

    merge = format_payload("merge_conflict", {
        "node_id": "a", "branch": "node/r/a", "integration_branch": "orch/r",
        "conflicted_files": ["x.py"], "resolver_status": "failure", "reason": "markers",
        "unresolved_markers": ["x.py"],
    })
    assert "Merge: node/r/a -> orch/r" in merge and "Conflicted files:\n  x.py" in merge
    assert "Resolver: failure" in merge


def test_unknown_kind_and_malformed_payload_never_raise():
    assert format_payload("mystery", {"a": 1, "handled": True, "b": "x\ny"}) == "a: 1\nb: x y"
    # grants is the wrong type: falls back to the generic listing
    assert "grants: 5" in format_payload("escalation", {"grants": 5})
    assert format_payload("replan", None) == "Proposed changes:\n  (none)"


def test_format_approval_header():
    text = format_approval("replan", "Replan: remove node x",
                           {"change": RemoveNodeChange.of("x").to_log_entry()}, "ap-1")
    assert text.startswith("[replan] Replan: remove node x\nid: ap-1\n\nProposed change:")


def test_truncation_helpers():
    assert truncate("abcdef", 4) == "abc…" and truncate("abc", 4) == "abc" and truncate("x", 0) == ""
    assert one_line("a\n  b\tc", 4) == "a b…"
    text = "\n".join(f"line {i}" for i in range(50))
    cut = truncate_lines(text, 40)
    assert len(cut) <= 40 and cut.startswith("line 0\nline 1") and cut.endswith("more lines)")
    assert truncate_lines("x" * 100, 10) == "x" * 9 + "…"
    assert truncate_lines("short", 40) == "short"


def test_summarize_approval_is_bounded():
    s = summarize_approval("escalation", "Approve plan", PLAN_PAYLOAD, limit=80)
    assert len(s) <= 80 and s.startswith("plan approval: Approve plan\nPlan (2 nodes):")


def test_raw_payload_json_round_trips():
    raw = raw_payload_json({**PLAN_PAYLOAD, "handled": True})
    assert json.loads(raw) == PLAN_PAYLOAD
