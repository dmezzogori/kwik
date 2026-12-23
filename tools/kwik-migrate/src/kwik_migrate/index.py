"""Index of the Python modules of a project, parsed with LibCST."""

from __future__ import annotations

import fnmatch
import os
from collections import Counter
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
ALEMBIC = "alembic"
"""The directory of the migrations, as the documentation of Alembic calls it."""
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


@dataclass(frozen=True)
class _Excludes:
    """What the settings leave out: paths that match a pattern, and the migrations of Alembic."""

    globs: Sequence[str] = ()
    without_migrations: bool = False

    def reason(self, path: Path, parts: tuple[str, ...]) -> str | None:
        """Return what leaves out ``path``, whose last ``parts`` are those below the root; None when nothing does."""
        prefixes = ["/".join(parts[: i + 1]) for i in range(len(parts))]
        if self.without_migrations and ALEMBIC in parts:
            # A project with several databases has an environment for each of them below ``alembic``.
            for number, prefix in enumerate(prefixes[parts.index(ALEMBIC) :], parts.index(ALEMBIC) + 1):
                here = [path, *path.parents][len(parts) - number]
                if (here / "env.py").is_file() or (here / "versions").is_dir():
                    return f"in {prefix} (migrations of Alembic)"
        return next((f"by `{g}`" for g in self.globs if any(fnmatch.fnmatch(p, g) for p in prefixes)), None)


READ_ALL = _Excludes()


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
    excluded: dict[Path, str] = field(default_factory=dict)
    """The Python files that the settings leave out, each with what does it."""

    def iter_modules(self) -> Iterator[ModuleInfo]:
        """Iterate over the modules, ordered by name."""
        for name in sorted(self.modules):
            yield self.modules[name]

    @classmethod
    def build(
        cls, paths: Sequence[Path], *, root: Path, exclude: Sequence[str] = (), without_migrations: bool = False
    ) -> ProjectIndex:
        """
        Parse every Python file under ``paths``, skipping default and ``exclude`` (relative to ``root``) entries.

        ``without_migrations`` leaves out the environments of Alembic: a directory ``alembic``, or one below it, with
        an ``env.py`` or a directory ``versions``. Another one is code, whatever its name.
        """
        root = root.resolve()
        index = cls(root=root)
        excludes = _Excludes(exclude, without_migrations=without_migrations)
        for file in iter_python_files(paths, root=root, excludes=excludes, excluded=index.excluded):
            index._add(file, root)
        return index

    def left_out(self) -> list[str]:
        """Return how many files each setting leaves out, as ``2 by `app/made/**```, those of the most files first."""
        return [f"{number} {reason}" for reason, number in Counter(self.excluded.values()).most_common()]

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


def iter_python_files(
    paths: Sequence[Path],
    *,
    root: Path,
    excludes: _Excludes = READ_ALL,
    excluded: dict[Path, str] | None = None,
) -> Iterator[Path]:
    """
    Yield every Python file under ``paths`` once, skipping default and ``excludes`` (relative to ``root``) entries.

    ``excluded`` gets the files that ``excludes`` leaves out, with the reason.
    """
    seen: set[Path] = set()
    for file in _iter_files(
        [p.resolve() for p in paths], root.resolve(), excludes, {} if excluded is None else excluded
    ):
        resolved = file.resolve()
        if resolved not in seen:
            seen.add(resolved)
            yield file


def _iter_files(paths: Sequence[Path], root: Path, excludes: _Excludes, excluded: dict[Path, str]) -> Iterator[Path]:
    def is_read(path: Path, base: Path) -> bool:
        """Tell whether a file or directory is read, and note the files of one that the settings leave out."""
        parts = _relative_parts(path, root, base)
        if any(_is_default_excluded(part) for part in parts):
            return False
        if (reason := excludes.reason(path, parts)) is None:
            return True
        excluded.update(dict.fromkeys(_iter_files([path], path, READ_ALL, {}), reason))
        return False

    for base in paths:
        if base.is_file():
            if base.suffix == ".py" and is_read(base, base.parent):
                yield base
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            here = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if is_read(here / d, base))
            for filename in sorted(filenames):
                file = here / filename
                if file.suffix == ".py" and is_read(file, base):
                    yield file
