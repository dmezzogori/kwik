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
MAX_NESTING = 250
"""How deep the tree of any file may be: LibCST visits about 300 levels."""
TOO_DEEP = (
    "cannot read file: its tree is too deep, as that of an `elif`, a sum, a text in parts or a chain of calls with "
    "hundreds of links is"
)
UNREADABLE = (
    "cannot read file, because of an error in LibCST: it raises one for a lambda in parentheses without a space before "
    "it, which has to be written `return (lambda: 1)`"
)
"""What is said of a ``TypeError``: Python reads that code."""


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

    def leave_out_deepest(self) -> bool:
        """
        Take out the module with the deepest tree, with an entry, and tell whether it may have been too deep.

        What visits such a tree raises a ``RecursionError``: ask after one, and again after the next. It takes a while
        to look at each tree.
        """
        name = self.deepest()
        if name is None:
            return False
        self.parse_errors.append(Entry("PARSE", self.modules.pop(name).path, 1, TOO_DEEP))
        return True

    def deepest(self) -> str | None:
        """Return the name of the module with the deepest tree, None when that is not too deep."""
        depths = {module.name: _depth(module.wrapper.module) for module in self.iter_modules()}
        name = max(depths, key=depths.__getitem__, default="")
        return name if depths.get(name, 0) > MAX_NESTING else None

    def _add(self, path: Path, root: Path) -> None:
        try:
            data = path.read_bytes()
            wrapper = MetadataWrapper(libcst.parse_module(data))
        except (UnicodeDecodeError, OSError, LookupError, SyntaxError) as exc:
            self.parse_errors.append(Entry("PARSE", path, 1, f"cannot read file: {exc}"))
            return
        except RecursionError:
            self.parse_errors.append(Entry("PARSE", path, 1, TOO_DEEP))
            return
        except libcst.ParserSyntaxError as exc:
            self.parse_errors.append(Entry("PARSE", path, exc.raw_line, f"cannot parse file: {exc.message}"))
            return
        except TypeError as exc:
            self.parse_errors.append(Entry("PARSE", path, 1, f"{UNREADABLE}: {exc}"))
            return
        name = module_name(path, root)
        if name in self.modules:
            kept = display_path(self.modules[name].path, root)
            self.parse_errors.append(
                Entry("PARSE", path, 1, f"duplicate module name {name!r}, already indexed from {kept}")
            )
        else:
            self.modules[name] = ModuleInfo(name, path, wrapper, data)


def _depth(tree: libcst.CSTNode) -> int:
    """Return how many nodes are inside each other at most in a tree."""
    level, depth = [tree], 0
    while level:
        level = [child for node in level for child in node.children]
        depth += 1
    return depth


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
