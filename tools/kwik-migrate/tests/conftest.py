"""Shared test helpers."""

from pathlib import Path

import pytest

pytest_plugins = ("pytester",)


def write(path: Path, text: str) -> Path:
    """Write ``text`` to ``path``, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def lazy_project() -> Path:
    """Return the fixture project with lazy, dynamic and eager relationships."""
    return Path(__file__).parent / "fixtures" / "lazy_project"
