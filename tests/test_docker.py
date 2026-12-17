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
# HINDFIX_TEST_RUNTIME=gvisor runs the whole file under gVisor (runsc)
RT = os.environ.get("HINDFIX_TEST_RUNTIME", "default")


@pytest.fixture
def sb() -> DockerSandbox:
    return DockerSandbox(python="3.12", runtime=RT)


def test_selected_by_config():
    cfg = Config(sandbox=SandboxConfig(backend="docker", runtime=RT))
    assert isinstance(default_sandbox(cfg), DockerSandbox)
    with pytest.raises(ValueError):
        default_sandbox(Config(sandbox=SandboxConfig(backend="vm")))


def test_runtime_is_the_configured_one(sb):
    """[sandbox] runtime = "gvisor": commands really run on gVisor's kernel."""
    with sb.workspace() as ws:
        r = sb.run("uname -r", ws.workspace, sb.env(ws), timeout=30)
    assert r.exit_code == 0, r.stderr
    assert ("gvisor" in r.stdout) == (RT == "gvisor"), r.stdout


def test_userns_remap_when_the_daemon_has_it(sb):
    """userns-remap in the daemon: on Docker's default runtime, container root
    is an unprivileged uid range in the VM. gVisor containers opt out
    (--userns=host): gVisor keeps the VM's kernel out of reach instead."""
    with sb.workspace() as ws:
        r = sb.run("cat /proc/self/uid_map", ws.workspace, sb.env(ws), timeout=30)
    assert r.exit_code == 0, r.stderr
    first = r.stdout.split()[:2]  # "<inside> <outside> <count>"
    if sb.userns_remap and RT == "default":
        assert first[0] == "0" and first[1] != "0", r.stdout
    elif RT == "gvisor":
        assert "--userns=host" in sb._rt or not sb.userns_remap
    else:
        assert first == ["0", "0"], r.stdout


@pytest.mark.skipif(RT != "gvisor", reason="gVisor only")
def test_gvisor_refuses_to_go_back_online(sb):
    """gVisor can't reattach a network: leaving the tests phase is an error,
    never a silently offline (or online) workspace."""
    with sb.workspace() as ws:
        sb.set_phase(ws, "install")
        sb.set_phase(ws, "tests")
        with pytest.raises(RuntimeError, match="back online"):
            sb.set_phase(ws, "agent")


def test_reap_ignores_the_keepalive_and_keeps_the_container(sb):
    """Nothing left behind: reap finds nothing (the keepalive doesn't count).
    A leftover process is found and stopped, and the workspace still works."""
    with sb.workspace() as ws:
        env = sb.env(ws)
        assert sb.run("true", ws.workspace, env, timeout=30).exit_code == 0
        assert sb.reap(ws) == []
        # run() stops leftovers when each command ends; start one behind its back
        import subprocess
        subprocess.run(["docker", "exec", "-d", "--user", sb._exec_user, sb._container, "sleep", "300"],
                       check=True, capture_output=True)
        time.sleep(1)
        assert len(sb.reap(ws)) == 1, "the leftover sleep was not found"
        r = sb.run("echo alive", ws.workspace, env, timeout=30)
        assert r.stdout.strip() == "alive", r.stderr
        assert sb.reap(ws) == []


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
    return Config(repo=RepoConfig(), agents=dict(agents), sandbox=SandboxConfig(backend="docker", runtime=RT))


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
    assert {r.sandbox for r in res.values()} == {"docker"}
    assert {r.runtime for r in res.values()} == {RT}  # recorded per result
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
        DockerSandbox(runtime=RT)  # sweeps on construction
        assert _docker_out("ps", "-a", "-q", "--filter", f"name=^{names['here']}$") == ""
        assert _docker_out("inspect", "-f", "{{.State.Running}}", names["other"]) == "true"
    finally:
        for name in names.values():
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)


# ---------------------------------------------------------------- network per phase (#17)

