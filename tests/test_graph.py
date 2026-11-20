import pytest

from claude_orch.persistence import SqliteStateStore, RunRecord
from claude_orch.planning import (
    AddNodeChange,
    Attempt,
    ChangeEdgeChange,
    ChangePermissionChange,
    ChangeRoleChange,
    Graph,
    GraphError,
    IllegalTransition,
    Node,
    RemoveNodeChange,
    Role,
    change_from_log_entry,
)
from claude_orch.types import NodeStatus, PermissionTier


def mk(nid, deps=(), pos=0):
    return Node(id=nid, role=Role("impl", "you implement"), task=f"do {nid}",
                dependencies=list(deps), position=pos)


def chain():
    return Graph.from_nodes([mk("a", pos=0), mk("b", ["a"], pos=1), mk("c", ["b"], pos=2)])


def test_topological_next_is_sequential():
    g = chain()
    assert g.topological_next().id == "a"
    g.get("a").mark_running()
    assert g.topological_next() is None  # b blocked on a
    g.get("a").mark_verifying()
    g.get("a").record_attempt(Attempt(1, final_status="success"), retry_ceiling=3)
    assert g.topological_next().id == "b"
    assert not g.is_complete()


def test_cycle_rejected():
    g = chain()
    with pytest.raises(GraphError):
        g.add_edge("c", "a")
    assert "c" not in g.get("a").dependencies
    with pytest.raises(GraphError):
        Graph.from_nodes([mk("x", ["y"]), mk("y", ["x"])])


def test_illegal_transition():
    n = mk("a")
    with pytest.raises(IllegalTransition):
        n.transition(NodeStatus.SUCCESS)


def test_retry_ceiling():
    n = mk("a")
    for i in range(1, 4):
        n.mark_running(); n.mark_verifying()
        status = n.record_attempt(Attempt(i, final_status="failed"), retry_ceiling=3)
    assert status is NodeStatus.AWAITING_APPROVAL and n.retries_used == 3
    n.grant_more_retries()
    assert n.status is NodeStatus.PENDING and n.retries_used == 0


def test_add_and_revert_node():
    g = chain()
    ch = AddNodeChange.of(mk("t", ["a"]), dependents=["c"])
    g.apply_change(ch)
    assert "t" in g and "t" in g.get("c").dependencies
    assert g.get("t").position == 3
    g.change_log.rollback_to(0, g)
    assert "t" not in g and g.get("c").dependencies == ["b"]
    assert ch.reverted_at


def test_add_node_cycle_rolls_back():
    g = chain()
    with pytest.raises(GraphError):
        g.apply_change(AddNodeChange.of(mk("t", ["c"]), dependents=["a"]))
    assert "t" not in g and len(g.change_log) == 0


def test_remove_node_revert_restores_edges():
    g = chain()
    g.apply_change(RemoveNodeChange.of("b"))
    assert "b" not in g and g.get("c").dependencies == []
    # revert after round-tripping through the log entry (simulates restart)
    restored = change_from_log_entry(g.change_log.entries[0].to_log_entry())
    restored.revert(g)
    assert g.get("c").dependencies == ["b"] and g.get("b").dependencies == ["a"]


def test_edge_role_permission_changes():
    g = chain()
    cp = g.change_log.checkpoint
    g.apply_change(ChangeEdgeChange.of("add", "a", "c"))
    g.apply_change(ChangeRoleChange.of("b", Role("tester", "you test"), task="test it"))
    perm = ChangePermissionChange.of("b", PermissionTier.WRITE)
    assert perm.is_escalation(g)
    g.apply_change(perm)
    assert g.get("b").permission_tier is PermissionTier.WRITE
    assert g.get("b").role.name == "tester"
    reverted = g.change_log.rollback_to(cp, g)
    assert len(reverted) == 3
    assert g.get("b").permission_tier is PermissionTier.READ_ONLY
    assert g.get("b").role.name == "impl" and g.get("b").task == "do b"
    assert g.get("c").dependencies == ["b"]


def test_rehydrate_from_store(tmp_path):
    store = SqliteStateStore(tmp_path / "s.db")
    run = RunRecord("r1", "p", "running", "/repo")
    store.create_run(run)
    g = chain()
    a = g.get("a")
    a.mark_running(); a.mark_verifying()
    att = Attempt(1, final_status="success")
    a.record_attempt(att, 3)
    store.append_attempt(att.to_record("r1", "a"))
    ch = AddNodeChange.of(mk("d", ["c"]))
    g.apply_change(ch)
    store.append_change_log(ch.to_record("r1"))
    g.get("b").mark_running()  # crash mid-node
    store.save_run_state(run, [n.to_record("r1") for n in g.nodes.values()])

    g2 = Graph.rehydrate(store.load_run_state("r1"))
    assert g2.get("a").status is NodeStatus.SUCCESS and len(g2.get("a").attempts) == 1
    assert g2.get("d").dependencies == ["c"] and len(g2.change_log) == 1
    g2.get("b").reset_interrupted()
    assert g2.topological_next().id == "b"
    store.close()
