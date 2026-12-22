"""Tests for the configuration of the convert stage."""

from pathlib import Path

import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.index import ProjectIndex

from tests.conftest import write

from .conftest import symbol_row

TABLE = "[tool.kwik-migrate]\n"


def test_config_entries_and_overrides(tmp_path: Path) -> None:
    """Entries of the file and of the command line name modules with their submodules."""
    (tmp_path / "pyproject.toml").write_text(
        '[tool.kwik-migrate]\nkeep_sync = ["app.tools"]\nrunner = "app.jobs.runner:runner"\n'
        'stores = ["app.auth.Store"]\n'
    )
    cfg = Config.load(tmp_path, overrides={"async_roots": ["app.handlers"]})
    assert cfg.matches_keep_sync("app.tools.report.main")
    assert not cfg.matches_keep_sync("app.toolsx.main")
    assert cfg.matches_async_root("app.handlers.list_things")
    assert "alembic/**" in cfg.exclude


def test_defaults_without_a_pyproject(tmp_path: Path) -> None:
    """Without a file, only the general defaults apply."""
    cfg = Config.load(tmp_path)
    assert (cfg.root, cfg.tests_path, cfg.runner) == (tmp_path, "tests", None)
    assert (cfg.keep_sync, cfg.async_roots, cfg.stores, cfg.manifest_overlays) == ((), (), (), [])
    assert {"time.sleep", "builtins.open", "httpx.Client", "redis.Redis", "passlib"} <= set(cfg.blocking_modules)
    verbs = ("delete", "get", "head", "options", "patch", "post", "put", "request", "stream")
    files = ("open", "read_bytes", "read_text", "write_bytes", "write_text")
    assert {f"httpx.{name}" for name in verbs} <= set(cfg.blocking_modules)
    assert {f"pathlib.Path.{name}" for name in files} <= set(cfg.blocking_modules)
    assert {"psycopg.connect", "psycopg2", "sqlite3"} <= set(cfg.blocking_modules)
    assert "kwik.security.get_password_hash" in cfg.blocking_modules
    assert not {"celery", "redis", "httpx", "pathlib", "psycopg"} & set(cfg.blocking_modules)


def test_command_line_lists_extend_and_single_values_replace(tmp_path: Path) -> None:
    """A list of the command line adds to the file's; a single value replaces it; None is an absent option."""
    write(
        tmp_path / "pyproject.toml",
        TABLE + 'tests_path = "specs"\nrunner = "app.a:runner"\nkeep_sync = ["app.a"]\n'
        'blocking_modules = ["app.slow"]\nexclude = ["legacy/**"]\n',
    )
    cfg = Config.load(tmp_path, overrides={"keep_sync": ["app.b"], "runner": "app.b:runner", "tests_path": None})
    assert (cfg.keep_sync, cfg.runner, cfg.tests_path) == (("app.a", "app.b"), "app.b:runner", "specs")
    assert {"app.slow", "time.sleep"} <= set(cfg.blocking_modules)
    assert {"legacy/**", "alembic/**", "**/alembic/**"} <= set(cfg.exclude)


def test_a_function_entry_names_one_function(tmp_path: Path) -> None:
    """``module:function`` matches that function and nothing else in the module."""
    cfg = Config.load(tmp_path, overrides={"keep_sync": ["app.cli:main"], "async_roots": ["app.jobs:Job.run"]})
    assert cfg.matches_keep_sync("app.cli.main")
    assert not cfg.matches_keep_sync("app.cli.other")
    assert not cfg.matches_keep_sync("app.cli.main.inner")
    assert cfg.matches_async_root("app.jobs.Job.run")


def test_overlays_are_read_from_the_root_and_add_their_blocking_names(tmp_path: Path) -> None:
    """An overlay of the file is relative to the root; its blocking symbols are blocking calls."""
    write(tmp_path / "extra.toml", symbol_row("app.lib.render", aliases=["app.render"], blocking=True))
    write(tmp_path / "pyproject.toml", TABLE + 'manifest_overlays = ["extra.toml"]\n')
    cfg = Config.load(tmp_path)
    assert cfg.manifest_overlays == [tmp_path / "extra.toml"]
    assert {"app.lib.render", "app.render"} <= set(cfg.blocking_modules)


