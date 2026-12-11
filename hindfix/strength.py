"""Test strength: how many deliberately broken versions of the real fix do a
valid task's fail_to_pass tests reject?

Variants are built from the fix's source files (non-test files with a source
extension), on the fix-commit tree with the fix-commit tests:
  partial   the fix minus one of its hunks (only when it has two or more)
  compare   one comparison flipped on a line the fix added or changed
            (< <=, > >=, == !=, === !==; the operator needs spaces around it)
  boolop    and/or swapped (Python), &&/|| swapped (JavaScript)
  boolconst True/False (Python) or true/false (JavaScript) swapped
  int       an integer constant changed by 1
  delete    a changed line removed (`pass` in its place for Python)
Text in string literals and comments is not mutated. A variant identical to
the fix, to the pre-fix code, or to an earlier variant is skipped. The
variants are picked round-robin over the kinds, each kind in an order seeded
by the task id and `seed`, so a run is reproducible.

Each variant gets a fresh workspace, an install and one test run, like a side
of validation. It is caught when any fail_to_pass test does not pass; an
install failure, a timeout or a run with no test results also counts as
caught, with that reason recorded. The unmodified fix runs first as a control:
if its tests no longer pass, nothing is scored.
"""
from __future__ import annotations

import difflib
import io
import random
import re
import subprocess
import tokenize
from dataclasses import dataclass
from pathlib import Path

from . import models
from .evaluate import runnable_test_files
from .models import STATUS_VALID, Config, LanguageProfile, RepoConfig, Task
from .sandbox import Sandbox, default_sandbox, export_tree, init_single_commit, write_files
from .validate import PASSED, Log, SideFailed, install, run_tests, warn_if_local

DEFAULT_MAX_VARIANTS = 10
KINDS = ("partial", "compare", "int", "boolop", "boolconst", "delete")

# reason a variant was caught (or not)
CAUGHT_TESTS = "tests_failed"
CAUGHT_INSTALL = "install_failed"
CAUGHT_INSTALL_TIMEOUT = "install_timeout"
CAUGHT_TEST_TIMEOUT = "test_timeout"
CAUGHT_NO_RESULTS = "no_test_results"
MISSED = "tests_passed"
HARNESS_ERROR = "harness_error"  # not counted either way


class UnknownTask(ValueError):
    pass


# ---------------------------------------------------------------- variants


@dataclass
class Variant:
    kind: str
    desc: str
    files: dict[str, str | None]  # every mutable source file -> content (None = absent)


@dataclass
class SourceFile:
    path: str
    base: str | None  # None = absent before the fix
    fix: str | None  # None = deleted by the fix

    @property
    def base_lines(self) -> list[str]:
        return (self.base or "").splitlines(keepends=True)

    @property
    def fix_lines(self) -> list[str]:
        return (self.fix or "").splitlines(keepends=True)

    def hunks(self) -> list[tuple[int, int, int, int]]:
        """(i1, i2, j1, j2) of each changed block: base[i1:i2] became fix[j1:j2]."""
        sm = difflib.SequenceMatcher(None, self.base_lines, self.fix_lines, autojunk=False)
        return [(i1, i2, j1, j2) for tag, i1, i2, j1, j2 in sm.get_opcodes() if tag != "equal"]


def _show(repo: Path, commit: str, path: str) -> bytes | None:
    r = subprocess.run(["git", "-C", str(repo), "show", f"{commit}:{path}"], capture_output=True, timeout=120)
    return r.stdout if r.returncode == 0 else None


def source_files(task: Task, repo: Path, profile: LanguageProfile) -> list[SourceFile]:
    """The fix's text source files, before and after."""
    names = models.git(repo, "diff", "--name-only", "-z", "--no-renames", task.base_commit, task.fix_commit)
    out = []
    for path in sorted(n for n in names.split("\0") if n):
        if not profile.is_source_file(path):
            continue
        try:
            base, fix = (
                None if (b := _show(repo, c, path)) is None else b.decode("utf-8")
                for c in (task.base_commit, task.fix_commit)
            )
        except UnicodeDecodeError:
            continue
        out.append(SourceFile(path, base, fix))
    return out


