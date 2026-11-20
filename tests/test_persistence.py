import multiprocessing

import pytest

from claude_orch.persistence import (
    ApprovalRecord,
    ArtifactRecord,
    AttemptRecord,
    ChangeRecord,
    CostEntry,
    NodeRecord,
    RunNotFound,
    RunRecord,
    SqliteStateStore,
)


@pytest.fixture
def store(tmp_path):
    s = SqliteStateStore(tmp_path / "state.db")
    yield s
    s.close()


def _run(store, run_id="r1"):
    run = RunRecord(run_id=run_id, prompt="do it", status="planning", repo_path="/repo")
    store.create_run(run)
    return run


def _node(nid, deps=(), status="pending", pos=0):
    return NodeRecord(
        node_id=nid, run_id="r1", role_name="implementer", role_prompt="you implement",
        permission_tier="read_only", status=status, task=f"task {nid}",
        dependency_ids=list(deps), checks=[{"kind": "custom", "command": "true"}], position=pos,
    )


def test_roundtrip_full_state(store):
    run = _run(store)
    run.status = "running"
    store.save_run_state(run, [_node("a"), _node("b", ["a"], pos=1)])

    att = AttemptRecord(run_id="r1", node_id="a", attempt_number=1, started_at="t0")
    aid = store.append_attempt(att)
    att.self_report = {"status": "success"}
    att.verification_result = {"passed": True}
    att.final_status = "success"
    store.update_attempt(att)

    store.append_change_log(ChangeRecord("c1", "r1", "add_node", {"node": {"id": "x"}}, "auto_applied"))
    store.append_change_log(ChangeRecord("c2", "r1", "remove_node", {"node_id": "b"}, "pending"))
    store.append_cost_entry(CostEntry("r1", "a", 1200, 0.03))
    store.add_artifact(ArtifactRecord("r1", "a", "/art/a/result.json", "result"))
    store.save_approval(ApprovalRecord("ap1", "r1", "replan", {"x": 1}, "pending", title="t"))

    st = store.load_run_state("r1")
    assert st.run.status == "running"
    assert [n.node_id for n in st.nodes] == ["a", "b"]
    assert st.nodes[1].dependency_ids == ["a"]
    assert st.nodes[0].checks == [{"kind": "custom", "command": "true"}]
    assert st.attempts[0].attempt_id == aid and st.attempts[0].self_report == {"status": "success"}
    assert [c.seq for c in st.changes] == [1, 2]
    assert st.costs[0].tokens == 1200
    assert st.artifacts[0].kind == "result"
    assert st.approvals[0].payload == {"x": 1}


def test_snapshot_removes_stale_nodes(store):
    run = _run(store)
    store.save_run_state(run, [_node("a"), _node("b")])
    store.save_run_state(run, [_node("a", status="success")])
    st = store.load_run_state("r1")
    assert [(n.node_id, n.status) for n in st.nodes] == [("a", "success")]


def test_resolve_approval_once(store):
    _run(store)
    store.save_approval(ApprovalRecord("ap1", "r1", "escalation", {}, "pending"))
    assert [a.approval_id for a in store.list_pending_approvals("r1")] == ["ap1"]
    rec = store.resolve_approval("ap1", "approved")
    assert rec.status == "approved" and rec.resolved_at
    assert store.list_pending_approvals("r1") == []
    with pytest.raises(ValueError):
        store.resolve_approval("ap1", "denied")
    with pytest.raises(KeyError):
        store.resolve_approval("nope", "denied")


def test_missing_run(store):
    with pytest.raises(RunNotFound):
        store.load_run_state("ghost")


def _resolve_in_child(db_path):
    s = SqliteStateStore(db_path)
    s.resolve_approval("ap1", "approved")
    s.close()


def test_cross_process_resolution(tmp_path):
    db = tmp_path / "state.db"
    s = SqliteStateStore(db)
    _run(s)
    s.save_approval(ApprovalRecord("ap1", "r1", "escalation", {}, "pending"))
    p = multiprocessing.get_context("spawn").Process(target=_resolve_in_child, args=(str(db),))
    p.start()
    p.join(30)
    assert p.exitcode == 0
    assert s.get_approval("ap1").status == "approved"
    s.close()
