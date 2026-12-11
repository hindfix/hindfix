"""`hindfix init`: writes the packaged example config, set up for the repo's language."""
from pathlib import Path

from typer.testing import CliRunner

from hindfix.cli import app
from hindfix.models import load_config

ROOT = Path(__file__).resolve().parent.parent
runner = CliRunner()


def test_packaged_example_matches_the_repo_config():
    # the shipped copy must not drift from the documented root hindfix.toml
    assert (ROOT / "hindfix/templates/hindfix.example.toml").read_text() == (ROOT / "hindfix.toml").read_text()


def test_init_python_by_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    r = runner.invoke(app, ["init"])
    assert r.exit_code == 0, r.output
    cfg = load_config(tmp_path / "hindfix.toml")
    assert cfg.repo.language == "python"
    assert cfg.sandbox.backend == "docker"
    assert "claude" in cfg.agents
    assert "ANTHROPIC_API_KEY" in cfg.agents["claude"].env


def test_init_detects_javascript(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "package.json").write_text("{}")
    r = runner.invoke(app, ["init"])
    assert r.exit_code == 0, r.output
    text = (tmp_path / "hindfix.toml").read_text()
    cfg = load_config(tmp_path / "hindfix.toml")
    assert cfg.repo.language == "javascript"
    assert '\nnode = "22"' in text and "pip install" not in text.split("[sandbox]")[0].replace("# ", "")


def test_init_refuses_to_overwrite(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "hindfix.toml").write_text("# mine\n")
    r = runner.invoke(app, ["init"])
    assert r.exit_code == 1
    assert (tmp_path / "hindfix.toml").read_text() == "# mine\n"
    r = runner.invoke(app, ["init", "--force", "--language", "python"])
    assert r.exit_code == 0
    assert "[agents.claude]" in (tmp_path / "hindfix.toml").read_text()


def test_init_rejects_unknown_language(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    r = runner.invoke(app, ["init", "--language", "rust"])
    assert r.exit_code != 0
    assert not (tmp_path / "hindfix.toml").exists()
