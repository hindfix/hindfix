"""Script a tiny pure-Python git repo used as a fixture for hindfix's tests.

Usage: python tests/make_toy_repo.py <dest>

History (oldest first):
  initial   package `toymath` + passing tests; `clamp(x, lo, hi)` returns lo when x == hi
  real_fix  fixes clamp, adds tests/test_core.py::test_clamp_at_hi (fails before, passes after)
  docs      README.md only, message says "fix typo in docs" (must not be mined)
  refactor  renames a helper in toymath/text.py, no test change (must not be mined)
  fake_fix  "Fix slugify ..." touching toymath/text.py and adding a test that already passes
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

NAME = "Toy Dev"
EMAIL = "toy@example.com"

PYPROJECT = """\
[build-system]
requires = ["setuptools>=61"]
build-backend = "setuptools.build_meta"

[project]
name = "toymath"
version = "0.1.0"
requires-python = ">=3.8"

[tool.setuptools]
packages = ["toymath"]
"""

INIT = """\
from .core import clamp, mean
from .text import slugify

__all__ = ["clamp", "mean", "slugify"]
"""

CORE_BUGGY = '''\
def clamp(x, lo, hi):
    """Limit x to the closed range [lo, hi]."""
    if x > hi:
        return hi
    if lo <= x < hi:
        return x
    return lo


def mean(xs):
    """Arithmetic mean of a non-empty sequence."""
    xs = list(xs)
    return sum(xs) / len(xs)
'''

CORE_FIXED = CORE_BUGGY.replace("if lo <= x < hi:", "if lo <= x <= hi:")

TEXT_V1 = '''\
import re


def _norm(s):
    return re.sub(r"\\s+", " ", s).strip()


def slugify(s):
    """Lowercase words joined by single dashes."""
    words = _norm(s).lower().split(" ")
    return "-".join(w for w in words if w)
'''

TEXT_V2 = TEXT_V1.replace("_norm", "_collapse_whitespace")

TEXT_V3 = '''\
import re


def _collapse_whitespace(s):
    return re.sub(r"\\s+", " ", s).strip()


def slugify(s):
    """Lowercase words joined by single dashes.

    Runs of whitespace collapse to one separator, so "a   b" -> "a-b".
    """
    return "-".join(_collapse_whitespace(s).lower().split())
'''

TEST_CORE_V1 = """\
from toymath import clamp, mean


def test_clamp_below():
    assert clamp(-5, 0, 10) == 0


def test_clamp_above():
    assert clamp(50, 0, 10) == 10


def test_clamp_inside():
    assert clamp(3, 0, 10) == 3


def test_mean():
    assert mean([1, 2, 3]) == 2
"""

TEST_CORE_V2 = TEST_CORE_V1 + """

def test_clamp_at_hi():
    assert clamp(10, 0, 10) == 10
"""

TEST_TEXT_V1 = """\
from toymath import slugify


def test_slugify_basic():
    assert slugify("Hello World") == "hello-world"
"""

TEST_TEXT_V2 = TEST_TEXT_V1 + """

def test_slugify_repeated_spaces():
    assert slugify("  Hello    big   World ") == "hello-big-world"
