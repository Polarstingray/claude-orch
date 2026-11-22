import pytest

from claude_orch import config as cfgmod
from claude_orch.events import ApprovalRequested, NodeSucceeded
from claude_orch.orchestrator import Orchestrator
from claude_orch.types import NodeStatus, PermissionTier, RunStatus

from conftest import git


def ok(summary="done", **report):
    return {"status": "success", "summary": summary, "artifact_paths": [], "self_report": report}


def plan(*nodes):
    return {"match": "Decompose the task", "times": 1, "payload": ok("plan", nodes=list(nodes))}


def node(nid, deps=(), tier="write", checks=()):
    return {"id": nid, "role": {"name": "impl", "system_prompt": f"role {nid}"}, "task": f"build {nid}",
            "depends_on": list(deps), "permission_tier": tier, "expects_change": tier != "read_only",
            "checks": [{"kind": "command", "command": c} for c in checks]}


def work(nid, **kw):
    rule = {"match": f"node `{nid}`", "payload": ok(f"{nid} done"), "writes": {f"{nid}.txt": nid}}
    rule.update(kw)
    return rule


@pytest.fixture
def make(git_repo, fake_claude, tmp_path):
    made = []

    def _make(decide=lambda req: True, **cfg):
        data = {"budget": {"run_ceiling_usd": cfg.pop("budget", 10.0)}, "approval_poll_interval_s": 0.05,
                **cfg}
        c = cfgmod.from_dict(data, repo_path=git_repo)
        c.claude_bin = fake_claude.bin
        o = Orchestrator(c)
        o.requests = []

        def on_req(ev):
            o.requests.append(ev)
            verdict = decide(ev)
            if verdict is not None:
                o.gate.on_user_decision(ev.approval_id, verdict)

        o.bus.subscribe(on_req, ApprovalRequested)
        made.append(o)
        return o

    yield _make
    for o in made:
        o.store.close()


def worker_calls(fake_claude, nid):
    return [c for c in fake_claude.calls() if f"node `{nid}`" in c["argv"][c["argv"].index("-p") + 1]]


def test_happy_path(make, fake_claude, git_repo):
    fake_claude.set([
        plan(node("a"), node("b", ["a"], checks=["test -f a.txt && test -f b.txt"])),
        work("a"), work("b"),
    ])
    o = make()
    run_id = o.start("make a and b")
    assert o.status is RunStatus.COMPLETED
    assert git(git_repo, "show", f"orch/{run_id}:a.txt") == "a"
    assert git(git_repo, "show", f"orch/{run_id}:b.txt") == "b"
    assert git(git_repo, "branch", "--show-current").strip() == "main"
    # one batched plan approval listing both grants and the custom check
    assert len(o.requests) == 1 and o.requests[0].kind == "escalation"
    assert len(o.requests[0].payload["grants"]) == 2 and o.requests[0].payload["checks"]
    assert all(n.permission_tier is PermissionTier.WRITE for n in o.graph.nodes.values())
    # worker sessions ran with write tools; b got a's summary as context
    b_prompt = worker_calls(fake_claude, "b")[0]["argv"]
    assert "Edit" in b_prompt[b_prompt.index("--tools") + 1]
    assert "a done" in b_prompt[b_prompt.index("-p") + 1]
    st = o.store.load_run_state(run_id)
    assert len(st.costs) == 3 and len(st.changes) == 2
    assert all(a.final_status == "success" for a in st.attempts)


def test_plan_denied_halts(make, fake_claude):
    fake_claude.set([plan(node("a"))])
    o = make(decide=lambda r: False)
    o.start("x")
    assert o.status is RunStatus.HALTED
    assert worker_calls(fake_claude, "a") == []


def test_read_only_plan_needs_no_approval(make, fake_claude):
    fake_claude.set([plan(node("a", tier="read_only")), work("a", writes={})])
    o = make()
    o.start("analyze")
    assert o.status is RunStatus.COMPLETED and o.requests == []
    argv = worker_calls(fake_claude, "a")[0]["argv"]
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"


def test_retry_then_escalate_and_deny(make, fake_claude):
    fake_claude.set([
        plan(node("a")),
        {"match": "replanning checkpoint", "payload": ok("no changes", changes=[])},
        work("a", payload={"status": "failure", "summary": "could not", "artifact_paths": [], "self_report": {}}),
    ])
    o = make(decide=lambda r: r.kind == "escalation")
    o.start("x")
    assert o.status is RunStatus.HALTED
    a = o.graph.get("a")
    assert len(a.attempts) == 3 and a.status is NodeStatus.AWAITING_APPROVAL
    halt = [r for r in o.requests if r.kind == "retry_ceiling"][0]
    assert len(halt.payload["attempts"]) == 3 and halt.payload["what"] == "build a"
    # retries carry feedback from the previous failure
    p3 = worker_calls(fake_claude, "a")[2]["argv"]
    assert "Previous attempts" in p3[p3.index("-p") + 1]


