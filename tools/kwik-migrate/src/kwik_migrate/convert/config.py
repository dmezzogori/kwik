"""Configuration of the conversion: ``[tool.kwik-migrate]`` of the project and the options of the command line."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kwik_migrate.convert.manifest import Manifest

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

SECTION = "kwik-migrate"

# Calls that block the event loop, as dotted prefixes of their targets. Every blocking symbol of the manifest is added.
DEFAULT_BLOCKING_MODULES = (
    "time.sleep",
    "builtins.open",
    "subprocess",
    "socket",
    "smtplib",
    "ftplib",
    "urllib.request",
    "requests",
    "urllib3",
    "httpx.Client",
    *(f"httpx.{name}" for name in ("delete", "get", "head", "options", "patch", "post", "put", "request", "stream")),
    "redis.Redis",
    "redis.StrictRedis",
    "bcrypt",
    "passlib",
    *(f"pathlib.Path.{name}" for name in ("open", "read_bytes", "read_text", "write_bytes", "write_text")),
    "psycopg.connect",
    "psycopg2",
    "sqlite3",
)

STRING_KEYS = ("tests_path", "runner")
LIST_KEYS = ("keep_sync", "async_roots", "stores", "blocking_modules", "exclude", "manifest_overlays")
FUNCTION_KEYS = ("keep_sync", "async_roots")  # entries read by matches: "module" or "module:function"


def _check(values: Mapping[str, object], where: str) -> None:
    if unknown := values.keys() - {*STRING_KEYS, *LIST_KEYS}:
        known = ", ".join(sorted([*STRING_KEYS, *LIST_KEYS]))
        msg = f"{where}: unknown key(s): {', '.join(sorted(unknown))}; it can have {known}"
        raise ValueError(msg)
    for key, value in values.items():
        if key in STRING_KEYS:
            if not isinstance(value, str):
                msg = f"{where}: {key} must be a string"
                raise ValueError(msg)
            continue
        item_types = (str, Path) if key == "manifest_overlays" else str
        if not isinstance(value, list | tuple) or not all(isinstance(item, item_types) for item in value):
            msg = f"{where}: {key} must be a list of strings"
            raise ValueError(msg)
        for item in value if key in FUNCTION_KEYS else ():
            module, colon, function = item.partition(":")
            dotted = [module, function] if colon else [module]
            if not all(name.isidentifier() for part in dotted for name in part.split(".")):
                msg = f"{where}: {key}: {item!r} is not a module or a module:function"
                raise ValueError(msg)


def _read_project(path: Path) -> dict[str, Any]:
    """Return the content of a ``pyproject.toml``; empty when the file is missing."""
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        msg = f"{path}: cannot read the configuration: {exc}"
        raise ValueError(msg) from exc


def _entry_points(data: Mapping[str, Any]) -> tuple[str, ...]:
    """Return the functions that the scripts and entry points of a project call, as ``module:function``."""
    project = data.get("project")
    if not isinstance(project, dict):
        return ()
    groups = project.get("entry-points", {})
    tables = [
        project.get("scripts"),
        project.get("gui-scripts"),
        *(groups.values() if isinstance(groups, dict) else ()),
    ]
    named = [value for table in tables if isinstance(table, dict) for value in table.values() if isinstance(value, str)]
    return _unique(sorted(value.partition("[")[0].replace(" ", "") for value in named if ":" in value))


def _section_of(data: Mapping[str, Any], path: Path) -> dict[str, Any]:
    """Return ``[tool.kwik-migrate]``; empty when the table is missing."""
    tool = data.get("tool")
    section = tool.get(SECTION, {}) if isinstance(tool, dict) else {}
    if not isinstance(section, dict):
        msg = f"{path}: tool.{SECTION} must be a table"
        raise ValueError(msg)  # noqa: TRY004
    _check(section, f"{path}: [tool.{SECTION}]")
    return section


def _below(root: Path, path: str) -> str:
    """Return ``path``, absolute or relative to ``root``, as a relative path below it: the index names modules so."""
    top, found = root.resolve(), (root / path).resolve()  # as the index resolves its paths
    if found.is_relative_to(top):
        return found.relative_to(top).as_posix()
    msg = f"tests_path: {path!r} is outside the project at {root}"
    raise ValueError(msg)


def _unique(*groups: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item for group in groups for item in group))


def matches(entries: Iterable[str], qualified_name: str) -> bool:
    """Match a module entry with the module and everything inside it, a ``module:function`` entry with the function."""
    for entry in entries:
        module, colon, function = entry.partition(":")
        if colon:
            if qualified_name == f"{module}.{function}":
                return True
        elif qualified_name == entry or qualified_name.startswith(f"{entry}."):
            return True
    return False


@dataclass(frozen=True)
class Config:
    """The settings of a conversion."""

    root: Path
    tests_path: str = "tests"
    keep_sync: tuple[str, ...] = ()
    async_roots: tuple[str, ...] = ()
    stores: tuple[str, ...] = ()
    runner: str | None = None
    blocking_modules: tuple[str, ...] = DEFAULT_BLOCKING_MODULES
    exclude: tuple[str, ...] = ()
    manifest_overlays: list[Path] = field(default_factory=list)
    entry_points: tuple[str, ...] = ()
    """What the scripts and entry points of the project call, as ``module:function``."""

    @classmethod
    def load(cls, root: Path, overrides: Mapping[str, object] | None = None) -> Config:
        """
        Read the configuration of the project at ``root``, then apply ``overrides``.

        ``overrides`` takes the keys of the file; a value of None is ignored. A list extends the file's list, which
        extends the default; a single value replaces it. Overlay paths of the file are relative to ``root``, those of
        ``overrides`` are used as given. The path of the tests may be absolute; it is kept relative to ``root``.

        Raises:
            ValueError: If the configuration or a manifest overlay cannot be read or is invalid, or the tests are
                outside ``root``.

        """
        path = root / "pyproject.toml"
        data = _read_project(path)
        section = _section_of(data, path)
        given = {key: value for key, value in (overrides or {}).items() if value is not None}
        _check(given, "command line")
        lists: dict[str, list[Any]] = {key: [*section.get(key, ()), *given.get(key, ())] for key in LIST_KEYS}
        unique: dict[Path, Path] = {}
        for overlay in [root / item for item in section.get("manifest_overlays", ())] + [
            Path(item) for item in given.get("manifest_overlays", ())
        ]:
            unique.setdefault(overlay.resolve(), overlay)
        overlays = list(unique.values())
        symbols = Manifest.load(overlays=overlays).symbols
        blocking = sorted(name for name, symbol in symbols.items() if symbol.blocking)
        single = {key: (section | given)[key] for key in STRING_KEYS if key in section | given}
        if "tests_path" in single:
            single["tests_path"] = _below(root, single["tests_path"])
        return cls(
            root=root,
            keep_sync=_unique(lists["keep_sync"]),
            async_roots=_unique(lists["async_roots"]),
            stores=_unique(lists["stores"]),
            blocking_modules=_unique(DEFAULT_BLOCKING_MODULES, blocking, lists["blocking_modules"]),
            exclude=_unique(lists["exclude"]),
            manifest_overlays=overlays,
            entry_points=_entry_points(data),
            **single,
        )

    def with_names(self, own_name: Callable[[str], str]) -> Config:
        """Return the settings with another name for each module, function and class of the project."""
        keys = (*FUNCTION_KEYS, "stores", "entry_points")
        names: dict[str, Any] = {key: tuple(map(own_name, getattr(self, key))) for key in keys}
        return replace(self, runner=self.runner and own_name(self.runner), **names)

    def matches_keep_sync(self, qualified_name: str) -> bool:
        """Return whether the function ``qualified_name`` is configured to stay synchronous."""
        return matches(self.keep_sync, qualified_name)

    def matches_async_root(self, qualified_name: str) -> bool:
        """Return whether the function ``qualified_name`` is configured to run in the event loop."""
        return matches(self.async_roots, qualified_name)

    def names_async_root(self, qualified_name: str) -> bool:
        """Return whether the same is configured for the function by its name, and not only for what it is in."""
        return qualified_name in {entry.replace(":", ".") for entry in self.async_roots}
