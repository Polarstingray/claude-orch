from claude_orch.execution import SessionResult
from claude_orch.execution.context import ArtifactManager
from claude_orch.planning import Node, Role
from claude_orch.verification import VerificationEngine, VerifyEnv

from conftest import git


def node(expects_change=True, checks=()):
    return Node(id="n1", role=Role("impl", ""), task="t", expects_change=expects_change,
                checks=list(checks))


def env_for(repo, tmp_path):
    am = ArtifactManager(tmp_path / "state", "r1")
    am.write_result("n1", {"summary": "x"})
    return VerifyEnv(workdir=repo, base_ref="HEAD", artifacts_dir=am.node_dir("n1"))


def test_all_pass(git_repo, tmp_path):
    (git_repo / "new.py").write_text("x = 1\n")
    res = SessionResult("success", "ok", artifact_paths=["new.py"])
    vr = VerificationEngine().verify(node(checks=[{"kind": "command", "command": "test -f new.py"}]),
                                     res, env_for(git_repo, tmp_path))
    assert vr.passed and not vr.mismatch, vr.to_dict()
    assert len(vr.outcomes) == 4


def test_mismatch_when_self_success_but_diff_empty(git_repo, tmp_path):
    vr = VerificationEngine().verify(node(), SessionResult("success", "ok"), env_for(git_repo, tmp_path))
    assert not vr.passed and vr.mismatch
    assert [o.name for o in vr.failed_checks] == ["git_diff_non_empty"]


def test_diff_detects_new_commits(git_repo, tmp_path):
    base = git(git_repo, "rev-parse", "HEAD").strip()
    (git_repo / "f").write_text("y")
    git(git_repo, "add", "f"); git(git_repo, "commit", "-qm", "c")
    env = env_for(git_repo, tmp_path)
    env.base_ref = base
    assert VerificationEngine().verify(node(), SessionResult("success"), env).passed


def test_mismatch_when_self_failure_but_checks_pass(git_repo, tmp_path):
    vr = VerificationEngine().verify(node(expects_change=False), SessionResult("failure", "meh"),
                                     env_for(git_repo, tmp_path))
    assert not vr.passed and vr.mismatch and "MISMATCH" in vr.detail


def test_ordinary_failure_and_missing_artifact(git_repo, tmp_path):
    res = SessionResult("failure", artifact_paths=["nope.txt"])
    vr = VerificationEngine().verify(node(expects_change=False), res, env_for(git_repo, tmp_path))
    assert not vr.passed and not vr.mismatch
    assert "nope.txt" in vr.failed_checks[0].detail


def test_uncaught_error_and_failing_custom(git_repo, tmp_path):
    res = SessionResult("success", stderr="Traceback (most recent call last):\n  boom")
    vr = VerificationEngine().verify(node(expects_change=False, checks=[{"kind": "command", "command": "exit 2"}]),
                                     res, env_for(git_repo, tmp_path))
    names = {o.name.split(":")[0] for o in vr.failed_checks}
    assert names == {"no_uncaught_errors", "custom"} and vr.mismatch


def test_infrastructure_failure_short_circuits(git_repo, tmp_path):
    res = SessionResult("infrastructure_failure", error="exit 1")
    vr = VerificationEngine().verify(node(), res, env_for(git_repo, tmp_path))
    assert not vr.passed and not vr.mismatch and len(vr.outcomes) == 1


def test_verification_publishes_phase_only_with_bus_and_run_id(git_repo, tmp_path):
    from claude_orch.events import EventBus, PhaseEnded, PhaseStarted

    bus, seen = EventBus(), []
    bus.subscribe(seen.append)
    engine = VerificationEngine(bus=bus)
    engine.verify(node(), SessionResult("failure", "meh"), env_for(git_repo, tmp_path))
    assert seen == []  # no run_id: nothing to label the phase with
    engine.verify(node(), SessionResult("failure", "meh"), env_for(git_repo, tmp_path), run_id="r1")
    assert [type(e) for e in seen] == [PhaseStarted, PhaseEnded]
    assert seen[0].phase == "verification" and seen[0].node_id == "n1" and seen[0].run_id == "r1"
