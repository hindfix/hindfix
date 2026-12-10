from pathlib import Path

import pytest

from make_toy_repo import make_toy_repo


@pytest.fixture
def toy(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """(path, {role: sha}) of a freshly scripted toy repo."""
    path = tmp_path / "toy"
    return path, make_toy_repo(path)


@pytest.fixture
def toy_repo(toy) -> Path:
    return toy[0]


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch) -> Path:
    """Separate cwd so .hindfix/ state lands outside the toy repo."""
    d = tmp_path / "work"
    d.mkdir()
    monkeypatch.chdir(d)
    return d