_PY_STRING = re.compile(r"\"(?:\\.|[^\"\\])*\"?|'(?:\\.|[^'\\])*'?")
_JS_STRING = re.compile(r"\"(?:\\.|[^\"\\])*\"?|'(?:\\.|[^'\\])*'?|`(?:\\.|[^`\\])*`?")


def _code_mask(line: str, profile: LanguageProfile) -> list[bool]:
    """True for each character that is code, not a string literal or comment."""
    js = profile.name == "javascript"
    strings = _JS_STRING if js else _PY_STRING
    comment = "//" if js else "#"
    mask = [True] * len(line)
    i = 0
    while i < len(line):
        if line.startswith(comment, i):
            mask[i:] = [False] * (len(line) - i)
            break
        m = strings.match(line, i) if line[i] in "\"'`" else None
        if m and (js or line[i] != "`"):
            mask[m.start():m.end()] = [False] * (m.end() - m.start())
            i = m.end()
        else:
            i += 1
    return mask


def _block_text_lines(lines: list[str], profile: LanguageProfile) -> set[int]:
    """Lines in or bounding a multi-line string or comment (docstrings, /* */)."""
    out: set[int] = set()
    if profile.name != "javascript":
        # tokenize knows where strings really start and end ('"""' inside a
        # normal string or a comment does not open one)
        try:
            for tok in tokenize.generate_tokens(io.StringIO("".join(lines)).readline):
                if tok.type == tokenize.STRING and tok.end[0] > tok.start[0]:
                    out.update(range(tok.start[0] - 1, tok.end[0]))
        except (tokenize.TokenError, SyntaxError):
            pass  # unparsable source: mutate it all, the tests will tell
        return out
    inside = False
    for n, line in enumerate(lines):
        opens, closes = line.count("/*"), line.count("*/")
        if inside or opens:
            out.add(n)
        if opens > closes:
            inside = True
        elif closes > opens:
            inside = False
    return out


_COMPARE = re.compile(r"(?<=\s)(===|!==|==|!=|<=|>=|<|>)(?=\s)")
_FLIP = {"<": "<=", "<=": "<", ">": ">=", ">=": ">", "==": "!=", "!=": "==", "===": "!==", "!==": "==="}
_INT = re.compile(r"(?<![\w.])\d+(?![\w.])")


def _swaps(profile: LanguageProfile) -> dict[str, tuple[re.Pattern, dict[str, str]]]:
    if profile.name == "javascript":
        return {
            "boolop": (re.compile(r"&&|\|\|"), {"&&": "||", "||": "&&"}),
            "boolconst": (re.compile(r"\b(?:true|false)\b"), {"true": "false", "false": "true"}),
        }
    return {
        "boolop": (re.compile(r"\b(?:and|or)\b"), {"and": "or", "or": "and"}),
        "boolconst": (re.compile(r"\b(?:True|False)\b"), {"True": "False", "False": "True"}),
    }


def line_mutations(line: str, profile: LanguageProfile) -> list[tuple[str, str, str]]:
    """(kind, new line, what changed) for each single-token mutation of `line`."""
    mask = _code_mask(line, profile)
    out = []

    def each(kind: str, pattern: re.Pattern, replace) -> None:  # noqa: ANN001
        for m in pattern.finditer(line):
            if not mask[m.start()]:
                continue
            for new in replace(m.group()):
                out.append((kind, line[:m.start()] + new + line[m.end():], f"`{m.group()}` -> `{new}`"))

    each("compare", _COMPARE, lambda op: [_FLIP[op]])
    each("int", _INT, lambda n: [str(int(n) + 1)] + ([str(int(n) - 1)] if int(n) > 0 else []))
    for kind, (pattern, table) in _swaps(profile).items():
        each(kind, pattern, lambda tok, table=table: [table[tok]])
    return out


_CONTINUES = (",", "(", "[", "{", "\\")


