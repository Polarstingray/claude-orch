import threading

import pytest

from claude_orch.config import DEFAULT_APPROVAL_POLICY
from claude_orch.events import ApprovalRequested, ApprovalResolved, EventBus
from claude_orch.permissions import (
    ApprovalCancelled,
    ApprovalGate,
    PermissionError_,
    PermissionManager,
)
from claude_orch.persistence import RunRecord, SqliteStateStore
from claude_orch.planning import (
    AddNodeChange,
    ChangeEdgeChange,
    ChangePermissionChange,
    ChangeRoleChange,
    Graph,
    Node,
    RemoveNodeChange,
    Role,
)
from claude_orch.types import Decision, PermissionTier


@pytest.fixture
def env(tmp_path):
    store = SqliteStateStore(tmp_path / "s.db")
    store.create_run(RunRecord("r1", "p", "running", "/repo"))
    bus = EventBus()
    events = []
    bus.subscribe(events.append)
    gate = ApprovalGate(store, bus, DEFAULT_APPROVAL_POLICY)
    yield store, bus, gate, events
    store.close()


def mk(nid, req=None, checks=()):
    return Node(id=nid, role=Role("r", ""), task="t", requested_tier=req, checks=list(checks))


def test_default_policy(env):
    _, _, gate, _ = env
    g = Graph.from_nodes([mk("a"), mk("b")])
    assert gate.evaluate(AddNodeChange.of(mk("c")), g) is Decision.AUTO_APPLY
    assert gate.evaluate(ChangeEdgeChange.of("add", "a", "b"), g) is Decision.AUTO_APPLY
    assert gate.evaluate(RemoveNodeChange.of("a"), g) is Decision.REQUIRE_APPROVAL
    assert gate.evaluate(ChangeRoleChange.of("a", Role("x", "")), g) is Decision.REQUIRE_APPROVAL
    # security overrides
    assert gate.evaluate(AddNodeChange.of(mk("c", checks=[{"kind": "command", "command": "ls"}])), g) \
        is Decision.REQUIRE_APPROVAL


def test_permission_escalation_overrides_policy(env):
    store, bus, _, _ = env
    gate = ApprovalGate(store, bus, {ct: Decision.AUTO_APPLY for ct in DEFAULT_APPROVAL_POLICY})
    g = Graph.from_nodes([mk("a")])
    assert gate.evaluate(ChangePermissionChange.of("a", PermissionTier.SHELL), g) is Decision.REQUIRE_APPROVAL
    g.get("a").permission_tier = PermissionTier.SHELL
    assert gate.evaluate(ChangePermissionChange.of("a", PermissionTier.WRITE), g) is Decision.AUTO_APPLY


def test_batch_escalation_flow(env):
    _, _, gate, events = env
    pm = PermissionManager(gate)
    a, b = mk("a", PermissionTier.WRITE), mk("b")
    assert pm.default_tier_for(a.role) is PermissionTier.READ_ONLY
    req = pm.request_batch_escalation("r1", [a, b], "plan")
    assert [g["node_id"] for g in req.payload["grants"]] == ["a"]
    assert isinstance(events[-1], ApprovalRequested)
    with pytest.raises(PermissionError_):
        pm.apply_granted_tier(a, req)  # not approved yet
    gate.on_user_decision(req.approval_id, True)
    assert pm.apply_granted_tier(a, req) and a.permission_tier is PermissionTier.WRITE
    assert not pm.apply_granted_tier(b, req)
    assert pm.request_batch_escalation("r1", [b]) is None


def test_denied_escalation_does_not_apply(env):
    _, _, gate, _ = env
    pm = PermissionManager(gate)
    n = mk("a")
    req = pm.request_escalation("r1", n, PermissionTier.SHELL, "need tests")
    gate.on_user_decision(req.approval_id, False)
    with pytest.raises(PermissionError_):
        pm.apply_granted_tier(n, req)
    assert n.permission_tier is PermissionTier.READ_ONLY


def test_wait_in_process(env):
    _, _, gate, events = env
    req = PermissionManager(gate).request_escalation("r1", mk("a"), PermissionTier.WRITE)
    t = threading.Timer(0.2, gate.on_user_decision, args=(req.approval_id, True))
    t.start()
    out = gate.wait(req.approval_id, poll_interval_s=5)
    assert out.approved
    assert sum(isinstance(e, ApprovalResolved) for e in events) == 1


def test_wait_out_of_process(env, tmp_path):
    store, _, gate, events = env
    req = PermissionManager(gate).request_escalation("r1", mk("a"), PermissionTier.WRITE)
    other = SqliteStateStore(tmp_path / "s.db")  # simulates `claude-orch approve`
    threading.Timer(0.2, other.resolve_approval, args=(req.approval_id, "denied")).start()
    out = gate.wait(req.approval_id, poll_interval_s=0.1)
    assert not out.approved
    assert any(isinstance(e, ApprovalResolved) and not e.approved for e in events)
    other.close()


def test_wait_cancel(env):
    _, _, gate, _ = env
    req = PermissionManager(gate).request_escalation("r1", mk("a"), PermissionTier.WRITE)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ApprovalCancelled):
        gate.wait(req.approval_id, poll_interval_s=0.05, cancel=cancel)