def test_retry_ceiling_approved_grants_new_window(make, fake_claude):
    fail = {"status": "failure", "summary": "nope", "artifact_paths": [], "self_report": {}}
    fake_claude.set([
        plan(node("a")),
        {"match": "replanning checkpoint", "payload": ok("none", changes=[])},
        work("a", payload=fail, times=3, writes={}),
        work("a"),
    ])
    o = make()
    o.start("x")
    assert o.status is RunStatus.COMPLETED
    assert len(o.graph.get("a").attempts) == 4


def test_mismatch_is_flagged(make, fake_claude):
    fake_claude.set([plan(node("a")), work("a", writes={}, times=1), work("a")])
    seen = []
    o = make()
    from claude_orch.events import VerificationMismatch
    o.bus.subscribe(seen.append, VerificationMismatch)
    o.start("x")
    assert o.status is RunStatus.COMPLETED and len(seen) == 1
    assert o.graph.get("a").attempts[0].verification_result["mismatch"] is True


def test_replan_mixed_approval(make, fake_claude):
    changes = [
        {"type": "add_node", "node": node("helper"), "dependents": ["a"]},
        {"type": "remove_node", "node_id": "c", "reason": "not needed"},
    ]
    fake_claude.set([
        plan(node("a"), node("c", ["a"])),
        {"match": "replanning checkpoint", "times": 1, "payload": ok("adjust", changes=changes)},
        work("a", times=1, writes={}, payload={"status": "needs_input", "summary": "need a helper first",
                                               "artifact_paths": [], "self_report": {}}),
        work("helper"), work("a"),
    ])
    o = make()
    run_id = o.start("x")
    assert o.status is RunStatus.COMPLETED, [r.title for r in o.requests]
    assert set(o.graph.nodes) == {"a", "helper"}
    kinds = [r.kind for r in o.requests]
    # plan approval, replan approval for the removal, escalation for the added write node
    assert kinds.count("replan") == 1 and kinds.count("escalation") == 2
    decisions = {c.change_type: c.decision for c in o.store.load_run_state(run_id).changes[2:]}
    assert decisions == {"add_node": "auto_applied", "remove_node": "approved"}


def test_budget_ceiling_halt(make, fake_claude):
    fake_claude.set([plan(node("a"), node("b", ["a"])) | {"cost": 0.6}, work("a", cost=0.6), work("b", cost=0.6)])
    o = make(decide=lambda r: r.kind != "budget_ceiling", budget=1.0)
    o.start("x")
    assert o.status is RunStatus.HALTED
    assert o.graph.get("a").status is NodeStatus.SUCCESS
    assert worker_calls(fake_claude, "b") == []
    halt = [r for r in o.requests if r.kind == "budget_ceiling"][0]
    assert halt.payload["scope"] == "run" and halt.payload["spent_usd"] == pytest.approx(1.2)


def test_budget_extension_approved(make, fake_claude):
    fake_claude.set([plan(node("a"), node("b", ["a"])) | {"cost": 0.6}, work("a", cost=0.6), work("b", cost=0.6)])
    o = make(budget=1.0)
    o.start("x")
    assert o.status is RunStatus.COMPLETED


def test_resume_after_stop(make, fake_claude, git_repo):
    fake_claude.set([plan(node("a"), node("b", ["a"])), work("a"), work("b")])
    o = make()
    o.bus.subscribe(lambda e: o.stop(), NodeSucceeded)
    run_id = o.start("x")
    assert o.status is RunStatus.PAUSED
    assert o.graph.get("b").status is NodeStatus.PENDING
    # simulate a crash that left b mid-flight
    rec = o.graph.get("b").to_record(run_id)
    rec.status = "running"
    o.store.save_node(rec)

    o2 = make()
    o2.resume(run_id)
    assert o2.status is RunStatus.COMPLETED
    assert len(worker_calls(fake_claude, "a")) == 1  # never re-run a SUCCESS node
    assert len(worker_calls(fake_claude, "b")) == 1
    assert git(git_repo, "show", f"orch/{run_id}:b.txt") == "b"


