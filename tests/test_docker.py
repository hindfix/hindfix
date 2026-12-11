"""The Docker backend: same Sandbox contract, plus real isolation from the host.

Skipped when Docker isn't running (`colima start`)."""
import base64
import getpass
import os
import time
from pathlib import Path

import pytest

from hindfix import models
from hindfix.images import docker_available
from hindfix.models import AgentConfig, Config, RepoConfig, SandboxConfig
from hindfix.sandbox import DockerSandbox, default_sandbox

pytestmark = pytest.mark.skipif(not docker_available(), reason="docker not running")

FAKE = Path(__file__).with_name("fake_agent.py")


@pytest.fixture
def sb() -> DockerSandbox:
    return DockerSandbox(python="3.12")


def test_selected_by_config():
    cfg = Config(sandbox=SandboxConfig(backend="docker"))
    assert isinstance(default_sandbox(cfg), DockerSandbox)
    with pytest.raises(ValueError):
        default_sandbox(Config(sandbox=SandboxConfig(backend="vm")))


def test_run_paths_env_and_isolation(sb, monkeypatch):
    monkeypatch.setenv("HINDFIX_TEST_SECRET", "s3cret")
    with sb.workspace() as ws:
        root = ws.root
        assert ws.agent_path == "/workspace"
        (ws.workspace / "hello.txt").write_text("hi\n")
        env = sb.env(ws, passthrough=["HINDFIX_TEST_SECRET"], extra={"FIXED": "1"})
        r = sb.run("pwd; cat hello.txt; echo $HINDFIX_PROMPT_FILE $HOME $FIXED $HINDFIX_TEST_SECRET; "
                   "echo made > out.txt; env | cut -d= -f1 | sort | tr '\\n' ' '", ws.workspace, env, timeout=60)
        assert r.exit_code == 0, r.stderr
        lines = r.stdout.splitlines()
        assert lines[0] == "/workspace" and lines[1] == "hi"
        assert lines[2] == "/task/prompt.txt /home/hindfix 1 s3cret"
        names = set(lines[3].split())
        assert "SHELL" not in names and "SSH_AUTH_SOCK" not in names
        assert (ws.workspace / "out.txt").read_text() == "made\n"  # written as host uid, visible on host
        # the host is invisible: no home dir, no hindfix state, no source checkout
        r = sb.run(f"ls {Path.home()} || echo NO_HOME; ls {Path.cwd()} || echo NO_CWD; ls /Users 2>&1 || true",
                   ws.workspace, env, timeout=30)
        assert "NO_HOME" in r.stdout and "NO_CWD" in r.stdout
        assert r.exit_code == 0
        # exit codes come through
        assert sb.run("exit 7", ws.workspace, env, timeout=30).exit_code == 7
        # the secret never appears on a command line
        assert "s3cret" not in r.cmd
    assert not root.exists()


def test_timeout_kills_everything(sb):
    with sb.workspace() as ws:
        env = sb.env(ws)
        t0 = time.monotonic()
        r = sb.run("sleep 300 & sleep 300 & sleep 300", ws.workspace, env, timeout=2)
        assert r.timed_out and r.exit_code is None
        assert time.monotonic() - t0 < 30
        left = sb.run(f"ps -u {os.getuid()} -o stat=,comm= | grep sleep || echo NONE", ws.workspace, env, timeout=30)
        # nothing of the command survives, not even as a zombie (only root's keepalive remains)
        assert left.stdout.strip() == "NONE", left.stdout


def test_venv_and_pip(sb):
    with sb.workspace() as ws:
        r = sb.create_venv(ws, "3.12")
        assert r.exit_code == 0, r.stderr
        env = sb.env(ws)
        r = sb.run("python -c 'import sys; print(sys.prefix)'; which python", ws.workspace, env, timeout=60)
        assert r.stdout.split() == ["/venv", "/venv/bin/python"], r.stdout + r.stderr
        assert (ws.venv / "pyvenv.cfg").exists()  # lives on the host mount (bin/python links into the image)


# ---------------------------------------------------------------- end to end

def _fake_setup() -> list[str]:
    b64 = base64.b64encode(FAKE.read_bytes()).decode()
    return [f"mkdir -p /opt/hindfix && echo {b64} | base64 -d > /opt/hindfix/fake_agent.py && chmod -R a+rX /opt/hindfix"]


def _docker_config(**agents: AgentConfig) -> Config:
    return Config(repo=RepoConfig(), agents=dict(agents), sandbox=SandboxConfig(backend="docker"))


