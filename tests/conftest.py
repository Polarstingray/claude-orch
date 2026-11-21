import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

FAKE = Path(__file__).parent / "fakes" / "fake_claude.py"


class FakeClaude:
    def __init__(self, tmp_path, monkeypatch):
        self.script = tmp_path / "fake_script.json"
        self.log = tmp_path / "fake_log.jsonl"
        self.bin = f"{shlex.quote(sys.executable)} {shlex.quote(str(FAKE))}"
        monkeypatch.setenv("FAKE_CLAUDE_SCRIPT", str(self.script))
        monkeypatch.setenv("FAKE_CLAUDE_LOG", str(self.log))
        monkeypatch.setenv("CLAUDE_ORCH_CLAUDE_BIN", self.bin)
        self.set([])

    def set(self, responses):
        self.script.write_text(json.dumps({"responses": responses}))
        state = Path(str(self.script) + ".state")
        if state.exists():
            state.unlink()

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture(autouse=True)
def _never_call_real_claude(monkeypatch):
    """Tests must never reach the real claude CLI (costs money, needs auth)."""
    monkeypatch.setenv("CLAUDE_ORCH_CLAUDE_BIN", "/nonexistent/claude-for-tests")


@pytest.fixture(autouse=True)
def _isolated_global_config(tmp_path_factory, monkeypatch):
    """Never read or write the real ~/.config/claude-orch/config.toml."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg-config")))


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    return FakeClaude(tmp_path, monkeypatch)


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("hello\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "init")
    return repo