PROBE = r'''
import json, os, socket, urllib.request, urllib.error
def get(url):
    try:
        return urllib.request.urlopen(url, timeout=20).status
    except urllib.error.HTTPError as e:
        return e.code  # an answer from the host itself (e.g. 404): it was reached
    except Exception as e:
        return type(e).__name__
def connect(host, port):
    try:
        socket.create_connection((host, port), timeout=5).close(); return "open"
    except OSError:
        return "blocked"
def dns():
    try:
        socket.getaddrinfo("example.com", 443); return "resolved"
    except OSError:
        return "failed"
proxy = os.environ["HTTPS_PROXY"].split("//")[1].rsplit(":", 1)
print(json.dumps({"pypi": get("https://pypi.org/simple/pip/"), "api": get("https://api.anthropic.com/"),
                  "unlisted": get("https://example.com/"), "plain": get("http://pypi.org/"),
                  "direct": connect("1.1.1.1", 443), "proxy": connect(proxy[0], int(proxy[1])), "dns": dns()}))
'''


def _probe(sb, ws) -> dict:
    import json
    path = ws.root / "tmp" / "probe.py"
    path.write_text(PROBE)
    r = sb.run(f"python3 {path}", cwd=ws.workspace, env=sb.env(ws), timeout=180)
    assert r.exit_code == 0, r.stdout + r.stderr
    return json.loads(r.stdout)


def _reached(v) -> bool:
    return isinstance(v, int)  # an HTTP status from the host, not an exception name


def test_network_per_phase(sb):
    """network = "allowlist": install reaches the registries only, the agent its
    API only (registries if it opts in), tests nothing at all; the blocked-access
    note is per phase; nothing is left behind."""
    assert sb.network == "allowlist"
    with sb.workspace() as ws:
        before = _probe(sb, ws)  # no phase yet: nothing allowed
        sb.set_phase(ws, "install")
        install = _probe(sb, ws)
        sb.set_phase(ws, "agent")
        agent = _probe(sb, ws)
        sb.set_phase(ws, "agent", registries=True)
        opted_in = _probe(sb, ws)
        sb.set_phase(ws, "tests")
        tests = _probe(sb, ws)
        blocked = sb.blocked()
    assert not _reached(before["pypi"]) and not _reached(before["api"])
    assert install["pypi"] == 200 and not _reached(install["api"])
    assert _reached(agent["api"]) and not _reached(agent["pypi"])
    assert _reached(opted_in["api"]) and opted_in["pypi"] == 200
    for phase in (before, install, agent, opted_in, tests):
        assert not _reached(phase["unlisted"]), phase
        assert phase["plain"] == 403 or not _reached(phase["plain"]), phase  # the proxy's own refusal
        assert phase["direct"] == "blocked" and phase["dns"] == "failed", phase
    # tests: off the network entirely, so not even the proxy answers
    assert not _reached(tests["pypi"]) and not _reached(tests["api"]) and tests["proxy"] == "blocked"
    assert install["proxy"] == "open"
    assert "api.anthropic.com:443" in blocked["install"] and "pypi.org:443" in blocked["agent"]
    assert "example.com:443" in blocked["start"]
    # proxy and network are gone with the workspace
    names = _docker_out("ps", "-a", "--format", "{{.Names}}") + _docker_out("network", "ls", "--format", "{{.Name}}")
    assert f"hindfix-proxy-{ws.token[:12]}" not in names and f"hindfix-net-{ws.token[:12]}" not in names


TUNNEL = r'''
import os, socket, ssl, time
out = open("/tmp/tunnel.out", "a", buffering=1)
def head(t):
    t.sendall(b"HEAD /simple/pip/ HTTP/1.1\r\nHost: pypi.org\r\n\r\n")
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = t.recv(4096)
        if not chunk:
            return "closed"
        data += chunk
    return data.split(b" ", 2)[1].decode()
try:
    host, port = os.environ["HTTPS_PROXY"].split("//")[1].rsplit(":", 1)
    s = socket.create_connection((host, int(port)), timeout=20)
    s.sendall(b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org:443\r\n\r\n")
    reply = b""
    while b"\r\n\r\n" not in reply:
        reply += s.recv(1)
    t = ssl.create_default_context().wrap_socket(s, server_hostname="pypi.org")
    out.write("first " + head(t) + "\n")
    while not os.path.exists("/tmp/go"):
        time.sleep(0.1)
    try:
        second = head(t)
    except Exception:
        second = "closed"
    out.write("second " + second + "\n")
except Exception as e:
    out.write("error " + repr(e) + "\n")
'''