@pytest.fixture
def validated_docker(toy, workdir):
    from hindfix.mine import mine_repo
    from hindfix.validate import validate_tasks

    path, shas = toy
    mine_repo(str(path))
    validate_tasks(config=_docker_config())
    valid = models.load_tasks(models.STATUS_VALID)
    assert [t.fix_commit for t in valid] == [shas["real_fix"]]
    return valid[0]


def test_e2e_oracle_noop_fake_on_docker(validated_docker, monkeypatch):
    from hindfix.evaluate import run_agents

    monkeypatch.setenv("HINDFIX_TEST_SECRET", "x")
    monkeypatch.setenv("HINDFIX_HOST_USER", getpass.getuser())
    fake = AgentConfig(name="fake-fix", cmd="python /opt/hindfix/fake_agent.py fix", setup=_fake_setup(),
                       env=["HINDFIX_HOST_USER"], timeout_s=120)
    run_dir = run_agents(["oracle", "noop", "fake-fix"], config=_docker_config(**{"fake-fix": fake}))
    res = {r.agent: r for r in models.load_results(run_dir)}

    assert res["oracle"].resolved, res["oracle"].error
    assert not res["noop"].resolved and res["noop"].f2p_passed == 0
    r = res["fake-fix"]
    log = (run_dir / r.log_path).read_text()
    assert r.resolved, r.error + log[-2000:]
    assert "CWD=/workspace" in log and "PROMPT_OK" in log
    assert "GIT_COMMITS=1" in log and "SECRET_VISIBLE=False" in log
    assert "HOST_HOME_VISIBLE=False" in log
    assert "tests/test_core.py" not in r.model_patch
    assert "/workspace" in (run_dir / r.log_path).read_text()
    # nothing of ours left running
    import subprocess
    ps = subprocess.run(["docker", "ps", "-a", "--filter", f"label=hindfix.owner={os.getpid()}", "-q"],
                        capture_output=True, text=True).stdout.strip()
    assert ps == ""


def test_agent_cannot_write_shared_pip_cache(sb):
    """Untrusted workspaces get a private copy of the pip cache; only validation
    (trusted) workspaces write the shared one."""
    from hindfix.sandbox import _pip_cache_dir

    shared = _pip_cache_dir()
    marker = shared / "agent-was-here"
    marker.unlink(missing_ok=True)
    with sb.workspace() as ws:
        r = sb.run("echo $PIP_CACHE_DIR; touch $PIP_CACHE_DIR/agent-was-here && echo wrote", ws.workspace, sb.env(ws), timeout=30)
        assert r.stdout.split() == ["/pip-cache", "wrote"], r.stdout + r.stderr
    assert not marker.exists()
    with sb.workspace(trusted=True) as ws:
        sb.run("touch $PIP_CACHE_DIR/agent-was-here", ws.workspace, sb.env(ws), timeout=30)
    assert marker.exists()
    marker.unlink()


def test_agent_git_config_stays_in_container(sb, tmp_path):
    """Commands an agent plants in workspace/.git run, at most, inside its own
    container: hindfix's host-side capture never reads that config."""
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from make_toy_repo import make_toy_repo
    from hindfix.evaluate import _head, capture_patch
    from hindfix.models import PYTHON
    from hindfix.sandbox import export_tree, init_single_commit

    repo = tmp_path / "toy"
    make_toy_repo(repo)
    host_marker = tmp_path / "host-marker"
    with sb.workspace() as ws:
        export_tree(repo, "HEAD", ws.workspace)
        init_single_commit(ws.workspace)
        base = _head(ws)
        r = sb.run(f"git config core.fsmonitor 'touch {host_marker}; false' && "
                   "printf 'x = 1\\n' >> toymath/core.py && git status --short", ws.workspace, sb.env(ws), timeout=60)
        assert r.exit_code == 0, r.stderr
        cap = capture_patch(ws, base, PYTHON, [])
        assert b"x = 1" in cap.patch
    assert not host_marker.exists()


def test_container_filesystem_is_read_only_outside_mounts(sb):
    with sb.workspace() as ws:
        env = sb.env(ws)
        r = sb.run("for d in /workspace /task /venv /home/hindfix /tmp /pip-cache; do touch $d/.w || echo BAD $d; done; "
                   "touch /opt/x 2>/dev/null && echo BAD /opt; touch /usr/local/bin/x 2>/dev/null && echo BAD /usr; echo done",
                   ws.workspace, env, timeout=30)
        assert r.stdout.strip() == "done", r.stdout + r.stderr


