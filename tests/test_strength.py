from pathlib import Path

import pytest
from make_toy_repo import make_strength_repo

from hindfix import models
from hindfix.mine import mine_repo
from hindfix.models import JAVASCRIPT, PYTHON, Task
from hindfix.strength import SourceFile, all_variants, line_mutations, measure_tasks, pick_variants
from hindfix.validate import validate_tasks

LOCAL = models.Config(sandbox=models.SandboxConfig(backend="local"))  # these tests intend the local backend

# ---------------------------------------------------------------- variant generation (no sandbox)


def _news(line, profile=PYTHON):
    return [(kind, new) for kind, new, _ in line_mutations(line, profile)]


def test_python_mutations_skip_strings_and_comments():
    assert _news('    if x <= y and s == "a < b":  # x > 1\n') == [
        ("compare", '    if x < y and s == "a < b":  # x > 1\n'),
        ("compare", '    if x <= y and s != "a < b":  # x > 1\n'),
        ("boolop", '    if x <= y or s == "a < b":  # x > 1\n'),
    ]
    assert _news("    return f(0, 12, 1.5, x2), True\n") == [
        ("int", "    return f(1, 12, 1.5, x2), True\n"),
        ("int", "    return f(0, 13, 1.5, x2), True\n"),
        ("int", "    return f(0, 11, 1.5, x2), True\n"),
        ("boolconst", "    return f(0, 12, 1.5, x2), False\n"),
    ]
    # arrows, shifts and annotations are not comparisons
    assert _news("def f(x) -> int: return x >> y << z\n") == []


def test_javascript_mutations():
    assert _news("  return a === b && ok(`x < y`) || false // a > b\n", JAVASCRIPT) == [
        ("compare", "  return a !== b && ok(`x < y`) || false // a > b\n"),
        ("boolop", "  return a === b || ok(`x < y`) || false // a > b\n"),
        ("boolop", "  return a === b && ok(`x < y`) && false // a > b\n"),
        ("boolconst", "  return a === b && ok(`x < y`) || true // a > b\n"),
    ]
    assert _news("const f = (x) => x\n", JAVASCRIPT) == []


def test_variants_skip_duplicates_and_identity():
    base = "def f(x):\n    if x > 0:\n        return 1\n    return 2\n"
    fix = "def f(x):\n    if x >= 0:\n        return 1\n    return 3\n"
    variants = all_variants([SourceFile("m.py", base, fix)], PYTHON)
    descs = [v.desc for v in variants]
    # flipping `>=` back equals leaving hunk 1 out; `3 -> 2` equals leaving hunk 2 out
    assert descs == [
        "partial fix: hunk 1/2 (m.py:2) left out",
        "partial fix: hunk 2/2 (m.py:4) left out",
        "m.py:2 `0` -> `1`",
        "m.py:4 `3` -> `4`",
        "m.py:4 deleted: return 3",
    ]
    assert variants[-1].files["m.py"].endswith("        return 1\n    pass\n")
    assert len({tuple(sorted(v.files.items())) for v in variants}) == len(variants)
    assert all(v.files["m.py"] not in (base, fix) for v in variants)


def test_docstrings_are_not_mutated_but_triple_quotes_in_strings_do_not_confuse():
    base = 'Q = \'"""\'  # a lone """ in a comment\n\n\ndef f(x):\n    return x\n'
    fix = ('Q = \'"""\'  # a lone """ in a comment\n\n\ndef f(x):\n    """Return x\n    when x > 1.\n    """\n'
           "    return x + 1\n")
    descs = [v.desc for v in all_variants([SourceFile("m.py", base, fix)], PYTHON)]
    assert descs == ["m.py:8 `1` -> `2`", "m.py:8 `1` -> `0`", "m.py:8 deleted: return x + 1"]


def test_single_hunk_fix_has_no_partial_variant():
    variants = all_variants([SourceFile("m.py", "x = 1\n", "x = 2\n")], PYTHON)
    assert [v.desc for v in variants] == ["m.py:1 `2` -> `3`", "m.py:1 deleted: x = 2"]  # 2 -> 1 is the base


def test_pick_variants_is_capped_seeded_and_round_robin():
    base = "".join(f"a{i} = {i}\n" for i in range(10))
    fix = "".join(f"a{i} = {i + 100}\n" if i % 2 == 0 else f"a{i} = {i}\n" for i in range(10))
    variants = all_variants([SourceFile("m.py", base, fix)], PYTHON)
    picked = pick_variants(variants, "t1", 6)
    assert len(picked) == 6
    assert [v.kind for v in picked[:3]] == ["partial", "int", "delete"]
    assert [v.desc for v in pick_variants(variants, "t1", 6)] == [v.desc for v in picked]
    assert [v.desc for v in pick_variants(variants, "t1", 6, seed=1)] != [v.desc for v in picked]


def test_old_task_file_without_test_strength_loads(tmp_path: Path):
    p = tmp_path / "t.json"
    p.write_text('{"task_id": "t", "repo": "r", "base_commit": "a", "fix_commit": "b", '
                 '"fix_date": "2024-01-01", "statement": "s", "status": "valid"}')
    assert Task.load(p).test_strength is None


# ---------------------------------------------------------------- real runs (local sandbox)


@pytest.fixture
def strength_repo(tmp_path: Path):
    path = tmp_path / "grade"
    return path, make_strength_repo(path)


def test_strength_strong_and_weak_tasks(strength_repo, workdir):
    path, shas = strength_repo
    mine_repo(str(path))
    assert {t.status for t in validate_tasks(config=LOCAL)} == {"valid"}

    measured = {t.fix_commit: t for t in measure_tasks(max_variants=10, config=LOCAL)}
    strong = measured[shas["strong"]].test_strength
    assert "error" not in strong
    assert strong["total"] == 6
    assert strong["caught"] == 6 and strong["missed"] == []
    assert {v["reason"] for v in strong["variants"]} == {"tests_failed"}

    weak = measured[shas["weak"]].test_strength
    assert (weak["caught"], weak["total"]) == (2, 4)
    assert sorted(weak["missed"]) == [
        "partial fix: hunk 2/2 (toygrade/bounds.py:6) left out",
        "toygrade/bounds.py:6 deleted: return x >= lo",
    ]

    # persisted on the task files; already-measured tasks are skipped next time
    saved = {t.fix_commit: t.test_strength for t in models.load_tasks()}
    assert saved[shas["weak"]]["caught"] == 2
    assert measure_tasks(config=LOCAL) == []
    log_dir = models.validation_logs_dir() / measured[shas["weak"]].task_id / "strength"
    assert (log_dir / "control_install.log").exists() and (log_dir / "v01_test.log").exists()


def test_strength_install_failure_counts_as_caught(strength_repo, workdir):
    path, shas = strength_repo
    mine_repo(str(path))
    validate_tasks(config=LOCAL)
    weak_id = models.make_task_id("grade", shas["weak"])
    # an install that breaks whenever below() is not inclusive
    install = "grep -q 'x <= hi' toygrade/bounds.py && pip install -e . && pip install pytest"
    cfg = models.Config(repo=models.RepoConfig(install=install), sandbox=LOCAL.sandbox)
    (task,) = measure_tasks(task_ids=[weak_id], config=cfg)
    s = task.test_strength
    reasons = {v["desc"]: (v["caught"], v["reason"]) for v in s["variants"]}
    assert reasons["partial fix: hunk 1/2 (toygrade/bounds.py:2) left out"] == (True, "install_failed")
    assert reasons["toygrade/bounds.py:2 deleted: return x <= hi"] == (True, "install_failed")
    assert (s["caught"], s["total"]) == (2, 4)
