"""Index of the Python modules of a project, parsed with LibCST."""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

import libcst
from libcst.metadata import MetadataWrapper

from kwik_migrate.report import Entry, display_path

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

DEFAULT_EXCLUDES = frozenset({".venv", "venv", "node_modules", "build", "dist", "site-packages", "__pycache__"})
SRC_DIR = "src"
MIN_SRC_PARTS = 3  # src/<pkg>/<module>.py


@dataclass(frozen=True)
class ModuleInfo:
    """A parsed module."""

    name: str
    path: Path
    wrapper: MetadataWrapper
    data: bytes
    """What the file held when it was parsed."""

    @cached_property
    def code(self) -> str:
        """The source, generated once."""
        return self.wrapper.module.code


def _relative_parts(path: Path, root: Path, base: Path) -> tuple[str, ...]:
    for anchor in (root, base):
        try:
            return path.relative_to(anchor).parts
        except ValueError:
            continue
    return (path.name,)


def _is_default_excluded(part: str) -> bool:
    return part.startswith(".") or part in DEFAULT_EXCLUDES


def _matches_globs(parts: tuple[str, ...], globs: Sequence[str]) -> bool:
    prefixes = ["/".join(parts[: i + 1]) for i in range(len(parts))]
    return any(fnmatch.fnmatch(prefix, glob) for glob in globs for prefix in prefixes)


def _is_excluded(parts: tuple[str, ...], globs: Sequence[str]) -> bool:
    return any(_is_default_excluded(p) for p in parts) or _matches_globs(parts, globs)


def module_name(path: Path, root: Path) -> str:
    """Return the dotted module name of ``path``: from ``root/src`` for ``src/<pkg>/…``, else from ``root``."""
    try:
        parts = list(path.relative_to(root).parts)
    except ValueError:
        parts = [path.name]
    if len(parts) >= MIN_SRC_PARTS and parts[0] == SRC_DIR:
        parts = parts[1:]
    parts[-1] = parts[-1].removesuffix(".py")
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) if parts else root.name


@dataclass
class ProjectIndex:
    """The parsed modules of a project, the files that could not be parsed and the project root."""

    modules: dict[str, ModuleInfo] = field(default_factory=dict)
    parse_errors: list[Entry] = field(default_factory=list)
    root: Path | None = None

    def iter_modules(self) -> Iterator[ModuleInfo]:
        """Iterate over the modules, ordered by name."""
        for name in sorted(self.modules):
            yield self.modules[name]

    @classmethod
    def build(cls, paths: Sequence[Path], *, root: Path, exclude: Sequence[str] = ()) -> ProjectIndex:
        """Parse every Python file under ``paths``, skipping default and ``exclude`` (relative to ``root``) entries."""
        root = root.resolve()
        index = cls(root=root)
        for file in iter_python_files(paths, root=root, exclude=exclude):
            index._add(file, root)
        return index

    def _add(self, path: Path, root: Path) -> None:
        try:
            data = path.read_bytes()
            wrapper = MetadataWrapper(libcst.parse_module(data))
        except (UnicodeDecodeError, OSError, LookupError, SyntaxError) as exc:
            self.parse_errors.append(Entry("PARSE", path, 1, f"cannot read file: {exc}"))
            return
        except libcst.ParserSyntaxError as exc:
            self.parse_errors.append(Entry("PARSE", path, exc.raw_line, f"cannot parse file: {exc.message}"))
            return
        name = module_name(path, root)
        if name in self.modules:
            kept = display_path(self.modules[name].path, root)
            self.parse_errors.append(
                Entry("PARSE", path, 1, f"duplicate module name {name!r}, already indexed from {kept}")
            )
        else:
            self.modules[name] = ModuleInfo(name, path, wrapper, data)


def iter_python_files(paths: Sequence[Path], *, root: Path, exclude: Sequence[str] = ()) -> Iterator[Path]:
    """Yield every Python file under ``paths`` once, skipping default and ``exclude`` (relative to ``root``) entries."""
    seen: set[Path] = set()
    for file in _iter_files([p.resolve() for p in paths], root.resolve(), exclude):
        resolved = file.resolve()
        if resolved not in seen:
            seen.add(resolved)
            yield file


def _iter_files(paths: Sequence[Path], root: Path, exclude: Sequence[str]) -> Iterator[Path]:
    for base in paths:
        if base.is_file():
            if base.suffix == ".py" and not _is_excluded(_relative_parts(base, root, base.parent), exclude):
                yield base
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            here = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames if not _is_excluded(_relative_parts(here / d, root, base), exclude)
            )
            for filename in sorted(filenames):
                file = here / filename
                if file.suffix == ".py" and not _is_excluded(_relative_parts(file, root, base), exclude):
                    yield file
