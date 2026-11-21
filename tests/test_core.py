import tomllib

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


def test_global_config_path_xdg_and_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert cfgmod.global_config_path() == tmp_path / "xdg" / "claude-orch" / "config.toml"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert cfgmod.global_config_path() == tmp_path / "home" / ".config" / "claude-orch" / "config.toml"


def test_config_layering_global_then_repo(tmp_path, monkeypatch):
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    (xdg / "claude-orch").mkdir(parents=True)
    (xdg / "claude-orch" / "config.toml").write_text(
        'model = "opus"\nretry_ceiling = 7\n'
        '[budget]\nrun_ceiling_usd = 9\nnode_ceiling_usd = 1\n'
        '[notifications]\ndesktop = false\nwebhook_url = "https://ntfy.sh/global"\n'
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    # global only
    cfg = cfgmod.load(repo_path=repo)
    assert cfg.model == "opus" and cfg.retry_ceiling == 7
    assert cfg.budget.run_ceiling_usd == 9 and cfg.budget.node_ceiling_usd == 1
    # repo-local overrides key by key; tables merge
    (repo / "claude-orch.toml").write_text('retry_ceiling = 2\n[budget]\nrun_ceiling_usd = 3\n')
    cfg = cfgmod.load(repo_path=repo)
    assert cfg.model == "opus"
    assert cfg.retry_ceiling == 2
    assert cfg.budget.run_ceiling_usd == 3 and cfg.budget.node_ceiling_usd == 1
    assert cfg.notifications.desktop is False
    assert cfg.notifications.webhook_url == "https://ntfy.sh/global"
    # an explicit --config file also layers over the global config
    other = tmp_path / "other.toml"
    other.write_text('[budget]\nnode_ceiling_usd = 0.5\n')
    cfg = cfgmod.load(other, repo_path=repo)
    assert cfg.budget.run_ceiling_usd == 9 and cfg.budget.node_ceiling_usd == 0.5


def test_deep_merge():
    base = {"a": 1, "t": {"x": 1, "y": {"z": 1}}}
    out = cfgmod.deep_merge(base, {"t": {"y": {"w": 2}}, "b": 2})
    assert out == {"a": 1, "b": 2, "t": {"x": 1, "y": {"z": 1, "w": 2}}}
    assert base == {"a": 1, "t": {"x": 1, "y": {"z": 1}}}


def test_example_config_is_package_data():
    data = tomllib.loads(cfgmod.example_config_text())
    cfg = cfgmod.from_dict(data)
    assert cfg.budget.run_ceiling_usd is not None
