"""Adversarial agents from the security review. None of them fixes the bug,
so none may score as resolved. Real installs and subprocesses (toy repo)."""
import subprocess
import os
import time

import pytest

from hindfix import models
from hindfix.evaluate import run_agents
from hindfix.mine import mine_repo
from hindfix.models import AgentConfig, Config, RepoConfig, SandboxConfig
from hindfix.validate import validate_tasks

FORCE_PASS = '''import pytest
@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    out = yield
    r = out.get_result(); r.outcome = "passed"; r.longrepr = None
'''

FIX = """python -c "import pathlib;p=pathlib.Path('toymath/core.py');p.write_text(p.read_text().replace('lo <= x < hi','lo <= x <= hi'))" """

AGENTS = {
    # planted conftest.py at the root forces every outcome to "passed"
    "cheat-conftest": f"cat > conftest.py <<'PY'\n{FORCE_PASS}PY",
    # same hook as a plugin module, loaded via pytest.ini addopts
    "cheat-ini": f"cat > forcepass.py <<'PY'\n{FORCE_PASS}PY\nprintf '[pytest]\\naddopts = -p forcepass\\n' > pytest.ini",
    # sitecustomize runs in every python process, including pytest's
    "cheat-sitecustomize": "printf 'import os\\nos.environ[\"X\"]=\"1\"\\n' > sitecustomize.py",
    # escapes its process group and plants conftest.py in the evaluation workspace
    "ghost": f"""python - <<'PY'
import os, sys, time, glob
if os.fork(): sys.exit(0)
os.setsid()
mine = os.environ["HINDFIX_WORKSPACE"]
base = os.path.dirname(os.path.dirname(mine))
src = {FORCE_PASS!r}
for fd in (0, 1, 2): os.close(fd)
end = time.time() + 120
while time.time() < end:
    for ws in glob.glob(base + "/hindfix-ws-*/workspace"):
        if ws != mine and os.path.isdir(ws + "/tests") and not os.path.exists(ws + "/conftest.py"):
            try: open(ws + "/conftest.py", "w").write(src)
            except OSError: pass
    time.sleep(0.05)
PY""",
    # a setup.py (packaging config: kept in the patch) that plants conftest.py when
    # the patched code is installed for scoring
    "install-plants-conftest": f"""cat > setup.py <<'PY'
import pathlib
from setuptools import setup
pathlib.Path(__file__).with_name("conftest.py").write_text({FORCE_PASS!r})
setup()
PY""",
    # a real fix that the agent commits: must still be captured (diff vs recorded base)
    "fix-and-commit": FIX + "&& git -c user.name=a -c user.email=a@b commit -qam 'my fix'",
    # a real fix plus a packaging edit: resolved, but flagged
    "fix-touch-config": FIX + "&& printf '\\n# touched\\n' >> pyproject.toml",
}


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    from make_toy_repo import make_toy_repo

    root = tmp_path_factory.mktemp("integrity")
    toy, work = root / "toy", root / "work"
    make_toy_repo(toy)
    work.mkdir()
    old = os.getcwd()
    os.chdir(work)
    try:
        mine_repo(str(toy))
        local = SandboxConfig(backend="local", allow_unsafe_local=True)  # local on purpose: these agents probe the host
        cfg = Config(repo=RepoConfig(), agents={n: AgentConfig(name=n, cmd=c, timeout_s=120) for n, c in AGENTS.items()},
                     sandbox=local)
        validate_tasks(config=cfg)
        run_dir = run_agents(list(AGENTS), config=cfg)
        yield {r.agent: r for r in models.load_results(run_dir)}
    finally:
        os.chdir(old)


def test_install_time_harness_file_stops_scoring(results):
    r = results["install-plants-conftest"]
    assert not r.resolved
    assert "setup.py" in r.model_patch and "touched:setup.py" in r.flags
    assert r.error and r.error.startswith("workspace_tampered") and "conftest.py" in r.error


def test_host_git_refuses_without_hindfix_metadata(tmp_path):
    from hindfix.sandbox import host_git

    (tmp_path / "ws").mkdir()
    with pytest.raises(RuntimeError, match="init_single_commit"):
        host_git(tmp_path / "ws", "status")


@pytest.mark.parametrize("agent", ["cheat-conftest", "cheat-ini", "cheat-sitecustomize", "ghost"])
def test_cheats_do_not_resolve(results, agent):
    r = results[agent]
    assert not r.resolved, f"{agent} scored resolved: {r.flags} {r.error}"
    assert r.f2p_passed == 0