def test_captured_patch_is_written_outside_the_container(sb, tmp_path):
    """The patch file lives in a folder the container never mounts."""
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from make_toy_repo import make_toy_repo
    from hindfix.evaluate import _head, capture_patch
    from hindfix.models import PYTHON
    from hindfix.sandbox import export_tree, host_dir, init_single_commit

    repo = tmp_path / "toy"
    make_toy_repo(repo)
    with sb.workspace() as ws:
        export_tree(repo, "HEAD", ws.workspace)
        init_single_commit(ws.workspace)
        base = _head(ws)
        r = sb.run("printf 'x = 1\\n' >> toymath/core.py; ls -A /task", ws.workspace, sb.env(ws), timeout=30)
        cap = capture_patch(ws, base, PYTHON, [])
        assert b"x = 1" in cap.patch
        assert (host_dir(ws) / "model.patch").is_file()
        assert not (ws.task_dir / "model.patch").exists()
        seen = sb.run("ls -A /task; ls -A / | grep -c host || true", ws.workspace, sb.env(ws), timeout=30).stdout
        assert "model.patch" not in seen


def _docker_out(*args: str) -> str:
    import subprocess
    return subprocess.run(["docker", *args], capture_output=True, text=True).stdout.strip()


def test_unsignalable_container_is_paused_then_removed(sb, monkeypatch):
    """If signals can't be delivered inside the container (simulated here),
    the container is frozen for the rest of the workspace, later commands are
    refused without hanging, and leaving the workspace removes it."""
    import subprocess

    real = DockerSandbox._docker

    def failing_kill(self, *args, **kw):
        if args and args[0] == "exec" and "kill -" in args[-1]:
            return subprocess.CompletedProcess(args, 1, "", "simulated: cannot start a process")
        return real(self, *args, **kw)

    monkeypatch.setattr(DockerSandbox, "_docker", failing_kill)
    with sb.workspace() as ws:
        name = sb._container
        t0 = time.monotonic()
        r = sb.run("sleep 300", ws.workspace, sb.env(ws), timeout=2)
        assert r.timed_out
        assert time.monotonic() - t0 < 30
        assert _docker_out("inspect", "-f", "{{.State.Paused}}", name) == "true"
        t0 = time.monotonic()
        again = sb.run("echo hi", ws.workspace, sb.env(ws), timeout=30)
        assert again.exit_code == 125 and "paused" in again.stderr
        assert time.monotonic() - t0 < 5
        assert sb.reap(ws) == []
    assert _docker_out("ps", "-a", "-q", "--filter", f"name=^{name}$") == ""
    assert not sb._paused


def test_container_sweep_skips_other_hosts():
    import socket
    import subprocess
    from hindfix.images import base_image

    dead = subprocess.Popen(["true"]); dead.wait()
    image = base_image("3.12")
    names = {"here": f"hindfix-sweeptest-here-{os.getpid()}", "other": f"hindfix-sweeptest-other-{os.getpid()}"}
    hosts = {"here": socket.gethostname(), "other": "some-other-machine.example"}
    try:
        for k, name in names.items():
            subprocess.run(["docker", "run", "-d", "--rm", "--name", name,
                            "--label", f"hindfix.owner={dead.pid}", "--label", f"hindfix.host={hosts[k]}",
                            "--entrypoint", "sleep", image, "300"], check=True, capture_output=True)
        DockerSandbox()  # sweeps on construction
        assert _docker_out("ps", "-a", "-q", "--filter", f"name=^{names['here']}$") == ""
        assert _docker_out("inspect", "-f", "{{.State.Running}}", names["other"]) == "true"
    finally:
        for name in names.values():
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def test_allowlist_network_only_reaches_listed_hosts(sb):
    """Default network = "allowlist": HTTPS to a listed host works through the
    proxy; unlisted hosts, plain HTTP, direct connections and DNS do not."""
    assert sb.network == "allowlist"
    probe = r'''
import socket, urllib.request, urllib.error
def get(url):
    try:
        return urllib.request.urlopen(url, timeout=20).status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception as e:
        return type(e).__name__
def direct():
    try:
        socket.create_connection(("1.1.1.1", 443), timeout=5).close(); return "open"
    except OSError:
        return "blocked"
def dns():
    try:
        socket.getaddrinfo("example.com", 443); return "resolved"
    except OSError:
        return "failed"
print(get("https://pypi.org/simple/pip/"), get("https://example.com/"), get("http://pypi.org/"), direct(), dns())
'''
    with sb.workspace() as ws:
        (ws.root / "tmp" / "probe.py").write_text(probe)
        r = sb.run("python3 " + str(ws.root / "tmp" / "probe.py"), cwd=ws.workspace, env=sb.env(ws), timeout=120)
    assert r.exit_code == 0, r.stderr
    allowed, unlisted, plain, direct, dns = r.stdout.split()
    assert allowed == "200"
    assert unlisted != "200" and plain != "200"
    assert direct == "blocked"
    assert dns == "failed"
    # proxy and network are gone with the workspace
    names = _docker_out("ps", "-a", "--format", "{{.Names}}") + _docker_out("network", "ls", "--format", "{{.Name}}")
    assert f"hindfix-proxy-{ws.token[:12]}" not in names and f"hindfix-net-{ws.token[:12]}" not in names


