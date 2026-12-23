"""The conversion of a project: from its files to their new sources and the entries of the report."""

from __future__ import annotations

import warnings
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from kwik_migrate.convert import (
    celery,
    doubles,
    held_reads,
    purity,
    report_blocking,
    report_calls,
    report_state,
    rewrite_core,
    rewrite_special,
    tests_graph,
    tests_rewrite,
)
from kwik_migrate.convert.analysis import analyse
from kwik_migrate.convert.roots import find_roots
from kwik_migrate.convert.symbols import ROOT_CONFTEST, SymbolIndex
from kwik_migrate.convert.transform import LINE_END, ModuleTransformer
from kwik_migrate.index import SRC_DIR, ProjectIndex
from kwik_migrate.report import Entry

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from kwik_migrate.convert.analysis import Analysis
    from kwik_migrate.convert.config import Config
    from kwik_migrate.convert.manifest import Manifest
    from kwik_migrate.convert.transform import FileStats, Hook, ModuleContext
    from kwik_migrate.index import ModuleInfo

HOOKS: tuple[Callable[[ModuleContext], Hook], ...] = (
    rewrite_core.CoreRewrites,
    rewrite_special.SpecialRewrites,
    celery.CeleryTasks,
    tests_graph.FixtureRewrites,
    tests_rewrite.CallsInTests,
)
"""What edits each module, in this order: core, special rewrites, tasks, fixtures, calls in tests. See ``Hook``."""

REPORTS: tuple[Callable[[Analysis, Config], list[Entry]], ...] = (
    rewrite_core.report,
    report_calls.report,
    report_blocking.report,
    tests_graph.report,
    report_state.report,
    celery.report,
    doubles.report,
    held_reads.report,
)
"""What adds entries without an edit: each reads the original source, and returns its entries in the order of it."""

CORRECT_IT = (
    "other files expect the converted version of this one: correct it, restore the other files, and convert the "
    "project again"
)
"""What to do about a file that was not converted: once the others are, a second run finds no call to await in it."""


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


def indexed_paths(root: Path, config: Config) -> list[Path]:
    """Return the directories and files that the conversion of a project reads."""
    sources = root / SRC_DIR
    paths = [sources if sources.is_dir() else root, root / config.tests_path, root / ROOT_CONFTEST]
    return [path for path in paths if path.exists()]


def convert(root: Path, config: Config, manifest: Manifest) -> ConvertResult:
    """
    Convert the project at ``root``: its ``src`` directory, or all of it without one, and its tests.

    ``conftest.py`` beside them is one of the tests: pytest wants the plugins there.

    The analysis decides for the whole project at once, and then each module is rewritten in one pass. When ``root``
    was converted before, nothing changes. A file that cannot be rewritten stays as it is and has a ``PARSE`` entry
    that says why; the others are converted.
    """
    index = ProjectIndex.build(indexed_paths(root, config), root=root, exclude=config.exclude)
    symbols = SymbolIndex.build(index, manifest, tests_path=config.tests_path)
    fixtures = tests_graph.FixtureGraph.build(symbols, config, manifest)
    roots = tests_rewrite.without_settled_overrides(find_roots(symbols, config, manifest), fixtures, symbols)
    analysis = analyse(symbols, roots, config, manifest, fixtures)
    analysis = tests_rewrite.with_task_calls(analysis)
    analysis, entries = purity.with_pure_dependencies(analysis, config)
    entries += [
        *(replace(error, fix=CORRECT_IT, severity="edit") for error in index.parse_errors),
        *analysis.entries,
        *tests_graph.joined(found for report in REPORTS for found in report(analysis, config)),
    ]
    result = ConvertResult({}, entries, {}, {})
    for module in index.iter_modules():
        try:
            transformer = ModuleTransformer(analysis, manifest, config, module, HOOKS)
            source = transformer.rewrite()
            if source != module.code:
                _check(module, source)
        except Exception as exc:  # noqa: BLE001 - whatever fails here is about this file alone
            reason = " ".join(f"{type(exc).__name__}: {exc}".split())
            entries[:] = [one for one in entries if (one.path, one.code) != (module.path, "CV001")]
            message = f"the file was not converted: {reason}"
            entries.append(Entry("PARSE", module.path, 1, message, CORRECT_IT, severity="edit"))
            continue
        entries += transformer.context.entries
        if source != module.code:
            result.sources[module.path] = source
            result.stats[module.path] = transformer.stats
            result.encodings[module.path] = module.wrapper.module.encoding
    entries.sort()
    return result


def _check(module: ModuleInfo, source: str) -> None:
    """Raise an error when the new source of a module is no Python, or would lose a part of the file."""
    if module.wrapper.module.bytes != module.path.read_bytes():
        msg = "LibCST gives back another text than the file has"
        raise ValueError(msg)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # what the source has of them, it had before
        try:
            compile(source, "the new source", "exec", dont_inherit=True)
        except SyntaxError as exc:
            number = exc.lineno or 1
            line = "".join(LINE_END.split(source)[number - 1 : number]).strip()
            msg = f"{exc.msg}, in the line `{line}`"
            raise SyntaxError(msg) from exc
