import pytest

from claude_orch.budget import BudgetTracker
from claude_orch.config import DEFAULT_APPROVAL_POLICY
from claude_orch.events import EventBus
from claude_orch.execution import ClaudeCli
from claude_orch.git import ConflictResolverSessionRunner, GitError, GitManager
from claude_orch.permissions import ApprovalGate
from claude_orch.persistence import RunRecord, SqliteStateStore
from claude_orch.planning import Node, Role

from conftest import git

OK = {"status": "success", "summary": "resolved", "artifact_paths": [], "self_report": {}}


def mk(nid):
    return Node(id=nid, role=Role("r", ""), task="edit")


@pytest.fixture
def gm(git_repo):
    m = GitManager(git_repo, "r1")
    m.setup()
    return m


def test_setup_does_not_touch_user_tree(git_repo, gm):
    assert git(git_repo, "branch", "--show-current").strip() == "main"
    assert "orch/r1" in git(git_repo, "branch")
    assert "/.claude-orch/" in (git_repo / ".git" / "info" / "exclude").read_text()
    assert git(git_repo, "status", "--porcelain").strip() == ""
    gm.setup()  # idempotent


def test_setup_rejects_non_repo(tmp_path):
    with pytest.raises(GitError):
        GitManager(tmp_path, "r1").setup()


def test_worktree_commit_merge(git_repo, gm):
    n = mk("a")
    wt = gm.create_worktree(n)
    assert n.branch_name == "node/r1/a" and (wt / "README.md").exists()
    assert gm.commit_node_work(n, "nothing") is None
    (wt / "a.txt").write_text("A\n")
    assert gm.has_changes("a")
    assert gm.commit_node_work(n, "node a")
    res = gm.merge_to_integration(n)
    assert res.status == "merged"
    assert git(git_repo, "show", "orch/r1:a.txt") == "A\n"
    assert not (git_repo / "a.txt").exists()  # main untouched
    # retry recreates a fresh worktree from the new tip
    wt2 = gm.create_worktree(n)
    assert (wt2 / "a.txt").exists()
    assert gm.merge_to_integration(n).status == "nothing"
    gm.cleanup()
    assert not wt2.exists()


def _conflict(gm):
    n = mk("b")
    wt = gm.create_worktree(n)
    (wt / "README.md").write_text("from node\n")
    gm.commit_node_work(n, "node b")
    # integration moves underneath the node
    (gm.integration_dir / "README.md").write_text("from integration\n")
    git(gm.integration_dir, "commit", "-qam", "concurrent")
    res = gm.merge_to_integration(n)
    assert res.status == "conflict" and res.conflicted_files == ["README.md"]
    return n, res


def test_conflict_resolved_by_session(git_repo, gm, fake_claude):
    n, res = _conflict(gm)
    fake_claude.set([{"match": "conflict", "payload": OK, "writes": {"README.md": "merged\n"}}])
    out = gm.spawn_conflict_resolution(n, res, ConflictResolverSessionRunner(ClaudeCli(fake_claude.bin)))
    assert out.status == "resolved" and out.ok
    assert git(git_repo, "show", "orch/r1:README.md") == "merged\n"
    assert fake_claude.calls()[0]["cwd"] == str(gm.integration_dir)


def test_conflict_unresolved_escalates(git_repo, gm, fake_claude, tmp_path):
    n, res = _conflict(gm)
    store = SqliteStateStore(tmp_path / "s.db")
    store.create_run(RunRecord("r1", "p", "running", str(git_repo)))
    gate = ApprovalGate(store, EventBus(), DEFAULT_APPROVAL_POLICY)
    fake_claude.set([{"match": "conflict", "payload": OK}])  # claims success, leaves markers
    out = gm.spawn_conflict_resolution(n, res, ConflictResolverSessionRunner(ClaudeCli(fake_claude.bin)), gate)
    assert out.status == "unresolved" and out.approval is not None
    assert out.approval.payload["unresolved_markers"] == ["README.md"]
    assert git(gm.integration_dir, "status", "--porcelain").strip() == ""  # merge aborted
    store.close()


def test_budget(tmp_path):
    store = SqliteStateStore(tmp_path / "s.db")
    store.create_run(RunRecord("r1", "p", "running", "/r"))
    bt = BudgetTracker(store, "r1", run_ceiling_usd=1.0, node_ceiling_usd=0.4)
    bt.record_usage("a", 100, 0.3)
    assert not bt.check_ceiling("a").exceeded
    assert bt.remaining_for("a") == pytest.approx(0.1)
    bt.record_usage("a", 100, 0.15)
    st = bt.check_ceiling("a")
    assert st.exceeded and st.scope == "node"
    assert not bt.check_ceiling("b").exceeded
    bt.record_usage(None, 0, 0.6)
    assert bt.check_ceiling("b").scope == "run"
    # rebuilt from the persisted ledger after restart
    bt2 = BudgetTracker(store, "r1", 1.0, 0.4, store.load_run_state("r1").costs)
    assert bt2.run_total_usd == pytest.approx(1.05) and bt2.node_total("a") == pytest.approx(0.45)
    assert bt2.remaining_for("b") == 0.0
    store.close()


def test_release_frees_integration_branch(git_repo, gm):
    n = mk("a")
    gm.create_worktree(n)
    gm.release()
    assert not gm.worktree_root.exists()
    git(git_repo, "checkout", "-q", "orch/r1")
    git(git_repo, "checkout", "-q", "main")
    gm.setup()  # resume path re-creates it
    assert (gm.integration_dir / ".git").exists()


def test_merge_and_conflict_resolution_publish_phases(git_repo, fake_claude):
    from claude_orch.events import PhaseEnded, PhaseStarted

    bus, seen = EventBus(), []
    bus.subscribe(lambda e: seen.append((type(e).__name__, e.phase, e.node_id)), PhaseStarted)
    bus.subscribe(lambda e: seen.append((type(e).__name__, e.phase, e.node_id)), PhaseEnded)
    m = GitManager(git_repo, "r1", bus=bus)
    m.setup()
    n, res = _conflict(m)
    assert seen == [("PhaseStarted", "merging", "b"), ("PhaseEnded", "merging", "b")]
    fake_claude.set([{"match": "conflict", "payload": OK, "writes": {"README.md": "merged\n"}}])
    seen.clear()
    assert m.spawn_conflict_resolution(n, res, ConflictResolverSessionRunner(ClaudeCli(fake_claude.bin))).ok
    assert seen == [("PhaseStarted", "conflict_resolution", "b"), ("PhaseEnded", "conflict_resolution", "b")]
