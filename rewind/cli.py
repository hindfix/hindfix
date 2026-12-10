"""rewind command line: mine -> validate -> run -> report."""
from __future__ import annotations

from typing import List, Optional

import typer

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)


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
    typer.echo(f"{len(tasks)} candidate tasks written to .rewind/tasks/")


@app.command()
def validate(
    limit: Optional[int] = typer.Option(None, help="Stop after this many valid tasks."),
) -> None:
    """Keep only tasks whose tests prove the bug existed."""
    from . import validate as validate_mod

    tasks = validate_mod.validate_tasks(limit=limit)
    valid = sum(t.status == "valid" for t in tasks)
    typer.echo(f"validated {len(tasks)} tasks: {valid} valid, {len(tasks) - valid} rejected")


@app.command()
def run(
    agent: List[str] = typer.Option(..., "--agent", help="Agent name (repeatable)."),
    limit: int = typer.Option(10, help="Number of valid tasks to run."),
    task: Optional[List[str]] = typer.Option(None, "--task", help="Only these task ids (repeatable); overrides --limit."),
    hints: bool = typer.Option(False, "--hints", help="Also list the hidden tests and the code names they use (scored as <agent>+hints)."),
) -> None:
    """Run agents on valid tasks and score them."""
    from . import evaluate

    run_dir = evaluate.run_agents(agent, limit=limit, task_ids=task or None, hints=hints)
    typer.echo(f"results in {run_dir}/results.jsonl")


@app.command()
def report() -> None:
    """Write report.md and report.html."""
    from . import report as report_mod

    paths = report_mod.write_report()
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
) -> None:
    """mine, validate, run and report in order."""
    mine(repo, max_commits=max_commits, since=since, keyword_filter=keyword_filter)
    validate(limit=limit)
    run(agent=agent, limit=limit, task=None, hints=False)
    report()


if __name__ == "__main__":
    app()