"""

README_V1 = "# toymath\n\nTiny math helpres for tests.\n"
README_V2 = "# toymath\n\nTiny math helpers for tests.\n"


def _git(dest: Path, *args: str, when: int = 0) -> str:
    date = f"2024-01-{when + 1:02d}T10:00:00+00:00"
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    ident = ["-c", f"user.name={NAME}", "-c", f"user.email={EMAIL}", "-c", "commit.gpgsign=false"]
    out = subprocess.run(
        ["git", "-C", str(dest), *ident, *args], env=env, check=True, capture_output=True, text=True
    )
    return out.stdout.strip()


def _commit(dest: Path, files: dict[str, str], message: str, when: int) -> str:
    for rel, content in files.items():
        p = dest / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    _git(dest, "add", "-A", when=when)
    _git(dest, "commit", "-q", "-m", message, when=when)
    return _git(dest, "rev-parse", "HEAD", when=when)


def make_toy_repo(dest: Path) -> dict[str, str]:
    """Create the toy repo at `dest` and return {role: sha} for the interesting commits."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    _git(dest, "init", "-q", "-b", "main")
    shas = {}
    shas["initial"] = _commit(
        dest,
        {
            "pyproject.toml": PYPROJECT,
            "README.md": README_V1,
            ".gitignore": "__pycache__/\n*.egg-info/\n.pytest_cache/\n",
            "toymath/__init__.py": INIT,
            "toymath/core.py": CORE_BUGGY,
            "toymath/text.py": TEXT_V1,
            "tests/test_core.py": TEST_CORE_V1,
            "tests/test_text.py": TEST_TEXT_V1,
        },
        "Initial toymath package with clamp, mean and slugify",
        when=0,
    )
    shas["real_fix"] = _commit(
        dest,
        {"toymath/core.py": CORE_FIXED, "tests/test_core.py": TEST_CORE_V2},
        "Fix clamp returning lo when x equals hi\n\n"
        "The upper bound check was exclusive, so clamp(10, 0, 10) gave 0.\n",
        when=1,
    )
    shas["docs"] = _commit(
        dest,
        {"README.md": README_V2},
        "Docs: fix typo in docs for the toymath package README\n",
        when=2,
    )
    shas["refactor"] = _commit(
        dest,
        {"toymath/text.py": TEXT_V2},
        "Rename internal whitespace helper in the text module for clarity\n",
        when=3,
    )
    shas["fake_fix"] = _commit(
        dest,
        {"toymath/text.py": TEXT_V3, "tests/test_text.py": TEST_TEXT_V2},
        "Fix slugify handling of repeated whitespace between words\n\n"
        "Use str.split() directly and document the behaviour with a test.\n",
        when=4,
    )
    return shas


# ---------------------------------------------------------------- test-strength repo

GRADE_BUGGY = '''\
def grade(score):
    """Letter grade; the cut-offs are inclusive."""
    if score > 90:
        return "A"
    if score > 80:
        return "B"
    return "C"
'''

GRADE_FIXED = GRADE_BUGGY.replace("score > 90", "score >= 90").replace("score > 80", "score >= 80")

BOUNDS_BUGGY = '''\
def below(x, hi):
    return x < hi


def above(x, lo):
    return x > lo
'''

BOUNDS_FIXED = BOUNDS_BUGGY.replace("x < hi", "x <= hi").replace("x > lo", "x >= lo")

TEST_GRADE_V1 = """\
from toygrade.grade import grade


def test_grade_far_from_cutoffs():
    assert grade(100) == "A"
    assert grade(50) == "C"
"""

TEST_GRADE_V2 = TEST_GRADE_V1 + """

def test_grade_cutoffs():
    assert grade(90) == "A"
    assert grade(89) == "B"
    assert grade(80) == "B"
    assert grade(79) == "C"
"""

TEST_BOUNDS_V1 = """\
from toygrade.bounds import above, below


def test_far_from_bounds():
    assert below(1, 5) and above(5, 1)
"""

# weak: the fix made both bounds inclusive, the new test checks only one
TEST_BOUNDS_V2 = TEST_BOUNDS_V1 + """

def test_below_is_inclusive():
    assert below(5, 5)
"""


def make_strength_repo(dest: Path) -> dict[str, str]:
    """A repo with two two-hunk fixes: `strong` (its tests cover every changed
    line) and `weak` (its tests cover one of the two hunks)."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    _git(dest, "init", "-q", "-b", "main")
    shas = {}
    shas["initial"] = _commit(
        dest,
        {
            "pyproject.toml": PYPROJECT.replace("toymath", "toygrade"),
            ".gitignore": "__pycache__/\n*.egg-info/\n.pytest_cache/\n",
            "toygrade/__init__.py": "",
            "toygrade/grade.py": GRADE_BUGGY,
            "toygrade/bounds.py": BOUNDS_BUGGY,
            "tests/test_grade.py": TEST_GRADE_V1,
            "tests/test_bounds.py": TEST_BOUNDS_V1,
        },
        "Initial toygrade package with grade, below and above",
        when=0,
    )
    shas["strong"] = _commit(
        dest,
        {"toygrade/grade.py": GRADE_FIXED, "tests/test_grade.py": TEST_GRADE_V2},
        "Fix grade cut-offs being exclusive\n\ngrade(90) gave B and grade(80) gave C.\n",
        when=1,
    )
    shas["weak"] = _commit(
        dest,
        {"toygrade/bounds.py": BOUNDS_FIXED, "tests/test_bounds.py": TEST_BOUNDS_V2},
        "Fix below and above excluding the bound itself\n\nBoth checks should be inclusive.\n",
        when=2,
    )
    return shas


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python tests/make_toy_repo.py <dest>")
    for role, sha in make_toy_repo(Path(sys.argv[1])).items():
        print(f"{role:10} {sha}")
