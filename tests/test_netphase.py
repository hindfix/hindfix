"""Network per phase (#17): config parsing, the phase-to-hosts mapping, and
which phase each pipeline step announces. No Docker needed."""
import subprocess

import pytest

from hindfix.agents import OracleAgent, ShellAgent
from hindfix.models import (DEFAULT_AGENT_HOSTS, DEFAULT_INSTALL_HOSTS, AgentConfig, RepoConfig, SandboxConfig, Task,
                            load_config, parse_hosts)
from hindfix.netproxy import parse_control
from hindfix.sandbox import LocalSandbox, phase_hosts

REG = list(DEFAULT_INSTALL_HOSTS)


# ---------------------------------------------------------------- config


def test_defaults_split_registries_from_the_model_api():
    sc = SandboxConfig()
    assert sc.install_hosts == REG and "api.anthropic.com" not in sc.install_hosts
    assert sc.agent_hosts == ["api.anthropic.com"] == list(DEFAULT_AGENT_HOSTS)
    assert sc.allow_hosts is None


def test_legacy_allow_hosts_fills_the_phases_not_set():
    old = ["api.openai.com", "pypi.org"]
    sc = SandboxConfig(allow_hosts=old)
    assert sc.install_hosts == old and sc.agent_hosts == old  # the old behaviour, for both phases
    sc = SandboxConfig(allow_hosts=old, install_hosts=["pypi.org"])
    assert sc.install_hosts == ["pypi.org"] and sc.agent_hosts == old
    sc = SandboxConfig(allow_hosts=old, agent_hosts=[])
    assert sc.install_hosts == old and sc.agent_hosts == []
    with pytest.raises(ValueError, match="no effect"):
        SandboxConfig(allow_hosts=old, install_hosts=[], agent_hosts=[])


@pytest.mark.parametrize("value, match", [
    ("pypi.org", "must be a list"),
    (["https://pypi.org"], "bare host name"),
    (["pypi.org:443"], "bare host name"),
    (["*.example.com"], "leading dot"),
    (["1.1.1.1"], "IP addresses"),
    ([".com"], "top-level domain"),
    (["bad host"], "not a host name"),
    ([42], "not a host name"),
])
def test_bad_hosts_are_clear_errors(value, match):
    with pytest.raises(ValueError, match=match) as e:
        SandboxConfig(install_hosts=value)
    assert "[sandbox] install_hosts" in str(e.value)


def test_hosts_are_normalised():
    assert parse_hosts(["PyPI.org.", " .Example.com", "pypi.org"], "k") == ["pypi.org", ".example.com"]
    assert parse_hosts([], "k") == [] and parse_hosts(None, "k") is None


def test_agent_keys(tmp_path):
    p = tmp_path / "hindfix.toml"
    p.write_text('[sandbox]\nagent_hosts = ["api.anthropic.com"]\ninstall_hosts = ["pypi.org"]\n'
                 '[agents.gpt]\ncmd = "x"\nallow_hosts = ["api.openai.com"]\nregistries = true\n'
                 '[agents.plain]\ncmd = "x"\n')
    cfg = load_config(p)
    assert cfg.sandbox.install_hosts == ["pypi.org"]
    assert cfg.agents["gpt"].allow_hosts == ["api.openai.com"] and cfg.agents["gpt"].registries
    assert cfg.agents["plain"].allow_hosts is None and not cfg.agents["plain"].registries
    with pytest.raises(ValueError, match=r"\[agents.x\] allow_hosts"):
        AgentConfig(name="x", allow_hosts=["http://api.openai.com/v1"])
    with pytest.raises(ValueError, match="true or false"):
        AgentConfig(name="x", registries="yes")


def test_misspelt_sandbox_key_is_an_error(tmp_path):
    p = tmp_path / "hindfix.toml"
    p.write_text('[sandbox]\ninstall_host = ["pypi.org"]\n')
    with pytest.raises(ValueError, match="unknown \\[sandbox\\] key 'install_host'"):
        load_config(p)


# ---------------------------------------------------------------- mapping


def test_phase_hosts():
    api = ["api.anthropic.com"]
    assert phase_hosts("install", REG, api) == REG
    assert phase_hosts("agent", REG, api) == api
    assert phase_hosts("agent", REG, api, agent_override=["api.openai.com"]) == ["api.openai.com"]
    assert phase_hosts("agent", REG, api, agent_override=[]) == []
    assert phase_hosts("agent", REG, api, registries=True) == api + REG
    assert phase_hosts("tests", REG, api, agent_override=api, registries=True) == []
    with pytest.raises(ValueError):
        phase_hosts("build", REG, api)


def test_agents_declare_their_hosts():
    assert OracleAgent().allow_hosts == () and not OracleAgent().registries  # built-ins: no network
    a = ShellAgent(AgentConfig(name="a", cmd="x"))
    assert a.allow_hosts is None  # -> [sandbox] agent_hosts
    b = ShellAgent(AgentConfig(name="b", cmd="x", allow_hosts=["api.openai.com"], registries=True))
    assert b.allow_hosts == ["api.openai.com"] and b.registries


def test_control_lines():
    assert parse_control("PHASE 2 agent api.anthropic.com,.example.com\n") == (2, "agent", ["api.anthropic.com", ".example.com"])
    assert parse_control("PHASE 3 tests -") == (3, "tests", [])
    assert parse_control("PHASE x tests -") is None
    assert parse_control("PHASE 3 tests") is None
    assert parse_control("HELLO") is None


# ---------------------------------------------------------------- wiring


class Recording(LocalSandbox):
    def __init__(self):
        super().__init__()
        self.events: list[tuple] = []

    def set_phase(self, ws, phase, hosts=None, registries=False, **kw):
        super().set_phase(ws, phase, hosts, registries, **kw)
        self.events.append(("phase", phase, None if hosts is None else list(hosts), registries))

    def run(self, cmd, cwd, env=None, timeout=600):
        self.events.append(("run", cmd))
        return super().run(cmd, cwd, env, timeout)


def test_each_step_runs_in_its_phase(toy_repo):
    from hindfix.evaluate import TextLog, run_agent_phase
    from hindfix.validate import run_side

    head = subprocess.run(["git", "-C", str(toy_repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    task = Task(task_id="t", repo="toy", base_commit=head, fix_commit=head, fix_date="", statement="fix it")
    cfg = RepoConfig(language="javascript", install="echo INSTALL", test="echo TESTS {junit}")
    sb = Recording()
    agent = ShellAgent(AgentConfig(name="a", cmd="echo AGENT", allow_hosts=["api.openai.com"], registries=True))
    run_agent_phase(sb, toy_repo, task, agent, cfg, TextLog())
    assert sb.events == [("phase", "install", None, False), ("run", "echo INSTALL"),
                         ("phase", "agent", ["api.openai.com"], True), ("run", "echo AGENT")]

    sb.events.clear()
    run_side(sb, toy_repo, task, "B", cfg, ["tests/test_core.py"], TextLog())
    kinds = [e[1] if e[0] == "phase" else e[1].split()[1] for e in sb.events]
    assert kinds == ["install", "INSTALL", "tests", "TESTS", "tests", "TESTS"]


def test_local_backend_rejects_unknown_phase(tmp_path):
    sb = LocalSandbox()
    with sb.workspace() as ws:
        sb.set_phase(ws, "tests")
        with pytest.raises(ValueError, match="unknown sandbox phase"):
            sb.set_phase(ws, "deploy")