def test_tunnel_does_not_survive_a_phase_change(sb):
    """A connection opened in one phase is dropped when the phase changes, even
    to a phase that still allows its host. (Between hindfix's commands nothing
    is left running in the container anyway; this holds a tunnel open from a
    process started behind run()'s back, to check the proxy on its own.)"""
    import subprocess
    with sb.workspace() as ws:
        tmp = ws.root / "tmp"
        (tmp / "tunnel.py").write_text(TUNNEL)
        out = tmp / "tunnel.out"
        sb.set_phase(ws, "install")
        subprocess.run(["docker", "exec", "-d", "--user", sb._exec_user, sb._container,
                        "python3", "/tmp/tunnel.py"], check=True, capture_output=True)
        deadline = time.monotonic() + 60
        while "first" not in (out.read_text() if out.exists() else "") and time.monotonic() < deadline:
            time.sleep(0.2)
        assert out.read_text().startswith("first 200"), out.read_text()
        sb.set_phase(ws, "agent", registries=True)  # pypi.org is still allowed here
        (tmp / "go").write_text("")
        deadline = time.monotonic() + 60
        while "second" not in out.read_text() and "error" not in out.read_text() and time.monotonic() < deadline:
            time.sleep(0.2)
        assert out.read_text().splitlines()[-1] == "second closed", out.read_text()
        # a new connection in the new phase works
        assert _probe(sb, ws)["pypi"] == 200


# ---------------------------------------------------------------- disk limit

def test_disk_limit_stops_a_command_that_writes_past_it(tmp_path, monkeypatch):
    """[sandbox] disk_limit: a command that writes past the cap is stopped and
    reported as disk_limit; one that stays under it is untouched."""
    monkeypatch.setenv("HINDFIX_PIP_CACHE", str(tmp_path / "pip"))  # its private copy counts: keep it empty
    sb = DockerSandbox(python="3.12", disk_limit="16m", network="none", runtime=RT)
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
    sb = DockerSandbox(python="3.12", disk_limit="16m", network="none", runtime=RT)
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


# ---------------------------------------------------------------- credential injection (#5)

INJECT_PROBE = r'''
import json, os, socket, ssl, subprocess, sys, urllib.request, urllib.error
def call(method, path, key):
    rq = urllib.request.Request("https://api.anthropic.com" + path, method=method, data=b"{}" if method == "POST" else None,
                                headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        r = urllib.request.urlopen(rq, timeout=30)
        return [r.status, r.read().decode()[:300]]
    except urllib.error.HTTPError as e:
        return [e.code, e.read().decode()[:300]]
    except Exception as e:
        return [type(e).__name__, str(e)[:300]]
def issuer(host):
    p = os.environ["HTTPS_PROXY"].split("//")[1].rsplit(":", 1)
    s = socket.create_connection((p[0], int(p[1])), timeout=20)
    s.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode())
    reply = b""
    while b"\r\n\r\n" not in reply:
        reply += s.recv(1)
    t = ssl.create_default_context().wrap_socket(s, server_hostname=host)
    return dict(x[0] for x in t.getpeercert()["issuer"]).get("commonName", "")
key = os.environ["ANTHROPIC_API_KEY"]
print(json.dumps({"key": key, "ok": call("POST", "/v1/messages", key),
                  "own": call("POST", "/v1/messages", "sk-ant-api03-agents-own-key"),
                  "models": call("GET", "/v1/models", key),
                  "api_issuer": issuer("api.anthropic.com"), "pypi_issuer": issuer("pypi.org"),
                  "curl": subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "-X", "POST",
                                          "-H", "x-api-key: " + key, "https://api.anthropic.com/v1/messages"],
                                         capture_output=True, text=True).stdout,
                  "keys_dir": os.path.exists("/keys"),
                  "found": subprocess.run(["grep", "-rlsF", sys.argv[1], "/workspace", "/task",
                                           "/home/hindfix", "/tmp", "/etc/hindfix-ca", "/proc/self/environ"],
                                          capture_output=True, text=True).stdout}))
'''