def test_resume_applies_out_of_band_decision(make, fake_claude):
    fake_claude.set([plan(node("a")), work("a")])
    o = make(decide=lambda r: None)  # nobody answers in-process
    import threading
    t = threading.Thread(target=o.start, args=("x",))
    t.start()
    import time
    for _ in range(100):
        if o.requests:
            break
        time.sleep(0.05)
    o.stop()
    t.join(10)
    assert o.status is RunStatus.PAUSED
    # approved from another process while the orchestrator was down
    o.store.resolve_approval(o.requests[0].approval_id, "approved")
    o2 = make(decide=lambda r: None)
    o2.resume(o.run_id)
    assert o2.status is RunStatus.COMPLETED
    assert o2.graph.get("a").permission_tier is PermissionTier.WRITE


def test_resume_announces_pending_approval(make, fake_claude):
    """A request still pending at pause time must be re-published on resume,
    or the TUI (which only learns of approvals via ApprovalRequested) shows
    nothing to approve and the run waits forever."""
    import threading
    import time
    fake_claude.set([plan(node("a")), work("a")])
    o = make(decide=lambda r: None)
    t = threading.Thread(target=o.start, args=("x",))
    t.start()
    for _ in range(100):
        if o.requests:
            break
        time.sleep(0.05)
    o.stop()
    t.join(10)
    assert o.status is RunStatus.PAUSED
    pending_id = o.requests[0].approval_id

    o2 = make(decide=lambda r: True)  # answers whatever it is shown, like a TUI keypress
    t2 = threading.Thread(target=o2.resume, args=(o.run_id,), daemon=True)
    t2.start()
    t2.join(10)
    hung = t2.is_alive()
    if hung:
        o2.stop()
        t2.join(10)
    assert not hung, "resume never announced the pending approval"
    assert [r.approval_id for r in o2.requests] == [pending_id]
    assert o2.status is RunStatus.COMPLETED


def test_run_requires_budget(git_repo, fake_claude):
    c = cfgmod.from_dict({}, repo_path=git_repo)
    with pytest.raises(cfgmod.ConfigError):
        Orchestrator(c).start("x")


def _worktrees(repo):
    return [l for l in git(repo, "worktree", "list", "--porcelain").splitlines() if l.startswith("worktree ")]


def test_completed_run_releases_worktrees(make, fake_claude, git_repo):
    fake_claude.set([plan(node("a")), work("a")])
    o = make()
    run_id = o.start("x")
    assert o.status is RunStatus.COMPLETED
    assert _worktrees(git_repo) == [f"worktree {git_repo}"]
    git(git_repo, "checkout", "-q", f"orch/{run_id}")  # used to fail: "already used by worktree"
    assert (git_repo / "a.txt").read_text() == "a"


def test_paused_run_releases_and_resume_recreates(make, fake_claude, git_repo):
    fake_claude.set([plan(node("a"), node("b", ["a"])), work("a"), work("b")])
    o = make()
    o.bus.subscribe(lambda e: o.stop(), NodeSucceeded)
    run_id = o.start("x")
    assert o.status is RunStatus.PAUSED
    assert len(_worktrees(git_repo)) == 1
    o2 = make()
    o2.resume(run_id)
    assert o2.status is RunStatus.COMPLETED and len(_worktrees(git_repo)) == 1


def test_resume_completed_run_cleans_stale_worktree(make, fake_claude, git_repo):
    fake_claude.set([plan(node("a")), work("a")])
    o = make()
    run_id = o.start("x")
    # simulate a run finished by an older version that left the integration worktree behind
    stale = git_repo / ".claude-orch" / "worktrees" / run_id / "_integration"
    git(git_repo, "worktree", "add", "-q", str(stale), f"orch/{run_id}")
    o2 = make()
    o2.resume(run_id)
    assert o2.status is RunStatus.COMPLETED
    assert len(_worktrees(git_repo)) == 1 and not stale.exists()
    assert worker_calls(fake_claude, "a").__len__() == 1


def test_phase_events_emitted_for_planning_node_verification_merging(make, fake_claude):
    from claude_orch.events import PhaseEnded, PhaseStarted

    fake_claude.set([plan(node("a")), work("a")])
    o = make()
    phases = []
    o.bus.subscribe(lambda e: phases.append((type(e).__name__, e.phase, e.node_id)), PhaseStarted)
    o.bus.subscribe(lambda e: phases.append((type(e).__name__, e.phase, e.node_id)), PhaseEnded)
    o.start("make a")
    assert o.status is RunStatus.COMPLETED
    assert phases == [
        ("PhaseStarted", "planning", None), ("PhaseEnded", "planning", None),
        ("PhaseStarted", "node", "a"), ("PhaseEnded", "node", "a"),
        ("PhaseStarted", "verification", "a"), ("PhaseEnded", "verification", "a"),
        ("PhaseStarted", "merging", "a"), ("PhaseEnded", "merging", "a"),
    ]
