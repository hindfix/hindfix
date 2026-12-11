"""describe: give valid tasks a bug report that describes the symptom, not the fix.

A task's `statement` is the fix commit's message, which often says what to
change ("write ESC as \\u001b instead of \\e"). For each valid task this stage
sets `prompt_statement`, the text agents see, from:

  issue+rewrite  the GitHub issue the commit links ("Fixes #12"; or "(#34)"
                 when #34 is a PR whose body links an issue), rewritten by an
                 AI to keep the reproduction, actual vs expected behaviour and
                 versions, and drop any cause, internal names or fix. Issue
                 reporters often name the cause or the fix themselves.
  rewrite        no usable issue: an AI rewrite of the commit as a
                 symptoms-only bug report.
  issue          the raw issue text (title and body, patches stripped); only
                 with --no-rewrite, an explicit opt-in: it can leak the fix.
  commit         nothing usable, or the rewrite failed: the commit message.

The rewrite is the [describe] cmd in hindfix.toml (Claude Code headless with no
tools by default). It also rates how much the commit message (`commit_hint`)
and the issue (`issue_hint`) give the fix away: none / some / solution.

Runs on the host, never in an agent's sandbox. Any failure (no network, rate
limit, rewrite error, unparseable output) falls back to the commit message.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .models import (
    STATUS_VALID,
    Config,
    RepoMeta,
    Task,
    clean_statement,
    git,
    load_config,
    load_tasks,
)

SOURCE_ISSUE = "issue"  # raw issue text: only with --no-rewrite
SOURCE_ISSUE_REWRITE = "issue+rewrite"
SOURCE_REWRITE = "rewrite"
SOURCE_COMMIT = "commit"
HINT_LEVELS = ("none", "some", "solution")

MAX_ISSUE_CHARS = 4000
MAX_DIFF_CHARS = 12000
MAX_LOOKUPS = 4  # issue/PR numbers tried per task
GITHUB_TIMEOUT_S = 20

# ---------------------------------------------------------------- references


_CLOSING = r"(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\s*:?\s+"
CLOSING_RE = re.compile(_CLOSING + r"#(\d+)\b", re.IGNORECASE)
PAREN_RE = re.compile(r"\(#(\d+)\)")


def closing_refs(text: str, owner: str = "", repo: str = "") -> list[int]:
    """Issue numbers named by "Fixes #N" / "Closes #N" / "Resolves #N" (and the
    same with a full issue URL of this repo), in order, without duplicates."""
    found = [(m.start(), int(m.group(1))) for m in CLOSING_RE.finditer(text or "")]
    if owner and repo:
        url = re.compile(_CLOSING + rf"https://github\.com/{re.escape(owner)}/{re.escape(repo)}/issues/(\d+)\b",
                         re.IGNORECASE)
        found += [(m.start(), int(m.group(1))) for m in url.finditer(text or "")]
    return _unique(n for _, n in sorted(found))


def issue_refs(message: str, owner: str = "", repo: str = "") -> list[int]:
    """Numbers worth looking up for a commit: closing references first, then
    bare "(#N)", which is usually the squash-merged PR."""
    return _unique([*closing_refs(message, owner, repo), *(int(n) for n in PAREN_RE.findall(message or ""))])


def _unique(nums) -> list[int]:
    out: list[int] = []
    for n in nums:
        if n not in out:
            out.append(n)
    return out


GITHUB_REMOTE_RE = re.compile(
    r"^(?:https?://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/|git://github\.com/)"
    r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


def parse_github_remote(url: str) -> tuple[str, str] | None:
    m = GITHUB_REMOTE_RE.match((url or "").strip())
    return (m.group(1), m.group(2)) if m else None


def github_repo(path: Path | str) -> tuple[str, str] | None:
    """(owner, repo) from the checkout's origin remote; None when not GitHub."""
    try:
        url = git(path, "remote", "get-url", "origin", check=False, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_github_remote(url)


# ---------------------------------------------------------------- GitHub fetch


class GitHubUnavailable(Exception):
    """Rate limited or unreachable: stop asking GitHub for the rest of this run."""


_gh_ok: bool | None = None


def _gh_ready() -> bool:
    """gh is installed and logged in. Output is discarded (never printed)."""
    global _gh_ok
    if _gh_ok is None:
        _gh_ok = False
        if shutil.which("gh"):
            try:
                _gh_ok = subprocess.run(["gh", "auth", "status"], capture_output=True, timeout=GITHUB_TIMEOUT_S,
                                        stdin=subprocess.DEVNULL).returncode == 0
            except (OSError, subprocess.SubprocessError):
                _gh_ok = False
    return _gh_ok


def fetch_issue(owner: str, repo: str, number: int) -> dict[str, Any] | None:
    """GET /repos/{owner}/{repo}/issues/{number}: the JSON, or None when it
    doesn't exist or can't be read. Raises GitHubUnavailable on rate limits and
    network failures. Uses `gh api` when gh is logged in, else anonymous HTTPS."""
    endpoint = f"repos/{owner}/{repo}/issues/{number}"
    if _gh_ready():
        try:
            p = subprocess.run(["gh", "api", endpoint], capture_output=True, text=True, errors="replace",
                               timeout=GITHUB_TIMEOUT_S, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as e:
            raise GitHubUnavailable("gh api timed out") from e
        except OSError:
            p = None
        if p is not None:
            if p.returncode == 0:
                try:
                    data = json.loads(p.stdout)
                except ValueError:
                    return None
                return data if isinstance(data, dict) else None
            if "rate limit" in p.stderr.lower():
                raise GitHubUnavailable("GitHub rate limit reached")
            if re.search(r"HTTP 4\d\d", p.stderr):  # 404 missing, 410 deleted, 403 private, ...
                return None
            raise GitHubUnavailable(f"gh api failed: {p.stderr.strip()[:200]}")
    req = urllib.request.Request(
        f"https://api.github.com/{endpoint}",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "hindfix",
                 "X-GitHub-Api-Version": "2022-11-28"},
    )
    try:
        with urllib.request.urlopen(req, timeout=GITHUB_TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            return data if isinstance(data, dict) else None
    except urllib.error.HTTPError as e:
        if e.code == 429 or (e.code == 403 and e.headers.get("X-RateLimit-Remaining") == "0"):
            raise GitHubUnavailable("GitHub rate limit reached (unauthenticated: 60 requests an hour; "
                                    "log in with `gh auth login` for more)") from e
        return None  # 404, 410 (deleted), 403 (private), ...
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise GitHubUnavailable(f"GitHub unreachable: {e}") from e


# ---------------------------------------------------------------- issue text

FENCE_RE = re.compile(r"^(```+|~~~+)[ \t]*([^\n]*)\n(.*?)^\1[ \t]*$", re.MULTILINE | re.DOTALL)
DIFF_LINE_RE = re.compile(r"^(diff --git |@@ .* @@|--- a/|\+\+\+ b/|index [0-9a-f]{7,}\.\.)", re.MULTILINE)
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def _looks_like_patch(lang: str, code: str) -> bool:
    if lang.strip().lower().split(" ")[0] in ("diff", "patch", "udiff"):
        return True
    if DIFF_LINE_RE.search(code):
        return True
    lines = [ln for ln in code.splitlines() if ln.strip()]
    changed = [ln for ln in lines if ln[:1] in "+-" and not ln.startswith(("---", "+++"))]
    return len(lines) >= 3 and len(changed) * 2 > len(lines)


def strip_patches(body: str) -> str:
    """Remove fenced code blocks that look like diffs or patches, and HTML
    comments (issue-template boilerplate). Other code blocks (reproductions,
    tracebacks) stay."""
    body = HTML_COMMENT_RE.sub("", body or "")
    body = FENCE_RE.sub(lambda m: "[patch removed]" if _looks_like_patch(m.group(2), m.group(3)) else m.group(0), body)
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def cap(text: str, limit: int = MAX_ISSUE_CHARS) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n[... truncated]"


def issue_text(issue: dict[str, Any]) -> str:
    title = str(issue.get("title") or "").strip()
    body = strip_patches(str(issue.get("body") or ""))
    return cap(f"{title}\n\n{body}" if body else title)


MIN_ISSUE_CHARS = 20


@dataclass
class LinkedIssue:
    number: int
    text: str
    via_pr: int | None = None  # the PR whose body linked it


class GitHub:
    """Issue lookups for one repo, cached; stops after the first rate limit."""

    def __init__(self, owner: str, repo: str):
        self.owner, self.repo = owner, repo
        self.cache: dict[int, dict[str, Any] | None] = {}
        self.down: str | None = None  # why GitHub was given up on

    def get(self, number: int) -> dict[str, Any] | None:
        if number in self.cache:
            return self.cache[number]
        if self.down:
            return None
        try:
            data = fetch_issue(self.owner, self.repo, number)
        except GitHubUnavailable as e:
            self.down = str(e)
            return None
        self.cache[number] = data
        return data

    def find(self, message: str) -> LinkedIssue | None:
        """The first usable issue the commit message links, directly or through a PR."""
        tried = 0
        for n in issue_refs(message, self.owner, self.repo):
            if tried >= MAX_LOOKUPS:
                break
            tried += 1
            data = self.get(n)
            if not data:
                continue
            if "pull_request" in data:
                # a PR body explains the change, not the bug: follow its links instead
                for m in closing_refs(str(data.get("body") or ""), self.owner, self.repo):
                    if m == n or tried >= MAX_LOOKUPS:
                        continue
                    tried += 1
                    issue = self.get(m)
                    if issue and "pull_request" not in issue:
                        text = issue_text(issue)
                        if len(text) >= MIN_ISSUE_CHARS:
                            return LinkedIssue(m, text, via_pr=n)
                continue
            text = issue_text(data)
            if len(text) >= MIN_ISSUE_CHARS:
                return LinkedIssue(n, text)
        return None


# ---------------------------------------------------------------- AI rewrite

REWRITE_PROMPT = """You are helping build a benchmark of real bugs for coding agents. Below is a
bug fix from the {repo} project: {inputs}.

Write the bug report a user could have filed BEFORE the fix existed.
- Describe only the symptom: what the user did, what happened, and what they
  expected instead.
{issue_rules}- Add a minimal reproduction (a few lines using the public API, with the actual
  and expected result) only if it is obvious from the material below.
  Do not invent output you are not sure of.
- Do NOT mention the cause, how to fix it, the files or internal
  functions/classes/variables the fix changes, patches, or the tests. Public
  API names a user would call are fine.
- At most about {words} words, plain text, no headings.

Rate how much each ORIGINAL text below gives the fix away:
- "none": it describes the symptom only, or is vague
- "some": it points at the cause or the code to change, without spelling out the change
- "solution": it says what change to make

Reply with only this JSON object and nothing else:
{{{json_shape}}}
{issue_section}
=== commit message
{message}

=== source change
{diff}

=== tests that failed before the fix
{tests}
"""

ISSUE_RULES = """- Base the report on the issue below: keep its reproduction, its actual vs
  expected behaviour and the versions it names. Drop everything in it about the
  cause, file/function/class names inside the library, patches, and fix
  suggestions.
"""
HINT_ENUM = '"none" | "some" | "solution"'


def rewrite_prompt(task: Task, issue: str | None = None) -> str:
    """The rewriter's prompt; with `issue`, the linked issue's text is the base
    of the report and its own hint level is rated too."""
    if issue:
        inputs = ("the GitHub issue it fixes, its commit message, its source change, and the "
                  "names of the tests that failed before the fix and pass after it")
        shape = f'"report": "<the bug report>", "commit_hint": {HINT_ENUM}, "issue_hint": {HINT_ENUM}'
        section = f"\n=== issue\n{issue}\n"
    else:
        inputs = ("its commit message, its source change, and the names of the tests that failed "
                  "before the fix and pass after it")
        shape = f'"report": "<the bug report>", "commit_hint": {HINT_ENUM}'
        section = ""
    return REWRITE_PROMPT.format(
        repo=task.repo,
        inputs=inputs,
        issue_rules=ISSUE_RULES if issue else "",
        words=250 if issue else 150,
        json_shape=shape,
        issue_section=section,
        message=clean_statement(task.statement),
        diff=cap(task.gold_patch or "(not available)", MAX_DIFF_CHARS),
        tests="\n".join(f"- {t}" for t in task.fail_to_pass) or "- (not recorded)",
    )


class RewriteError(Exception):
    pass


def run_rewriter(cmd: str, prompt: str, timeout_s: float) -> str:
    """Run the rewrite command with the prompt on stdin, in an empty temp dir.
    Returns stdout; raises RewriteError on failure or timeout."""
    with tempfile.TemporaryDirectory(prefix="hindfix-describe-") as tmp:
        try:
            proc = subprocess.Popen(cmd, shell=True, cwd=tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True)
        except OSError as e:
            raise RewriteError(f"could not start: {e}") from e
        try:
            out, err = proc.communicate(prompt, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.communicate()
            raise RewriteError(f"timed out after {timeout_s:.0f}s") from None
    if proc.returncode != 0:
        detail = (err or out).strip().splitlines()
        raise RewriteError(f"exited {proc.returncode}" + (f": {detail[-1][:200]}" if detail else ""))
    return out


@dataclass
class Rewrite:
    report: str
    commit_hint: str | None = None  # none | some | solution, None if missing or unknown
    issue_hint: str | None = None  # the same rating for the issue text, when one was given


def _hint(value: Any) -> str | None:
    value = value.strip().lower() if isinstance(value, str) else None
    return value if value in HINT_LEVELS else None


def parse_rewrite(output: str) -> Rewrite:
    """The rewriter's reply. Accepts the JSON object alone, in a ``` fence, or
    surrounded by text; also unwraps a `claude -p --output-format json`
    envelope. Unknown or missing hint ratings become None. Raises ValueError
    when there is no usable report."""
    obj = _find_json_object(output)
    if obj is None:
        raise ValueError("no JSON object in the output")
    if "report" not in obj and isinstance(obj.get("result"), str):  # claude json envelope
        obj = _find_json_object(obj["result"])
        if obj is None:
            raise ValueError("no JSON object in the result")
    report = obj.get("report")
    if not isinstance(report, str) or not report.strip():
        raise ValueError('no "report" text in the JSON')
    return Rewrite(cap(report, MAX_ISSUE_CHARS), _hint(obj.get("commit_hint", obj.get("hint"))),
                   _hint(obj.get("issue_hint")))


def _find_json_object(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    candidates = [text]
    fence = re.search(r"```(?:json)?\s*\n(.*?)```", text, re.DOTALL)
    if fence:
        candidates.append(fence.group(1))
    if "{" in text and "}" in text:
        candidates.append(text[text.index("{"): text.rindex("}") + 1])
    for c in candidates:
        try:
            obj = json.loads(c)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


# ---------------------------------------------------------------- stage


@dataclass
class Outcome:
    task_id: str
    action: str  # issue+rewrite | rewrite | issue | commit | skipped
    detail: str = ""


def _needs_description(t: Task) -> bool:
    return not (t.prompt_statement or "").strip()


def describe_tasks(
    limit: int | None = None,
    task_ids: list[str] | None = None,
    issues: bool = True,
    rewrite: bool = True,
    force: bool = False,
    config: Config | None = None,
    log: Callable[[str], None] = print,
) -> list[Outcome]:
    """Describe valid tasks (newest first; the first `limit`, the same ones
    `run --limit` picks, or exactly `task_ids`). A task that already has a
    prompt_statement is skipped unless force. A new description replaces an
    old one only when it was obtained: failures never erase it."""
    config = config or load_config()
    valid = load_tasks(STATUS_VALID)
    if task_ids:
        unknown = set(task_ids) - {t.task_id for t in valid}
        if unknown:
            raise ValueError(f"not valid task ids: {', '.join(sorted(unknown))}")
        tasks = [t for t in valid if t.task_id in set(task_ids)]
    else:
        tasks = valid[:limit] if limit is not None else valid

    gh: GitHub | None = None
    if issues:
        try:
            path = RepoMeta.load().path
        except (FileNotFoundError, TypeError, ValueError):
            path = None
        ref = github_repo(path) if path else None
        if ref:
            gh = GitHub(*ref)
        else:
            log("issues: the repo's origin is not on GitHub; skipping issue lookups")
    warned_down = False

    outcomes: list[Outcome] = []
    for t in tasks:
        if not force and not _needs_description(t):
            outcomes.append(Outcome(t.task_id, "skipped", f"already described ({t.statement_source})"))
            continue
        linked = gh.find(t.statement) if gh else None
        if gh and gh.down and not warned_down:
            log(f"warning: {gh.down}; no more issue lookups this run")
            warned_down = True
        ref = f"{gh.owner}/{gh.repo}#{linked.number}" if gh and linked else None
        found = f"issue #{linked.number}" + (f" via PR #{linked.via_pr}" if linked.via_pr else "") if linked else ""
        if not rewrite:
            if linked:  # explicit opt-in (--no-rewrite): the raw issue text, which can leak the fix
                _set(t, linked.text, SOURCE_ISSUE, ref, None, None)
                outcomes.append(Outcome(t.task_id, SOURCE_ISSUE, found))
                log(f"{t.task_id}: {found}, raw text (not rewritten)")
            else:
                outcomes.append(Outcome(t.task_id, SOURCE_COMMIT, "no linked issue"))
                log(f"{t.task_id}: no linked issue; keeps the commit message")
            continue
        try:
            rw = parse_rewrite(run_rewriter(config.describe.cmd, rewrite_prompt(t, linked.text if linked else None),
                                            config.describe.timeout_s))
        except (RewriteError, ValueError) as e:
            what = f"rewrite of {found}" if linked else "rewrite"
            outcomes.append(Outcome(t.task_id, SOURCE_COMMIT, f"{what} failed: {e}"))
            log(f"warning: {t.task_id}: {what} failed ({e}); keeps the commit message")
            continue
        hints = f"commit gives away: {rw.commit_hint or 'unrated'}"
        if linked:
            hints += f", issue gives away: {rw.issue_hint or 'unrated'}"
            _set(t, rw.report, SOURCE_ISSUE_REWRITE, ref, rw.commit_hint, rw.issue_hint)
            outcomes.append(Outcome(t.task_id, SOURCE_ISSUE_REWRITE, f"{found} rewritten; {hints}"))
            log(f"{t.task_id}: {found}, rewritten ({hints})")
        else:
            _set(t, rw.report, SOURCE_REWRITE, None, rw.commit_hint, None)
            outcomes.append(Outcome(t.task_id, SOURCE_REWRITE, hints))
            log(f"{t.task_id}: no issue, commit rewritten ({hints})")
    return outcomes


def _set(t: Task, text: str, source: str, ref: str | None, commit_hint: str | None,
         issue_hint: str | None) -> None:
    t.prompt_statement, t.statement_source, t.statement_ref = text, source, ref
    t.commit_hint, t.issue_hint = commit_hint, issue_hint
    t.save()