def test_proxy_injects_the_credential(sb, monkeypatch):
    """The agent's container holds a placeholder; the proxy swaps the real key
    in for the Anthropic API (TLS through the workspace CA), refuses another
    key and other endpoints, lists both as blocked, and leaves other hosts as
    plain tunnels. The fake key below only ever reaches Anthropic, which
    answers 401."""
    import json
    from hindfix.sandbox import Inject

    fake = "sk-ant-api03-hindfix-test-" + os.urandom(8).hex()
    monkeypatch.setenv("ANTHROPIC_API_KEY", fake)
    inject = Inject(["ANTHROPIC_API_KEY"], ["api.anthropic.com"], ["POST /v1/messages"])
    with sb.workspace(intercept=inject.hosts) as ws:
        sb.set_phase(ws, "install")
        sb.set_phase(ws, "agent", registries=True, inject=inject)
        path = ws.root / "tmp" / "probe.py"
        path.write_text(INJECT_PROBE)
        env = sb.env(ws, passthrough=["ANTHROPIC_API_KEY"])
        r = sb.run(f"python3 {path} {fake[-16:]}", cwd=ws.workspace, env=env, timeout=180)
        assert r.exit_code == 0, r.stdout + r.stderr
        out = json.loads(r.stdout)
        blocked = sb.blocked()
        trust = (ws.root / ".trust" / "ca.pem").read_text()
        sb.set_phase(ws, "tests")
        assert ws.placeholders == {}
    assert out["key"] != fake and out["key"].startswith("sk-ant-api03-hindfix-placeholder-")
    # reached Anthropic with the real (here: fake) key: its own 401, not the proxy's 403
    assert out["ok"][0] == 401 and "authentication_error" in out["ok"][1], out["ok"]
    assert out["curl"] == "401"  # curl trusts it too (the system bundle)
    assert out["own"][0] == 403 and "hindfix sandbox refused" in out["own"][1]
    assert out["models"][0] == 403 and "endpoint not allowed" in out["models"][1]
    assert out["api_issuer"].startswith("hindfix workspace CA") and not out["pypi_issuer"].startswith("hindfix")
    assert not out["keys_dir"] and out["found"] == "", out["found"]  # the real key is nowhere in the container
    assert "BEGIN CERTIFICATE" in trust and "PRIVATE KEY" not in trust
    denied = blocked["agent"]
    assert "api.anthropic.com GET /v1/models (endpoint not allowed)" in denied
    assert any(d.startswith("api.anthropic.com POST /v1/messages (x-api-key is not the key") for d in denied)
    assert not any(fake in d for d in denied)


def test_home_files_reach_home_only(validated_docker, tmp_path):
    """home_files land in the container's HOME (0600, readable by the agent's
    uid) before cmd runs, and nowhere else: not in the image, the workspace,
    the patch, the logs or results.jsonl."""
    import hashlib
    import subprocess
    from hindfix.evaluate import run_agents
    from hindfix.images import agent_image

    marker = "hindfix-fake-docker-credential-" + os.urandom(6).hex()
    src = tmp_path / "creds" / "auth.json"
    src.parent.mkdir()
    src.write_text('{"token": "%s"}\n' % marker)
    sha = hashlib.sha256(src.read_bytes()).hexdigest()
    check = f"""python - <<'PY'
import hashlib, os, pathlib, stat
home = pathlib.Path(os.environ["HOME"])
f = home / ".codex/auth.json"
assert str(home) == "/home/hindfix", home
assert f.is_file() and stat.S_IMODE(f.stat().st_mode) == 0o600, oct(f.stat().st_mode)
assert hashlib.sha256(f.read_bytes()).hexdigest() == "{sha}", "sha"
assert not any(f.read_bytes() in p.read_bytes() for p in pathlib.Path("/workspace").rglob("*")
               if p.is_file() and ".git" not in p.parts), "in workspace"
print("ok")
PY"""
    agent = AgentConfig(name="login", cmd=check, timeout_s=120, docker_setup=["true"],
                        home_files={".codex/auth.json": str(src)})
    run_dir = run_agents(["login"], config=_docker_config(login=agent))
    (r,) = models.load_results(run_dir)
    log = (run_dir / r.log_path).read_text()
    assert r.exit_code == 0 and r.error is None, log[-3000:]
    assert "\nok\n" in log
    for p in run_dir.rglob("*"):
        if p.is_file():
            assert marker not in p.read_text(errors="replace"), p
    # the agent's image holds no trace of it (it is built from docker_setup only)
    image = agent_image("3.12", ["true"])
    out = subprocess.run(["docker", "run", "--rm", "--entrypoint", "sh", image, "-c",
                          f"grep -rls {marker} /home /root /etc /opt /tmp /var /usr/local 2>/dev/null; "
                          "ls -A /home/hindfix 2>/dev/null; echo done"],
                         capture_output=True, text=True, timeout=300)
    assert out.stdout.strip().splitlines()[-1] == "done" and marker not in out.stdout, out.stdout
    assert ".codex" not in out.stdout