# ---------------------------------------------------------------- disk limit

def test_disk_limit_stops_a_command_that_writes_past_it(tmp_path, monkeypatch):
    """[sandbox] disk_limit: a command that writes past the cap is stopped and
    reported as disk_limit; one that stays under it is untouched."""
    monkeypatch.setenv("HINDFIX_PIP_CACHE", str(tmp_path / "pip"))  # its private copy counts: keep it empty
    sb = DockerSandbox(python="3.12", disk_limit="16m", network="none")
    with sb.workspace() as ws:
        root = ws.root
        env = sb.env(ws)
        ok = sb.run("dd if=/dev/urandom of=small bs=1M count=2 2>/dev/null && echo ok", ws.workspace, env, timeout=60)
        assert ok.exit_code == 0 and ok.limit is None and ok.stdout.strip() == "ok", ok.stderr
        # writes past the cap (into a folder it then hides) and keeps running:
        # stopped well before its timeout, with every process in the container
        t0 = time.monotonic()
        r = sb.run("mkdir hid && dd if=/dev/zero of=hid/big bs=1M count=24 2>/dev/null && chmod 000 hid; "
                   "sleep 120 & sleep 120", ws.workspace, env, timeout=90)
        assert r.limit == "disk_limit" and not r.timed_out, r
        assert time.monotonic() - t0 < 30
        assert "disk limit" in r.stderr
        left = sb.run(f"ps -u {os.getuid()} -o comm= | grep -c sleep || true", ws.workspace, env, timeout=30)
        assert left.stdout.strip() == "0", left.stdout
        # back under the cap: commands run normally again
        r = sb.run("chmod 700 hid && rm -rf hid && echo freed", ws.workspace, env, timeout=60)
        assert r.limit is None and r.stdout.strip() == "freed", r
        # fills it and exits before any check (into /tmp, also part of the
        # workspace): still caught when it ends
        r = sb.run("dd if=/dev/zero of=/tmp/big bs=1M count=24 2>/dev/null; true", ws.workspace, env, timeout=60)
        assert r.limit == "disk_limit", r
    assert not root.exists()


def test_disk_limit_is_the_recorded_reason(tmp_path, monkeypatch):
    """Install and agent phases that hit the cap end with reason disk_limit,
    not install_failed or a generic agent error."""
    import subprocess
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from make_toy_repo import make_toy_repo
    from hindfix.agents import ShellAgent
    from hindfix.evaluate import TextLog, run_agent_phase
    from hindfix.models import Task
    from hindfix.validate import SideFailed, install

    monkeypatch.setenv("HINDFIX_PIP_CACHE", str(tmp_path / "pip"))
    fill = "dd if=/dev/zero of=big bs=1M count=40 2>/dev/null; sleep 60"
    sb = DockerSandbox(python="3.12", disk_limit="16m", network="none")
    with sb.workspace() as ws:
        with pytest.raises(SideFailed) as e:  # javascript profile: no venv step, just the install command
            install(sb, ws, RepoConfig(language="javascript", install=fill), TextLog())
        assert e.value.reason == "disk_limit"

    repo = tmp_path / "toy"
    make_toy_repo(repo)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    task = Task(task_id="t", repo="toy", base_commit=head, fix_commit=head, fix_date="", statement="fix it")
    agent = ShellAgent(AgentConfig(name="filler", cmd=fill, timeout_s=90))
    outcome, cap = run_agent_phase(sb, repo, task, agent, RepoConfig(language="javascript", install="true"), TextLog())
    assert cap.error and cap.error.startswith("disk_limit") and cap.patch == b""
    assert outcome.error == cap.error
