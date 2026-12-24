"""The conversion of a project: from its files to their new sources and the entries of the report."""

from __future__ import annotations

import ast
import sys
import warnings
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert import (
    celery,
    dead_handlers,
    doubles,
    held_reads,
    purity,
    report_blocking,
    report_calls,
    report_state,
    report_threads,
    rewrite_core,
    rewrite_special,
    scoped_sessions,
    tests_graph,
    tests_rewrite,
)
from kwik_migrate.convert.analysis import analyse
from kwik_migrate.convert.roots import find_roots
from kwik_migrate.convert.symbols import ROOT_CONFTEST, SymbolIndex
from kwik_migrate.convert.transform import LINE_END, ModuleTransformer
from kwik_migrate.convert.unmatched import other_roots, unmatched
from kwik_migrate.index import SRC_DIR, ProjectIndex
from kwik_migrate.interrupts import hides_interrupt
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
    report_threads.report,
    scoped_sessions.report,
    report_state.report,
    celery.report,
    doubles.report,
    held_reads.report,
    dead_handlers.report,
)
"""What adds entries without an edit: each reads the original source, and returns its entries in the order of it."""

CODES_OF: dict[Callable[..., list[Entry]], str] = {
    rewrite_core.report: "CV023",
    report_calls.report: "CV010, CV011, CV022, CV030, CV034 and CV035",
    report_blocking.report: "CV070 and CV071",
    tests_graph.report: "CV027, CV054, CV081, CV082 and CV083 for the fixtures of the tests",
    report_threads.report: "CV073 and CV074",
    scoped_sessions.report: "CV024 for a `scoped_session`",
    report_state.report: "CV021, CV025, CV027, CV036, CV037, CV038, CV039, CV045 and CV080",
    celery.report: "CV040, CV041, CV042 and CV043",
    doubles.report: "CV050 for the mocks and fakes of the tests",
    held_reads.report: "CV053",
    dead_handlers.report: "CV046",
}
"""The codes of each of them, which are missing when it fails."""
MAX_REASON = 300
"""How much of an error a message has."""
INCOMPLETE = "this list is not complete: it lacks all {}, since `{}` failed with {}"
LOOK_YOURSELF = (
    "what these codes are about is in the project as before, and nothing here names it: look for it by hand, and "
    "report the error to those who maintain kwik-migrate"
)

CORRECT_IT = (
    "other files expect the converted version of this one: correct it, restore the other files, and convert the "
    "project again"
)
"""What to do about a file that was not converted: once the others are, a second run finds no call to await in it."""
TOO_NEW = "the tool runs on Python {}.{}, which cannot read it: {}, in the line `{}`"
RUN_LATER = (
    "other files expect the converted version of this one: restore them, and convert the project again on the Python "
    f"that it is written for, as with `UV_PYTHON=3.{max(14, sys.version_info.minor + 1)} kwik-migrate`"
)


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
    uncalled: int = 0
    """How many of the converted functions nothing in the project calls, names or registers: they have no entry."""
    parsed: dict[Path, bytes] = field(default_factory=dict)
    """What each file whose text changes held when it was read."""
    unmatched: tuple[str, ...] = ()
    """What to say of each name in the settings that nothing in the project has, and of another root than ``ROOT``."""
    left_out: tuple[str, ...] = ()
    """How many files each setting leaves out, and the migrations of Alembic."""


def indexed_paths(root: Path, config: Config) -> list[Path]:
    """Return the directories and files that the conversion of a project reads."""
    sources = root / SRC_DIR
    paths = [sources if sources.is_dir() else root, root / config.tests_path, root / ROOT_CONFTEST]
    return [path for path in paths if path.exists()]


def index_of(root: Path, config: Config) -> ProjectIndex:
    """Parse the files that the conversion of a project reads: not those that the settings leave out."""
    return ProjectIndex.build(indexed_paths(root, config), root=root, exclude=config.exclude, without_migrations=True)


def convert(root: Path, config: Config, manifest: Manifest) -> ConvertResult:
    """
    Convert the project at ``root``: its ``src`` directory, or all of it without one, and its tests.

    ``conftest.py`` beside them is one of the tests: pytest wants the plugins there.

    The analysis decides for the whole project at once, and then each module is rewritten in one pass. When ``root``
    was converted before, nothing changes. A file that cannot be read or rewritten stays as it is and has a ``PARSE``
    entry that says why; the others are converted. A report that fails costs its own entries: a ``REPORT`` entry for
    the project says which ones are missing.
    """
    index = index_of(root, config)
    while True:
        try:
            return _convert(index, config, manifest, root)
        except RecursionError:
            if not index.leave_out_deepest():
                raise


