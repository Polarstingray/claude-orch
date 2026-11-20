import json

import pytest

from claude_orch.execution import (
    ArtifactManager,
    ClaudeCli,
    SessionContext,
    WorkerSessionRunner,
    build_argv,
    build_dependency_summary,
    extract_payload,
)
from claude_orch.execution.cli import Invocation
from claude_orch.git import ConflictResolverSessionRunner
from claude_orch.planning import Graph
from claude_orch.planning.planner import PlannerError, PlannerSession, ReplanTrigger
from claude_orch.types import PermissionTier

OK = {"status": "success", "summary": "did it", "artifact_paths": [], "self_report": {"files": ["a.py"]}}


def ctx(tmp_path, tier=PermissionTier.WRITE, **kw):
    return SessionContext(run_id="r1", cwd=tmp_path, tier=tier, task="do the thing",
                          node_id="n1", role_name="impl", role_prompt="you implement", **kw)


def tools_in(call):
    argv = call["argv"]
    return argv[argv.index("--tools") + 1].split(",")


def test_argv_applies_tier(tmp_path):
    argv = build_argv("claude", Invocation("hi", PermissionTier.READ_ONLY, tmp_path, model="sonnet",
                                           max_budget_usd=0.5))
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert "--max-budget-usd" in argv and "--model" in argv


def test_worker_success_and_streaming(tmp_path, fake_claude):
    fake_claude.set([{"payload": OK, "cost": 0.25, "tokens": 500}])
    out = []
    res = WorkerSessionRunner(ClaudeCli(fake_claude.bin)).run(ctx(tmp_path, on_output=out.append))
    assert res.succeeded and res.summary == "did it" and res.self_report == {"files": ["a.py"]}
    assert res.cost_usd == 0.25 and res.tokens == 500
    assert any("working on it" in o for o in out)
    call = fake_claude.calls()[0]
    assert "Bash" not in tools_in(call) and "Edit" in tools_in(call)
    assert call["argv"][call["argv"].index("--append-system-prompt") + 1] == "you implement"


@pytest.mark.parametrize("rule,needle", [
    ({"payload": OK, "exit": 1}, "exited with code 1"),
    ({"payload": None, "result_text": "no json here"}, "did not contain"),
    ({"payload": {"status": "great"}}, "malformed"),
    ({"payload": OK, "is_error": True}, "reported an error"),
])
def test_infrastructure_failures(tmp_path, fake_claude, rule, needle):
    fake_claude.set([rule])
    res = WorkerSessionRunner(ClaudeCli(fake_claude.bin)).run(ctx(tmp_path))
    assert res.infrastructure_failure and needle in res.error


def test_missing_binary(tmp_path):
    res = WorkerSessionRunner(ClaudeCli("/nonexistent/claude")).run(ctx(tmp_path))
    assert res.infrastructure_failure and "failed to start" in res.error


def test_timeout(tmp_path, fake_claude):
    fake_claude.set([{"payload": OK, "sleep": 5}])
    res = WorkerSessionRunner(ClaudeCli(fake_claude.bin), timeout_s=0.5).run(ctx(tmp_path))
    assert res.infrastructure_failure and "timed out" in res.error


def test_extract_payload_from_text():
    assert extract_payload({"result": "Here:\n```json\n{\"status\": \"success\"}\n```"}) == {"status": "success"}
    assert extract_payload({"result": "noise {\"a\": 1} trailing"}) == {"a": 1}
    assert extract_payload({"result": 42}) is None


def test_planner_initial_graph(tmp_path, fake_claude):
    nodes = [
        {"id": "design", "role": {"name": "architect", "system_prompt": "design"}, "task": "plan",
         "depends_on": [], "permission_tier": "read_only"},
        {"id": "impl", "role": {"name": "impl", "system_prompt": "code"}, "task": "build",
         "depends_on": ["design"], "permission_tier": "shell",
         "checks": [{"kind": "command", "command": "true"}]},
    ]
    fake_claude.set([{"payload": {**OK, "self_report": {"nodes": nodes}}}])
    planner = PlannerSession(ClaudeCli(fake_claude.bin))
    out = planner.propose_initial_graph(ctx(tmp_path, tier=PermissionTier.SHELL))
    assert [n.id for n in out] == ["design", "impl"]
    impl = out[1]
    assert impl.permission_tier is PermissionTier.READ_ONLY
    assert impl.requested_tier is PermissionTier.SHELL and impl.expects_change
    assert impl.checks[0]["command"] == "true"
    # planner always runs read-only, whatever tier the context says
    assert tools_in(fake_claude.calls()[0]) == ["Read", "Grep", "Glob"]


def test_planner_rejects_cycle(tmp_path, fake_claude):
    nodes = [
        {"id": "a", "role": {"name": "r", "system_prompt": ""}, "task": "t", "depends_on": ["b"], "permission_tier": "write"},
        {"id": "b", "role": {"name": "r", "system_prompt": ""}, "task": "t", "depends_on": ["a"], "permission_tier": "write"},
    ]
    fake_claude.set([{"payload": {**OK, "self_report": {"nodes": nodes}}}])
    with pytest.raises(PlannerError):
        PlannerSession(ClaudeCli(fake_claude.bin)).propose_initial_graph(ctx(tmp_path))


def test_planner_changes(tmp_path, fake_claude):
    changes = [
        {"type": "add_node", "node": {"id": "fix", "role": {"name": "f", "system_prompt": ""},
                                      "task": "fix", "depends_on": [], "permission_tier": "write"}},
        {"type": "remove_node", "node_id": "old", "reason": "obsolete"},
        {"type": "change_permission", "node_id": "x", "tier": "shell"},
    ]
    fake_claude.set([{"match": "replanning checkpoint", "payload": {**OK, "self_report": {"changes": changes}}}])
    out = PlannerSession(ClaudeCli(fake_claude.bin)).propose_changes(
        ctx(tmp_path), ReplanTrigger("node failed", "x"), Graph())
    assert [c.change_type.value for c in out] == ["add_node", "remove_node", "change_permission"]


def test_resolver_runs_at_write(tmp_path, fake_claude):
    fake_claude.set([{"match": "conflict", "payload": OK}])
    c = ctx(tmp_path, tier=PermissionTier.READ_ONLY, extra={"conflicted_files": ["a.py"], "branch": "node/n1"})
    res = ConflictResolverSessionRunner(ClaudeCli(fake_claude.bin)).run(c)
    assert res.succeeded
    assert "Bash" not in tools_in(fake_claude.calls()[0]) and "Edit" in tools_in(fake_claude.calls()[0])


def test_dependency_summary(tmp_path):
    am = ArtifactManager(tmp_path, "r1")
    report = am.node_dir("a") / "report.md"
    report.write_text("# findings\nall good")
    am.write_result("a", {"summary": "analyzed", "self_report": {"k": 1}, "artifact_paths": [str(report)]})
    text = build_dependency_summary(am, ["a", "missing"], {"a": "analyze"})
    assert "analyzed" in text and "all good" in text and "no result artifact" in text
    assert json.loads(am.result_path("a").read_text())["summary"] == "analyzed"
