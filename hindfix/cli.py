"""hindfix command line: mine -> validate -> run -> report."""
from __future__ import annotations

from typing import List, Optional

import typer

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)

SANDBOX_HELP = "Override [sandbox] backend: local or docker."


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


@app.command()
def mine(
    repo: str = typer.Argument(..., help="Path or URL of a git repo."),
    max_commits: int = typer.Option(500, help="Commits to walk, newest first."),
    since: Optional[str] = typer.Option(None, help="Only commits after this date."),
    keyword_filter: bool = typer.Option(True, "--keyword-filter/--no-keyword-filter"),
) -> None:
    """Find past bug-fix commits and write candidate tasks."""
    from . import mine as mine_mod

    tasks = mine_mod.mine_repo(repo, max_commits=max_commits, since=since, keyword_filter=keyword_filter)
    typer.echo(f"{len(tasks)} candidate tasks written to .hindfix/tasks/")


@app.command()
def validate(
    limit: Optional[int] = typer.Option(None, help="Stop after this many valid tasks."),
    sandbox: Optional[str] = typer.Option(None, "--sandbox", help=SANDBOX_HELP),
) -> None:
    """Keep only tasks whose tests prove the bug existed."""
    from . import validate as validate_mod

    tasks = validate_mod.validate_tasks(limit=limit, config=_config(sandbox))
    valid = sum(t.status == "valid" for t in tasks)
    typer.echo(f"validated {len(tasks)} tasks: {valid} valid, {len(tasks) - valid} rejected")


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
) -> None:
    """Run agents on valid tasks and score them."""
    from . import evaluate

    cfg = _config(sandbox)
    typer.echo(f"sandbox: {cfg.sandbox.backend}")
    run_dir = evaluate.run_agents(agent, limit=limit, config=cfg, task_ids=task or None, hints=hints)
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
) -> None:
    """Write report.md and report.html."""
    from . import report as report_mod

    try:
        report_mod.check_weak_below(weak_below)
    except ValueError as e:
        raise typer.BadParameter(str(e), param_hint="--weak-below") from None
    paths = report_mod.write_report(after_cutoff=after_cutoff, config=_load_config(),
                                    drop_weak=drop_weak, weak_below=weak_below)
    for p in paths:
        typer.echo(f"wrote {p}")


@app.command(name="all")
def all_(
    repo: str = typer.Argument(...),
    agent: List[str] = typer.Option(..., "--agent"),
    limit: int = typer.Option(10),
    max_commits: int = typer.Option(500),
    since: Optional[str] = typer.Option(None),
    keyword_filter: bool = typer.Option(True, "--keyword-filter/--no-keyword-filter"),
    sandbox: Optional[str] = typer.Option(None, "--sandbox", help=SANDBOX_HELP),
) -> None:
    """mine, validate, run and report in order."""
    mine(repo, max_commits=max_commits, since=since, keyword_filter=keyword_filter)
    validate(limit=limit, sandbox=sandbox)
    run(agent=agent, limit=limit, task=None, hints=False, sandbox=sandbox)
    report(after_cutoff=False, weak_below=0.8, drop_weak=False)


if __name__ == "__main__":
    app()