def _convert(index: ProjectIndex, config: Config, manifest: Manifest, root: Path) -> ConvertResult:
    """Convert the modules of an index of the project at ``root``."""
    symbols = SymbolIndex.build(index, manifest, tests_path=config.tests_path)
    config = config.with_names(symbols.name_in_setting)
    fixtures = tests_graph.FixtureGraph.build(symbols, config, manifest)
    roots = tests_rewrite.without_settled_overrides(find_roots(symbols, config, manifest), fixtures, symbols)
    analysis = analyse(symbols, roots, config, manifest, fixtures)
    analysis = tests_rewrite.with_task_calls(analysis)
    analysis, entries = purity.with_pure_dependencies(analysis, config)
    entries += [
        *(replace(error, fix=CORRECT_IT, severity="edit") for error in index.parse_errors),
        *analysis.entries,
        *tests_graph.joined(found for report in REPORTS for found in _entries_of(report, analysis, config, root)),
    ]
    missing = (*unmatched(config, symbols), *other_roots(symbols))
    result = ConvertResult({}, entries, {}, {}, len(analysis.uncalled), {}, missing, tuple(index.left_out()))
    for module in index.iter_modules():
        try:
            transformer = ModuleTransformer(analysis, manifest, config, module, HOOKS)
            source = transformer.rewrite()
            if source != module.code:
                _check(module, source)
        except Exception as exc:  # whatever fails here is about this file alone
            if hides_interrupt(exc):
                raise
            too_new = _too_new(module) if isinstance(exc, SyntaxError) else None
            entries[:] = [one for one in entries if (one.path, one.code) != (module.path, "CV001")]
            message = f"the file was not converted: {too_new or _reason(exc)}"
            entries.append(Entry("PARSE", module.path, 1, message, RUN_LATER if too_new else CORRECT_IT, "edit"))
            continue
        entries += transformer.context.entries
        if source != module.code:
            result.sources[module.path] = source
            result.stats[module.path] = transformer.stats
            result.encodings[module.path] = module.wrapper.module.encoding
            result.parsed[module.path] = module.data
    entries.sort()
    return result


def _entries_of(
    report: Callable[[Analysis, Config], list[Entry]], analysis: Analysis, config: Config, root: Path
) -> list[Entry]:
    """Return the entries of a report, or the one that says which are missing."""
    try:
        return report(analysis, config)
    except Exception as exc:  # what fails here changes no source, and the other entries are right
        index = analysis.facts.symbols.index
        # ``convert`` leaves a file out whose tree is too deep, and begins again.
        if hides_interrupt(exc) or (isinstance(exc, RecursionError) and index.deepest() is not None):
            raise
        name = report.__module__.rpartition(".")[2]
        message = INCOMPLETE.format(CODES_OF.get(report, f"entries of `{name}`"), name, _reason(exc))
        return [Entry("REPORT", root.resolve(), 1, message, LOOK_YOURSELF, severity="edit")]


def _reason(error: Exception) -> str:
    """
    Return what an error says on one line, or how it begins: some have the whole code of a module.

    A node of the source, as the key that a ``KeyError`` is about, is its code, and not its tree.
    """
    nodes = [one for one in error.args if isinstance(one, libcst.CSTNode)]
    says = ", ".join(f"{type(one).__name__} `{libcst.Module([]).code_for_node(one)}`" for one in nodes) or error
    text = " ".join(f"{type(error).__name__}: {says}".split())
    return text if len(text) <= MAX_REASON else f"{text[:MAX_REASON]}..."


def _too_new(module: ModuleInfo) -> str | None:
    """Return what to say of a file that this Python cannot read as it is, None for any other: LibCST knows more."""
    try:
        ast.parse(module.data)
    except SyntaxError as exc:
        return TOO_NEW.format(*sys.version_info[:2], exc.msg, (exc.text or "").strip())
    return None


def _check(module: ModuleInfo, source: str) -> None:
    """Raise an error when the new source of a module is no Python, or would lose a part of the file."""
    if module.wrapper.module.bytes != module.data:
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
