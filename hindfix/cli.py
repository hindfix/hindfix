"""hindfix command line: mine -> validate -> run -> report."""
from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Iterator, List, Optional

import typer

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)

SANDBOX_HELP = "Override [sandbox] backend: docker (default) or local (no sandbox)."
UNSAFE_LOCAL_HELP = ("Allow agents other than oracle/noop on the local backend, where they run unsandboxed "
                     "as you and can read the real fixes. Same as [sandbox] allow_unsafe_local = true.")
EXIT_CONTROLS = 3  # report/all: a control check failed (oracle below 100%, noop above 0%)


def _load_config():
    from . import models

    try:
        return models.load_config()
    except ValueError as e:  # e.g. a malformed cutoff: say what is wrong, no traceback
        typer.echo(f"hindfix.toml: {e}", err=True)
        raise typer.Exit(2)


def _config(sandbox: Optional[str]):
    cfg = _load_config()
    if sandbox:
        if sandbox not in ("local", "docker"):
            raise typer.BadParameter("use local or docker", param_hint="--sandbox")
        cfg.sandbox.backend = sandbox
    return cfg


@contextlib.contextmanager
def _sandbox_errors() -> Iterator[None]:
    """Docker unavailable, or an agent refused on the local backend: one line, exit 2."""
    from .evaluate import UnsafeLocalRefused
    from .sandbox import DockerUnavailable

    try:
        yield
    except (DockerUnavailable, UnsafeLocalRefused) as e:
        typer.echo(f"hindfix: {e}", err=True)
        raise typer.Exit(2) from None


def _example_config(language: str) -> str:
    """The example hindfix.toml shipped with the package, set up for `language`."""
    from importlib.resources import files

    text = files("hindfix").joinpath("templates/hindfix.example.toml").read_text()
    if language == "javascript":
        for old, new in (
            ('language = "python"', 'language = "javascript"'),
            ('python = "3.12"', '# python = "3.12"'),
            ('# node = "22"', 'node = "22"'),
            ('install = "pip install -e . && pip install pytest"',
             '# Defaults: npm ci, then jest with jest-junit. Set both for pnpm/yarn/vitest, e.g.\n'
             '# install = "pnpm install --frozen-lockfile"\n'
             '# test = "pnpm exec vitest run --reporter=junit --outputFile={junit} {files}"'),
            ('test = "python -m pytest -q -p no:cacheprovider --junitxml={junit} {files}"\n', ''),
        ):
            if old not in text:
                raise RuntimeError(f"example config changed: {old!r} not found")
            text = text.replace(old, new, 1)
    return text


@app.command()
def init(
    language: str = typer.Option("auto", help="python, javascript, or auto (javascript when package.json exists)."),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing hindfix.toml."),
) -> None:
    """Write an example hindfix.toml here: Docker sandbox, network allowlist and a `claude` agent."""
    target = Path("hindfix.toml")
    if target.exists() and not force:
        typer.echo("hindfix.toml already exists here; pass --force to overwrite it.", err=True)
        raise typer.Exit(1)
    if language == "auto":
        language = "javascript" if Path("package.json").exists() else "python"
    if language not in ("python", "javascript"):
        raise typer.BadParameter("use python, javascript or auto", param_hint="--language")
    target.write_text(_example_config(language))
    typer.echo(f"wrote hindfix.toml ({language}). Next:\n"
               "  hindfix all . --agent oracle --agent noop      # free check that the tests work\n"
               "  export ANTHROPIC_API_KEY=...                   # or CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`\n"
               "  hindfix all . --agent claude --agent oracle --agent noop")


@app.command()
def mine(
    repo: str = typer.Argument(..., help="Path or URL of a git repo."),
    max_commits: int = typer.Option(500, help="Commits to walk, newest first."),
    since: Optional[str] = typer.Option(None, help="Only commits after this date."),
    keyword_filter: bool = typer.Option(True, "--keyword-filter/--no-keyword-filter"),
) -> None:
    """Find past bug-fix commits and write candidate tasks."""
    from . import mine as mine_mod
    from . import models

    tasks = mine_mod.mine_repo(repo, max_commits=max_commits, since=since, keyword_filter=keyword_filter)
    typer.echo(f"{len(tasks)} candidate tasks written to {models.tasks_dir()}/")


