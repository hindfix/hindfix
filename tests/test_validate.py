from pathlib import Path

from rewind.validate import SideOutcome, build_test_command, parse_junit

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
