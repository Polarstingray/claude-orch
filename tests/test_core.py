import pytest

from claude_orch import config as cfgmod
from claude_orch.events import ApprovalRequested, EventBus, LogLine, NodeStarted
from claude_orch.types import ChangeType, Decision, PermissionTier


def test_tier_ordering():
    assert PermissionTier.READ_ONLY < PermissionTier.WRITE < PermissionTier.SHELL
    assert max(PermissionTier.WRITE, PermissionTier.READ_ONLY) is PermissionTier.WRITE


def test_event_bus_filters_and_isolates_failures():
    bus = EventBus()
    seen = []

    def boom(e):
        raise RuntimeError("bad subscriber")

    bus.subscribe(boom)
    bus.subscribe(seen.append, NodeStarted)
    bus.publish(LogLine("r1", "hello"))
    bus.publish(NodeStarted("r1", "n1", 1))
    assert [type(e) for e in seen] == [NodeStarted]


def test_config_defaults_and_overrides(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_ORCH_CLAUDE_BIN", raising=False)
    p = tmp_path / "claude-orch.toml"
    p.write_text(
        'retry_ceiling = 5\n'
        '[approval_policy]\nadd_node = "require_approval"\n'
        '[budget]\nrun_ceiling_usd = 2.5\n'
        '[notifications]\ndesktop = false\nwebhook_url = "https://ntfy.sh/x"\n'
    )
    cfg = cfgmod.load(repo_path=tmp_path)
    assert cfg.retry_ceiling == 5
    assert cfg.approval_policy[ChangeType.ADD_NODE] is Decision.REQUIRE_APPROVAL
    assert cfg.approval_policy[ChangeType.CHANGE_EDGE] is Decision.AUTO_APPLY
    assert cfg.budget.run_ceiling_usd == 2.5
    assert cfg.notifications.webhook_url == "https://ntfy.sh/x"
    assert cfg.db_path == tmp_path / ".claude-orch" / "state.db"
    cfg.require_runnable()


def test_config_requires_run_budget(tmp_path):
    cfg = cfgmod.load(repo_path=tmp_path)
    with pytest.raises(cfgmod.ConfigError):
        cfg.require_runnable()


def test_bad_policy_rejected():
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.from_dict({"approval_policy": {"add_node": "maybe"}})