@app.command()
def validate(
    limit: Optional[int] = typer.Option(None, help="Stop after this many valid tasks."),
    sandbox: Optional[str] = typer.Option(None, "--sandbox", help=SANDBOX_HELP),
) -> None:
    """Keep only tasks whose tests prove the bug existed."""
    from . import validate as validate_mod

    with _sandbox_errors():
        tasks = validate_mod.validate_tasks(limit=limit, config=_config(sandbox))
    valid = sum(t.status == "valid" for t in tasks)
    typer.echo(f"validated {len(tasks)} tasks: {valid} valid, {len(tasks) - valid} rejected")


@app.command()
def describe(
    limit: Optional[int] = typer.Option(None, help="Only the first N valid tasks (newest first, as `run` picks them)."),
    task: Optional[List[str]] = typer.Option(None, "--task", help="Only these task ids (repeatable); overrides --limit."),
    no_issues: bool = typer.Option(False, "--no-issues", help="Don't look up linked GitHub issues."),
    no_rewrite: bool = typer.Option(
        False, "--no-rewrite",
        help="Don't run the AI rewrite (the describe cmd in hindfix.toml): use raw issue text where there is an "
             "issue, else keep the commit message. Raw issue text can leak the fix: reporters often name the "
             "cause or the exact change."),
    force: bool = typer.Option(False, "--force", help="Redo tasks that already have a description."),
) -> None:
    """Replace commit messages with symptom-only bug reports, rewritten by an AI from the linked issue or the commit."""
    from . import describe as describe_mod

    if no_issues and no_rewrite:
        raise typer.BadParameter("--no-issues and --no-rewrite together leave nothing to do")
    try:
        outcomes = describe_mod.describe_tasks(limit=limit, task_ids=task or None, issues=not no_issues,
                                               rewrite=not no_rewrite, force=force, config=_load_config(),
                                               log=typer.echo)
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2)
    counts = {k: sum(o.action == k for o in outcomes)
              for k in ("issue+rewrite", "rewrite", "issue", "commit", "skipped")}
    typer.echo(f"described {len(outcomes)} tasks: {counts['issue+rewrite']} rewritten from issues, "
               f"{counts['rewrite']} rewritten from commits, {counts['issue']} raw issue text, "
               f"{counts['commit']} keep the commit message, {counts['skipped']} already done")


@app.command()
def strength(
    limit: Optional[int] = typer.Option(None, help="Measure at most this many tasks."),
    task: Optional[List[str]] = typer.Option(None, "--task", help="Only these task ids (repeatable); always re-measured."),
    max_variants: int = typer.Option(10, "--max-variants", min=1, help="Broken variants of the fix to try per task."),
    seed: int = typer.Option(0, help="Seed for which variants are picked."),
    redo: bool = typer.Option(False, "--redo", help="Re-measure tasks that already have a score."),
    sandbox: Optional[str] = typer.Option(None, "--sandbox", help=SANDBOX_HELP),
) -> None:
    """Score how many broken versions of each valid task's fix its tests reject."""
    from . import strength as strength_mod

    try:
        with _sandbox_errors():
            tasks = strength_mod.measure_tasks(limit=limit, task_ids=task or None, max_variants=max_variants,
                                               seed=seed, redo=redo, config=_config(sandbox))
    except strength_mod.UnknownTask as e:
        raise typer.BadParameter(str(e), param_hint="--task") from None
    typer.echo(f"measured {len(tasks)} tasks")