def test_an_overlay_named_twice_is_read_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same overlay in the file and on the command line is one overlay, however its path is written."""
    write(tmp_path / "extra.toml", symbol_row("app.lib.render", blocking=True))
    write(tmp_path / "pyproject.toml", TABLE + 'manifest_overlays = ["extra.toml"]\n')
    monkeypatch.chdir(tmp_path)
    cfg = Config.load(tmp_path, overrides={"manifest_overlays": ["extra.toml", tmp_path / "sub/../extra.toml"]})
    assert cfg.manifest_overlays == [tmp_path / "extra.toml"]


def test_default_excludes_skip_every_alembic_directory(tmp_path: Path) -> None:
    """Migration environments are not indexed, at the root or inside a package."""
    write(tmp_path / "alembic/env.py", "x = 1\n")
    write(tmp_path / "src/app/alembic/env.py", "x = 1\n")
    write(tmp_path / "src/app/models.py", "x = 1\n")
    index = ProjectIndex.build([tmp_path], root=tmp_path, exclude=Config.load(tmp_path).exclude)
    assert set(index.modules) == {"app.models"}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (TABLE + 'keep_synk = ["app"]\n', "unknown key.*keep_synk"),
        (TABLE + 'keep_sync = "app"\n', "keep_sync"),
        (TABLE + "runner = 1\n", "runner"),
        ('[tool]\nkwik-migrate = "x"\n', "kwik-migrate"),
        ("[tool.kwik-migrate\n", "pyproject.toml"),
    ],
)
def test_invalid_configuration_raises(tmp_path: Path, text: str, message: str) -> None:
    """A misspelt key or a value of the wrong type is a ValueError."""
    write(tmp_path / "pyproject.toml", text)
    with pytest.raises(ValueError, match=message):
        Config.load(tmp_path)


@pytest.mark.parametrize("setting", ["keep_sync", "async_roots"])
@pytest.mark.parametrize(
    "entry", ["", " ", "app.cli:", ":main", ":", "a:b:c", " app.cli", "app..x", "app.cli:main.", "app-x"]
)
def test_an_entry_that_can_never_match_raises(tmp_path: Path, setting: str, entry: str) -> None:
    """An incomplete entry is refused, from the file and from the command line, naming the setting and the entry."""
    message = f"{setting}.*{entry!r}"
    with pytest.raises(ValueError, match=message):
        Config.load(tmp_path, overrides={setting: ["app.ok", entry]})
    write(tmp_path / "pyproject.toml", TABLE + f'{setting} = ["{entry}"]\n')
    with pytest.raises(ValueError, match=message):
        Config.load(tmp_path)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("{root}/checks/unit", "checks/unit"),
        ("{root}/src/../checks", "checks"),
        ("./checks/", "checks"),
        ("{link}/checks", "checks"),
        ("{root}", "."),
        ("checks", "checks"),
    ],
)
def test_the_path_of_the_tests_is_relative_to_the_root(tmp_path: Path, given: str, expected: str) -> None:
    """However it is written, the rest of the conversion gets it from the root of the project."""
    root, link = tmp_path / "project", tmp_path / "link"
    root.mkdir()
    link.symlink_to(root)
    path = given.format(root=root, link=link)
    assert Config.load(root, overrides={"tests_path": path}).tests_path == expected
    write(root / "pyproject.toml", TABLE + f'tests_path = "{path}"\n')
    assert Config.load(root).tests_path == expected


@pytest.mark.parametrize("given", ["{root}/../checks", "../checks", "/", "{root}-other"])
def test_tests_outside_the_root_raise(tmp_path: Path, given: str) -> None:
    """The index names the modules below the root only."""
    root = tmp_path / "project"
    root.mkdir()
    with pytest.raises(ValueError, match=r"tests_path.*outside"):
        Config.load(root, overrides={"tests_path": given.format(root=root)})


def test_unknown_override_raises(tmp_path: Path) -> None:
    """Overrides take the same keys as the file."""
    with pytest.raises(ValueError, match="keep_synk"):
        Config.load(tmp_path, overrides={"keep_synk": ["app"]})


def test_only_overlays_are_given_as_paths(tmp_path: Path) -> None:
    """The entries of the other lists are dotted names or globs."""
    with pytest.raises(ValueError, match="keep_sync"):
        Config.load(tmp_path, overrides={"keep_sync": [Path("app")]})