def _deletion(lines: list[str], n: int, profile: LanguageProfile) -> str | None:
    """Line n's replacement when deleting it, or None when deleting it would
    only make a syntax error (block openers, bracket continuations)."""
    s = lines[n].strip()
    if s.endswith((":", "{", "[", "(", ",", "\\")) or s[:1] in (")", "]", "}", "."):
        return None
    prev = next((lines[k].strip() for k in range(n - 1, -1, -1) if lines[k].strip()), "")
    if prev.endswith(_CONTINUES if profile.name != "javascript" else (",", "(", "[")):
        return None
    if profile.name == "javascript":
        return ""
    indent = lines[n][: len(lines[n]) - len(lines[n].lstrip())]
    ending = lines[n][len(lines[n].rstrip("\r\n")):] or "\n"
    return f"{indent}pass{ending}"


def _assemble(files: list[SourceFile], override: dict[str, list[str] | None]) -> dict[str, str | None]:
    out = {}
    for f in files:
        if f.path in override:
            lines = override[f.path]
            out[f.path] = None if lines is None else "".join(lines)
        else:
            out[f.path] = f.fix
    return out


def all_variants(files: list[SourceFile], profile: LanguageProfile) -> list[Variant]:
    """Every distinct variant, in generation order (partial fixes first)."""
    found: list[Variant] = []
    hunks = [(f, h) for f in files for h in f.hunks()]
    if len(hunks) >= 2:
        for k, (f, (i1, i2, j1, j2)) in enumerate(hunks, 1):
            base, fix = f.base_lines, f.fix_lines
            lines = fix[:j1] + base[i1:i2] + fix[j2:]
            absent = f.base is None and not lines
            found.append(Variant("partial", f"partial fix: hunk {k}/{len(hunks)} ({f.path}:{j1 + 1}) left out",
                                 _assemble(files, {f.path: None if absent else lines})))
    for f in files:
        lines = f.fix_lines
        skip = _block_text_lines(lines, profile)
        changed = sorted({n for _, _, j1, j2 in f.hunks() for n in range(j1, j2)})
        for n in changed:
            s = lines[n].strip()
            if n in skip or not s or s.startswith(("#", "//", "*", "/*")):
                continue
            for kind, new, what in line_mutations(lines[n], profile):
                found.append(Variant(kind, f"{f.path}:{n + 1} {what}",
                                     _assemble(files, {f.path: lines[:n] + [new] + lines[n + 1:]})))
            repl = _deletion(lines, n, profile)
            if repl is not None:
                found.append(Variant("delete", f"{f.path}:{n + 1} deleted: {s[:60]}",
                                     _assemble(files, {f.path: lines[:n] + ([repl] if repl else []) + lines[n + 1:]})))
    fix = _assemble(files, {})
    base = {f.path: f.base for f in files}
    seen = {tuple(sorted(fix.items())), tuple(sorted(base.items()))}
    out = []
    for v in found:
        key = tuple(sorted(v.files.items()))
        if key not in seen:
            seen.add(key)
            out.append(v)
    return out


def pick_variants(variants: list[Variant], task_id: str, max_variants: int, seed: int = 0) -> list[Variant]:
    """Up to max_variants, round-robin over KINDS; each kind's order is seeded."""
    queues = []
    for kind in KINDS:
        q = [v for v in variants if v.kind == kind]
        random.Random(f"{seed}:{task_id}:{kind}").shuffle(q)
        queues.append(q)
    picked: list[Variant] = []
    while len(picked) < max_variants and any(queues):
        for q in queues:
            if q and len(picked) < max_variants:
                picked.append(q.pop(0))
    return picked


def make_variants(task: Task, repo: Path, profile: LanguageProfile, max_variants: int = DEFAULT_MAX_VARIANTS,
                  seed: int = 0) -> list[Variant]:
    return pick_variants(all_variants(source_files(task, repo, profile), profile), task.task_id, max_variants, seed)


# ---------------------------------------------------------------- running


