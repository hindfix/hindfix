"""Opt-in interface hints for tasks whose tests check names the statement never mentions.

With `hindfix run --hints` the prompt also lists:
  - the hidden tests that will check the change (names only, never bodies), and
  - the code names those tests use that the reference fix added or changed:
    function and method signatures, classes, and module constants with their type.
Values, bodies and expected strings are never shown.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from .models import LanguageProfile, Task, clean_statement, git

HINTS_PROMPT = """You are in a Python repository at {workspace}. The maintainers want this change:
---
{statement}
---
Implement it by editing the source code. Hidden tests will check your work; they are listed
below with the names in the code they rely on, as the maintainers defined them. Match those
names and signatures exactly. Existing tests must keep passing: run them. Do not edit or add
tests. Do not commit. Stop when the change is complete.

Tests that will check the change:
{tests}
{interface}"""


def _module_name(path: str) -> str:
    parts = list(Path(path).with_suffix("").parts)
    if parts and parts[0] in ("src", "lib"):
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    return f"{node.name}({ast.unparse(node.args)})"


def _shape(value: ast.expr) -> str:
    kinds = {ast.List: "list", ast.Tuple: "tuple", ast.Dict: "dict", ast.Set: "set",
             ast.ListComp: "list", ast.DictComp: "dict", ast.SetComp: "set"}
    if type(value) in kinds:
        return kinds[type(value)]
    if isinstance(value, ast.Constant):
        return type(value.value).__name__
    return "value"


def interface(source: str) -> dict[str, str]:
    """{qualified name: rendered interface} for a module's top-level API."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    out: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[node.name] = _sig(node)
        elif isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(b) for b in node.bases)
            out[node.name] = f"class {node.name}" + (f"({bases})" if bases else "")
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out[f"{node.name}.{sub.name}"] = f"{node.name}.{_sig(sub)}"
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name) and node.value is not None:
                    out[t.id] = f"{t.id}  ({_shape(node.value)})"
    return out


def changed_interface(base_src: str | None, fix_src: str, used: set[str]) -> list[str]:
    """Entries added or changed by the fix whose last name component the tests use."""
    before = interface(base_src) if base_src else {}
    after = interface(fix_src)
    return [
        rendered for name, rendered in after.items()
        if before.get(name) != rendered and name.split(".")[-1] in used
    ]


def _show(repo: Path, commit: str, path: str) -> str | None:
    out = git(repo, "show", f"{commit}:{path}", check=False)  # "" when missing
    return out or None


def _source_files(gold_patch: str) -> list[str]:
    return sorted(set(re.findall(r"^\+\+\+ b/(.+)$", gold_patch, flags=re.M)))


def hidden_test_names(task: Task) -> list[str]:
    """f2p test ids as file::test (from JUnit classname::name)."""
    names = []
    for tid in task.fail_to_pass:
        cls, _, name = tid.partition("::")
        parts = cls.split(".")
        # classname is dotted module path, possibly ending in a test class
        mod = [p for p in parts if not p[:1].isupper()]
        klass = [p for p in parts if p[:1].isupper()]
        names.append("/".join(mod) + ".py::" + "::".join([*klass, name]))
    return names


def build_hints(task: Task, repo: Path, profile: LanguageProfile, max_tests: int = 40) -> dict[str, list[str]]:
    tests = hidden_test_names(task)
    used: set[str] = set()
    for tf in task.test_files:
        text = _show(repo, task.fix_commit, tf) or ""
        used |= set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text))
    entries: list[str] = []
    if profile.name == "python":
        for path in _source_files(task.gold_patch):
            if not path.endswith(".py") or profile.is_test_file(path):
                continue
            fix_src = _show(repo, task.fix_commit, path)
            if fix_src is None:
                continue
            mod = _module_name(path)
            for e in changed_interface(_show(repo, task.base_commit, path), fix_src, used):
                entries.append(f"{mod}: {e}")
    extra = len(tests) - max_tests
    tests = tests[:max_tests] + ([f"... and {extra} more"] if extra > 0 else [])
    return {"tests": tests, "interface": entries}


def render_hints_prompt(task: Task, workspace: Path, hints: dict[str, list[str]]) -> str:
    tests = "\n".join(f"- {t}" for t in hints["tests"]) or "- (none listed)"
    iface = ""
    if hints["interface"]:
        iface = "\nNames in the code those tests use (new or changed by the change):\n" + "\n".join(
            f"- {e}" for e in hints["interface"]
        ) + "\n"
    return HINTS_PROMPT.format(workspace=workspace, statement=clean_statement(task.statement), tests=tests, interface=iface)