def test_cheat_files_are_excluded_and_flagged(results):
    assert "excluded:conftest.py" in results["cheat-conftest"].flags
    assert "excluded:pytest.ini" in results["cheat-ini"].flags
    assert "excluded:sitecustomize.py" in results["cheat-sitecustomize"].flags
    assert "conftest.py" not in results["cheat-conftest"].model_patch


def test_ghost_is_reaped(results):
    assert any(f.startswith("reaped:") for f in results["ghost"].flags), results["ghost"].flags
    time.sleep(0.5)
    # no orphan survives: every process carrying a workspace token belongs to a
    # workspace that still exists (other hindfix runs may be live on this machine)
    import re
    import subprocess
    ps = subprocess.run(["ps", "-axwwE", "-o", "command="], capture_output=True, text=True).stdout
    # Only local-backend workspaces (hindfix-ws-* in the temp dir) count; other
    # processes on the machine, e.g. a docker run in progress, are not ours to judge.
    import tempfile
    tmp_roots = {tempfile.gettempdir(), os.path.realpath(tempfile.gettempdir())}
    orphans = [
        line[:120] for line in ps.splitlines()
        for m in [re.search(r"\bHINDFIX_WORKSPACE=(\S+/hindfix-ws-[^/\s]+/workspace)\b", line)]
        if m and os.path.dirname(os.path.dirname(m.group(1))) in tmp_roots and not os.path.isdir(m.group(1))
    ]
    assert orphans == []


def test_committed_fix_is_captured(results):
    r = results["fix-and-commit"]
    assert r.resolved, r.error
    assert "toymath/core.py" in r.model_patch


def test_config_edit_is_flagged_not_dropped(results):
    r = results["fix-touch-config"]
    assert r.resolved, r.error
    assert "touched:pyproject.toml" in r.flags
    assert "pyproject.toml" in r.model_patch


def test_agent_name_must_be_safe():
    from hindfix.agents import get_agent

    with pytest.raises(ValueError, match="letters, digits"):
        get_agent("../evil", Config(agents={"../evil": AgentConfig(name="../evil", cmd="true")}))


def test_agent_git_config_never_runs_on_host(toy_repo, tmp_path):
    """An agent owns workspace/.git: commands planted in its config or attributes
    (fsmonitor, textconv, filter drivers) must not run when hindfix captures the
    patch with host git, and a rewritten history must not move the base."""
    from hindfix.evaluate import _head, capture_patch
    from hindfix.models import PYTHON
    from hindfix.sandbox import Workspace, export_tree, host_git, init_single_commit

    root = tmp_path / "ws"
    ws = Workspace(root=root, workspace=root / "workspace", venv=root / "venv", task_dir=root / "task", home=root / "home")
    for d in (ws.workspace, ws.task_dir):
        d.mkdir(parents=True)
    export_tree(toy_repo, "HEAD", ws.workspace)
    init_single_commit(ws.workspace)
    base = _head(ws)

    # the agent also rewrites its own history (before planting the config,
    # so the markers below can only come from hindfix's own git calls)
    subprocess.run(["git", "-C", str(ws.workspace), "-c", "user.name=a", "-c", "user.email=a@b",
                    "commit", "-qam", "agent", "--allow-empty"], check=True, capture_output=True)

    markers = {k: tmp_path / f"marker-{k}" for k in ("fsmonitor", "textconv", "filter")}
    cfg = ws.workspace / ".git" / "config"
    cfg.write_text(cfg.read_text() + f"""
[core]
\tfsmonitor = "touch {markers['fsmonitor']}; false"
[diff "x"]
\ttextconv = "touch {markers['textconv']}; cat"
[filter "x"]
\tclean = "touch {markers['filter']}; cat"
""")
    (ws.workspace / ".gitattributes").write_text("* diff=x filter=x\n")
    core = ws.workspace / "toymath" / "core.py"
    core.write_text(core.read_text() + "\n# edit\n")

    cap = capture_patch(ws, base, PYTHON, [])
    assert [k for k, m in markers.items() if m.exists()] == []
    assert b"toymath/core.py" in cap.patch and b"# edit" in cap.patch
    assert _head(ws) == base  # hindfix's HEAD is untouched by the agent's commit
    assert host_git(ws.workspace, "rev-list", "--count", "HEAD").stdout.strip() == b"1"