def run_variant(sb: Sandbox, repo: Path, task: Task, cfg: RepoConfig, files: list[str],
                variant: Variant | None, log: Log) -> tuple[bool, str]:
    """(caught, reason) for one variant; None runs the unmodified fix."""
    with sb.workspace(trusted=True) as ws:  # the repo's own code, edited by hindfix
        export_tree(repo, task.fix_commit, ws.workspace)
        if variant is not None:
            write_files(ws.workspace, {p: None if c is None else c.encode() for p, c in variant.files.items()})
        init_single_commit(ws.workspace)
        try:
            env = install(sb, ws, cfg, log)
        except SideFailed as e:
            return True, CAUGHT_INSTALL_TIMEOUT if e.reason == models.REJECT_TIMEOUT else CAUGHT_INSTALL
        try:
            outcomes = run_tests(sb, ws, env, cfg, files, log, "test")
        except SideFailed:
            return True, CAUGHT_TEST_TIMEOUT
    if not outcomes:
        return True, CAUGHT_NO_RESULTS
    if any(outcomes.get(t) != PASSED for t in task.fail_to_pass):
        return True, CAUGHT_TESTS
    return False, MISSED


def measure_task(task: Task, repo: Path, cfg: RepoConfig, sb: Sandbox | None = None,
                 max_variants: int = DEFAULT_MAX_VARIANTS, seed: int = 0) -> Task:
    """Set task.test_strength and save the task."""
    sb = sb or default_sandbox()
    log_dir = models.validation_logs_dir() / task.task_id / "strength"
    strength: dict = {"caught": 0, "total": 0, "missed": [], "variants": [], "max_variants": max_variants,
                      "seed": seed}
    try:
        variants = make_variants(task, repo, cfg.profile, max_variants, seed)
        files = runnable_test_files(task, repo, cfg)
        if variants:
            caught, reason = run_variant(sb, repo, task, cfg, files, None, Log(log_dir, "control"))
            if caught:
                strength["error"] = f"the real fix does not pass its fail_to_pass tests ({reason})"
                variants = []
        for n, v in enumerate(variants, 1):
            entry = {"kind": v.kind, "desc": v.desc}
            try:
                caught, reason = run_variant(sb, repo, task, cfg, files, v, Log(log_dir, f"v{n:02d}"))
            except Exception as e:  # noqa: BLE001 - one odd variant must not stop the rest
                entry.update(caught=None, reason=f"{HARNESS_ERROR}: {type(e).__name__}: {e}")
            else:
                entry.update(caught=caught, reason=reason)
                strength["total"] += 1
                if caught:
                    strength["caught"] += 1
                else:
                    strength["missed"].append(v.desc)
            strength["variants"].append(entry)
    except Exception as e:  # noqa: BLE001
        strength["error"] = f"{HARNESS_ERROR}: {type(e).__name__}: {e}"
    task.test_strength = strength
    task.save()
    return task


def measure_tasks(limit: int | None = None, task_ids: list[str] | None = None, max_variants: int = DEFAULT_MAX_VARIANTS,
                  seed: int = 0, redo: bool = False, config: Config | None = None,
                  sb: Sandbox | None = None) -> list[Task]:
    """Measure valid tasks, newest first. Without task_ids or redo, tasks that
    already have a score are skipped; `limit` caps how many are measured."""
    cfg = config or models.load_config()
    repo = Path(models.RepoMeta.load().path)
    tasks = models.load_tasks(STATUS_VALID)
    if task_ids:
        wanted = set(task_ids)
        tasks = [t for t in tasks if t.task_id in wanted]
        missing = wanted - {t.task_id for t in tasks}
        if missing:
            raise UnknownTask(f"not valid tasks: {', '.join(sorted(missing))}")
    elif not redo:
        tasks = [t for t in tasks if t.test_strength is None]
    if limit is not None:
        tasks = tasks[:limit]
    sb = sb or default_sandbox(cfg)
    if tasks:
        warn_if_local(sb)
    for task in tasks:
        measure_task(task, repo, cfg.repo, sb, max_variants, seed)
        print(f"  {task.task_id}: {format_strength(task.test_strength)}", flush=True)
    return tasks


def format_strength(s: dict | None) -> str:
    if not s:
        return "not measured"
    if s.get("error"):
        return f"error: {s['error']}"
    text = f"{s['caught']}/{s['total']} variants caught"
    return text + (f"; missed: {'; '.join(s['missed'])}" if s["missed"] else "")
