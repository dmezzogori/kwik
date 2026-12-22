"""The conversion of a project: from its files to their new sources and the entries of the report."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from kwik_migrate.convert import purity, rewrite_core
from kwik_migrate.convert.analysis import analyse
from kwik_migrate.convert.roots import find_roots
from kwik_migrate.convert.symbols import SymbolIndex
from kwik_migrate.convert.transform import ModuleTransformer
from kwik_migrate.index import SRC_DIR, ProjectIndex

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.transform import FileStats, Hook, ModuleContext
    from kwik_migrate.report import Entry

HOOKS: tuple[Callable[[ModuleContext], Hook], ...] = (rewrite_core.CoreRewrites,)
"""What edits each module, in this order: core, special rewrites, tasks of Celery, tests. See ``transform.Hook``."""

REPORTS: tuple[Callable[[Analysis, Config], list[Entry]], ...] = (rewrite_core.report,)
"""What adds entries without an edit: each reads the original source, and returns its entries in the order of it."""


@dataclass(frozen=True)
class ConvertResult:
    """What the conversion of a project gives; nothing is written."""

    sources: dict[Path, str]
    """The new source of each file whose text changes, in the order of the modules."""
    entries: list[Entry]
    """The findings, in the order of a report."""
    stats: dict[Path, FileStats]
    """What was done in each of these files."""
    encodings: dict[Path, str]
    """The encoding of each of them: with it, the source gives the bytes to write."""


def convert(root: Path, config: Config, manifest: Manifest) -> ConvertResult:
    """
    Convert the project at ``root``: its ``src`` directory, or all of it without one, and its tests.

    The analysis decides for the whole project at once, and then each module is rewritten in one pass. When ``root``
    was converted before, nothing changes.
    """
    sources = root / SRC_DIR
    paths = [sources if sources.is_dir() else root, root / config.tests_path]
    index = ProjectIndex.build([path for path in paths if path.exists()], root=root, exclude=config.exclude)
    symbols = SymbolIndex.build(index, manifest, tests_path=config.tests_path)
    analysis = analyse(symbols, find_roots(symbols, config, manifest), config, manifest)
    analysis, entries = purity.with_pure_dependencies(analysis, config)
    entries += [
        *index.parse_errors,
        *analysis.entries,
        *(found for report in REPORTS for found in report(analysis, config)),
    ]
    result = ConvertResult({}, entries, {}, {})
    for module in index.iter_modules():
        transformer = ModuleTransformer(analysis, manifest, config, module, HOOKS)
        source = transformer.rewrite()
        entries += transformer.context.entries
        if source != module.code:
            result.sources[module.path] = source
            result.stats[module.path] = transformer.stats
            result.encodings[module.path] = module.wrapper.module.encoding
    entries.sort()
    return result
