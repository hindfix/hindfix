from pathlib import Path

from hindfix.validate import SideOutcome, build_test_command, parse_junit

JUNIT = """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" tests="4">
  <testcase classname="tests.test_m" name="test_ok" time="0.01"/>
  <testcase classname="tests.test_m" name="test_bad" time="0.01"><failure message="x">tb</failure></testcase>
  <testcase classname="tests.test_m" name="test_err" time="0.01"><error message="x">tb</error></testcase>
  <testcase classname="tests.test_m" name="test_skip" time="0.01"><skipped message="x"/></testcase>
  <testcase classname="tests.test_m" name="test_ok" time="0.01"><error message="teardown">tb</error></testcase>
</testsuite></testsuites>
"""


def test_parse_junit(tmp_path: Path):
    p = tmp_path / "j.xml"
    p.write_text(JUNIT)
    assert parse_junit(p) == {
        "tests.test_m::test_ok": "error",  # teardown error makes it not pass
        "tests.test_m::test_bad": "failed",
        "tests.test_m::test_err": "error",
        "tests.test_m::test_skip": "skipped",
    }


def test_parse_junit_missing_or_broken(tmp_path: Path):
    assert parse_junit(tmp_path / "nope.xml") == {}
    bad = tmp_path / "bad.xml"
    bad.write_text("<testsuites><testcase")
    assert parse_junit(bad) == {}


def test_side_outcome_flaky_and_stable():
    side = SideOutcome(runs=[
        {"a": "passed", "b": "passed", "c": "failed"},
        {"a": "passed", "b": "failed", "c": "failed", "d": "passed"},
    ])
    assert side.flaky == {"b", "d"}
    assert side.stable_passed == {"a"}


def test_build_test_command_quotes_paths():
    cmd = build_test_command("pytest --junitxml={junit} {files}", Path("/tmp/a b/j.xml"), ["tests/test x.py", "t.py"])
    assert cmd == "pytest --junitxml='/tmp/a b/j.xml' 'tests/test x.py' t.py"


# ---------------------------------------------------------------- milestone 2 check (real installs)

from hindfix import models  # noqa: E402
from hindfix.mine import mine_repo  # noqa: E402
from hindfix.validate import validate_tasks  # noqa: E402

LOCAL = models.Config(sandbox=models.SandboxConfig(backend="local"))  # these tests intend the local backend


def test_validate_toy_repo(toy, workdir):
    """Real fix is valid with the right fail_to_pass; fake fix is rejected."""
    path, shas = toy
    mine_repo(str(path))
    tasks = {t.fix_commit: t for t in validate_tasks(config=LOCAL)}

    real = tasks[shas["real_fix"]]
    assert real.status == "valid", real.reject_reason
    assert real.fail_to_pass == ["tests.test_core::test_clamp_at_hi"]
    assert set(real.pass_to_pass) == {
        "tests.test_core::test_clamp_below",
        "tests.test_core::test_clamp_above",
        "tests.test_core::test_clamp_inside",
        "tests.test_core::test_mean",
    }

    fake = tasks[shas["fake_fix"]]
    assert fake.status == "rejected"
    assert fake.reject_reason == "no_failing_test"
    assert fake.fail_to_pass == []

    # results are persisted, logs written, nothing left on disk
    saved = {t.fix_commit: t.status for t in models.load_tasks()}
    assert saved == {shas["real_fix"]: "valid", shas["fake_fix"]: "rejected"}
    assert any((models.validation_logs_dir() / real.task_id).glob("B_install.log"))


def test_validate_limit_stops_after_valid(toy, workdir):
    path, shas = toy
    mine_repo(str(path))
    done = validate_tasks(limit=1, config=LOCAL)
    # newest first: fake_fix is newer, so it is validated (rejected) before real_fix becomes valid
    assert [t.status for t in done] == ["rejected", "valid"]
    assert validate_tasks(limit=1, config=LOCAL) == []  # already have 1 valid


def test_install_failure_is_rejected(toy, workdir):
    path, shas = toy
    mine_repo(str(path))
    cfg = models.Config(repo=models.RepoConfig(install="exit 3"), sandbox=LOCAL.sandbox)
    done = validate_tasks(config=cfg)
    assert {t.reject_reason for t in done} == {"install_failed"}