@app.command()
def run(
    agent: List[str] = typer.Option(..., "--agent", help="Agent name (repeatable)."),
    limit: int = typer.Option(10, help="Number of valid tasks to run."),
    task: Optional[List[str]] = typer.Option(None, "--task", help="Only these task ids (repeatable); overrides --limit."),
    hints: bool = typer.Option(False, "--hints", help="Also list the hidden tests and the code names they use (scored as <agent>+hints)."),
    sandbox: Optional[str] = typer.Option(None, "--sandbox", help=SANDBOX_HELP),
    unsafe_local: bool = typer.Option(False, "--unsafe-local", help=UNSAFE_LOCAL_HELP),
) -> None:
    """Run agents on valid tasks and score them."""
    from . import evaluate

    cfg = _config(sandbox)
    typer.echo(f"sandbox: {cfg.sandbox.backend}")
    with _sandbox_errors():
        run_dir = evaluate.run_agents(agent, limit=limit, config=cfg, task_ids=task or None, hints=hints,
                                      unsafe_local=unsafe_local)
    typer.echo(f"results in {run_dir}/results.jsonl")


@app.command()
def report(
    after_cutoff: bool = typer.Option(
        False, "--after-cutoff",
        help="Score only tasks fixed after every compared agent's training cutoff ([agents.<name>] cutoff)."),
    weak_below: float = typer.Option(
        0.8, "--weak-below",
        help="Tests that reject a smaller fraction (0 to 1) of the broken fix variants are weak."),
    drop_weak: bool = typer.Option(
        False, "--drop-weak", help="Score only tasks with strong or unmeasured tests (see `hindfix strength`)."),
    json_path: Optional[Path] = typer.Option(
        None, "--json", help="Also write a machine-readable summary (same numbers, same filters) to this file."),
    fail_on_controls: bool = typer.Option(
        True, "--fail-on-controls/--no-fail-on-controls",
        help="Exit 3 when oracle resolves fewer than all tasks or noop resolves any (default on)."),
) -> None:
    """Write report.md and report.html. Exit 3 if a control check fails."""
    from . import report as report_mod

    try:
        report_mod.check_weak_below(weak_below)
    except ValueError as e:
        raise typer.BadParameter(str(e), param_hint="--weak-below") from None
    paths, ctx = report_mod.generate(after_cutoff=after_cutoff, config=_load_config(),
                                     drop_weak=drop_weak, weak_below=weak_below)
    if json_path is not None:
        paths.append(report_mod.write_summary(json_path, ctx))
    for p in paths:
        typer.echo(f"wrote {p}")
    problems = report_mod.control_problems(ctx)
    for line in problems:
        typer.echo(f"control check failed: {line}", err=True)
    if problems and fail_on_controls:
        raise typer.Exit(EXIT_CONTROLS)


@app.command(name="all")
def all_(
    repo: str = typer.Argument(...),
    agent: List[str] = typer.Option(..., "--agent"),
    limit: int = typer.Option(10),
    max_commits: int = typer.Option(500),
    since: Optional[str] = typer.Option(None),
    keyword_filter: bool = typer.Option(True, "--keyword-filter/--no-keyword-filter"),
    sandbox: Optional[str] = typer.Option(None, "--sandbox", help=SANDBOX_HELP),
    describe_: bool = typer.Option(False, "--describe", help="Run `describe` after validate (GitHub lookups, AI rewrites)."),
    json_path: Optional[Path] = typer.Option(None, "--json", help="Also write the report's JSON summary here."),
    fail_on_controls: bool = typer.Option(
        True, "--fail-on-controls/--no-fail-on-controls", help="Exit 3 when a control check fails (default on)."),
    unsafe_local: bool = typer.Option(False, "--unsafe-local", help=UNSAFE_LOCAL_HELP),
) -> None:
    """mine, validate, (describe,) run and report in order. Exit 3 if a control check fails."""
    from . import evaluate

    cfg = _config(sandbox)  # refuse before mining, not after validating
    with _sandbox_errors():
        evaluate.check_local_agents(agent, cfg.sandbox.backend, unsafe_local or cfg.sandbox.allow_unsafe_local)
    mine(repo, max_commits=max_commits, since=since, keyword_filter=keyword_filter)
    validate(limit=limit, sandbox=sandbox)
    if describe_:
        describe(limit=limit, task=None, no_issues=False, no_rewrite=False, force=False)
    run(agent=agent, limit=limit, task=None, hints=False, sandbox=sandbox, unsafe_local=unsafe_local)
    report(after_cutoff=False, weak_below=0.8, drop_weak=False, json_path=json_path,
           fail_on_controls=fail_on_controls)


if __name__ == "__main__":
    app()
