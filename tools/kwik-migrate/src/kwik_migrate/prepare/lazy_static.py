"""Static list of relationships and columns that a read of them loads, and of the model code that reads them."""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import libcst
from libcst.metadata import (
    ExpressionContext,
    ExpressionContextProvider,
    PositionProvider,
    QualifiedNameProvider,
    QualifiedNameSource,
)

from kwik_migrate.index import SRC_DIR
from kwik_migrate.report import Entry, Report, display_path

if TYPE_CHECKING:
    from collections.abc import Iterable

    from kwik_migrate.index import ModuleInfo, ProjectIndex

RELATIONSHIP_NAMES = frozenset({"sqlalchemy.orm.relationship", "sqlalchemy.orm.relationships.relationship"})
COLUMN_NAMES = frozenset(f"sqlalchemy.orm.{name}" for name in ("mapped_column", "column_property", "deferred"))
ANNOTATION_LAZY = {"sqlalchemy.orm.DynamicMapped": "dynamic", "sqlalchemy.orm.WriteOnlyMapped": "write_only"}
EAGER = frozenset({"joined", "selectin", "subquery", "raise", "raise_on_sql", "noload", "immediate"})
ASYNC_UNSAFE = frozenset({"dynamic", "write_only"})
DEFAULT_LAZY = "select"
DEFERRED = "deferred"
"""The name of a function and of the option of the others, and here how such a column is loaded."""
NOT_LITERAL = "lazy value not a literal"
EAGER_FIX = (
    'use lazy="selectin" or load it explicitly with selectinload/joinedload where it is read, and run the tests after '
    'each change: with "selectin", `session.refresh` loads it while it is empty, so rows that are added by their '
    'foreign key are missing afterwards, until `session.refresh(<object>, ["{}"])`'
)
READ_FIX = "load the relationship explicitly in the query (selectinload or joinedload) before reading it"
UNDEFER_FIX = "load the column with the object, with `undefer(...)` in the options of the statement or of `get`"
COLUMN_FIX = (
    "refresh the object explicitly after the commit, or keep the attribute loaded (expire_on_commit=False, undefer)"
)
RECORDED_PATH = Path("<recorded>")
RECORDER_FIX = "fix the cause and record again; until then the recording may understate the lazy loads"
P95 = 0.95


@dataclass(frozen=True)
class LazyRelationship:
    """A relationship that is loaded on first access, or a deferred column."""

    model: str
    attribute: str
    lazy: str
    path: Path
    line: int


@dataclass
class _ClassInfo:
    module: str
    name: str
    path: Path
    bases: list[str] = field(default_factory=list)
    rels: dict[str, LazyRelationship | None] = field(default_factory=dict)
    reads: list[tuple[str, str, int]] = field(default_factory=list)

    @property
    def qualified(self) -> str:
        return f"{self.module}.{self.name}"


@dataclass(frozen=True)
class _Lazy:
    value: str
    code: str
    note: str = ""


def _absolute(name: str, module: str, *, is_package: bool) -> str:
    """Resolve a relative import name such as ``.models.Book`` against ``module``."""
    dots = len(name) - len(name.lstrip("."))
    if not dots:
        return name
    package = module.split(".") if is_package else module.split(".")[:-1]
    kept = package[: len(package) - (dots - 1)] if dots > 1 else package
    return ".".join([*kept, name[dots:]])


class _Collector(libcst.CSTVisitor):
    """Collect the classes of one module, their relationships and their ``self.<attr>`` reads."""

    METADATA_DEPENDENCIES = (ExpressionContextProvider, PositionProvider, QualifiedNameProvider)

    def __init__(self, info: ModuleInfo) -> None:
        super().__init__()
        self.info = info
        self.is_package = info.path.name == "__init__.py"
        self.classes: list[_ClassInfo] = []
        self.entries: list[Entry] = []
        self.lazy: list[LazyRelationship] = []
        self.deferring: dict[str, str] = {}
        """The functions of the module that return a deferred column, each with what is to say of its option."""
        self.made: list[tuple[_ClassInfo, LazyRelationship, list[str]]] = []
        """What a class body gets from a function that may be one of the project, with its names."""
        self._function = ""
        self._scopes: list[tuple[str, _ClassInfo | None]] = []
        self._names: list[str] = []
        self._method: tuple[_ClassInfo, str, str] | None = None
        self._seen: set[tuple[str, str, str]] = set()
        self._augmented: set[int] = set()

    def _qualified_names(self, node: libcst.CSTNode) -> list[str]:
        names = []
        for qn in self.get_metadata(QualifiedNameProvider, node, set()):
            if qn.source is QualifiedNameSource.LOCAL:
                names.append(f"{self.info.name}.{qn.name}")
            else:
                names.append(_absolute(qn.name, self.info.name, is_package=self.is_package))
        return names

    def _line(self, node: libcst.CSTNode) -> int:
        return self.get_metadata(PositionProvider, node).start.line

    def visit_ClassDef(self, node: libcst.ClassDef) -> bool:
        self._names.append(node.name.value)
        cls = _ClassInfo(self.info.name, ".".join(self._names), self.info.path)
        for arg in node.bases:
            value = arg.value.value if isinstance(arg.value, libcst.Subscript) else arg.value
            cls.bases.extend(self._qualified_names(value))
        self.classes.append(cls)
        self._scopes.append(("class", cls))
        return True

    def leave_ClassDef(self, original_node: libcst.ClassDef) -> None:  # noqa: ARG002
        self._scopes.pop()
        self._names.pop()

    def visit_FunctionDef(self, node: libcst.FunctionDef) -> bool:
        kind, cls = self._scopes[-1] if self._scopes else ("module", None)
        if not self._scopes:
            self._function = node.name.value
        self._scopes.append(("function", None))
        if kind == "class" and cls is not None and self._method is None:
            decorators = {d.decorator.value for d in node.decorators if isinstance(d.decorator, libcst.Name)}
            params = node.params.params
            if params and not decorators & {"staticmethod", "classmethod"}:
                self._method = (cls, node.name.value, params[0].name.value)
        return True

    def leave_FunctionDef(self, original_node: libcst.FunctionDef) -> None:
        self._scopes.pop()
        if self._method is not None and self._method[1] == original_node.name.value and self._scopes[-1][0] == "class":
            self._method = None

    def visit_Return(self, node: libcst.Return) -> None:
        is_of_function = len(self._scopes) == 1 and isinstance(node.value, libcst.Call)
        if is_of_function and (note := self._deferral(node.value)) is not None:  # type: ignore[arg-type]
            self.deferring[f"{self.info.name}.{self._function}"] = note

    def visit_AugAssign(self, node: libcst.AugAssign) -> None:
        self._augmented.add(id(node.target))

    def _is_plain_write(self, node: libcst.Attribute) -> bool:
        context = self.get_metadata(ExpressionContextProvider, node, ExpressionContext.LOAD)
        return context is not ExpressionContext.LOAD and id(node) not in self._augmented

    def visit_Attribute(self, node: libcst.Attribute) -> None:
        if self._method is None or not isinstance(node.value, libcst.Name) or self._is_plain_write(node):
            return
        cls, method, self_name = self._method
        if node.value.value == self_name and (key := (cls.qualified, method, node.attr.value)) not in self._seen:
            self._seen.add(key)
            cls.reads.append((method, node.attr.value, self._line(node)))

    def visit_Assign(self, node: libcst.Assign) -> None:
        target = node.targets[0].target
        if len(node.targets) > 1:
            return
        if isinstance(target, libcst.Name):
            self._relationship(target.value, None, node.value, node)
        elif not self._scopes and isinstance(target, libcst.Attribute) and isinstance(node.value, libcst.Call):
            of = target.value.value if isinstance(target.value, libcst.Name) else ""
            called = self._qualified_names(node.value.func)
            if (cls := next((cls for cls in self.classes if cls.name == of), None)) is not None:
                self._column(cls, target.attr.value, node, node.value, called)

    def visit_AnnAssign(self, node: libcst.AnnAssign) -> None:
        if isinstance(node.target, libcst.Name) and node.value is not None:
            self._relationship(node.target.value, node.annotation.annotation, node.value, node)

    def _relationship(
        self,
        attribute: str,
        annotation: libcst.BaseExpression | None,
        value: libcst.BaseExpression,
        node: libcst.CSTNode,
    ) -> None:
        if not self._scopes or self._scopes[-1][0] != "class" or not isinstance(value, libcst.Call):
            return
        cls, called = self._scopes[-1][1], self._qualified_names(value.func)
        if cls is None:
            return
        if not RELATIONSHIP_NAMES.intersection(called):
            self._column(cls, attribute, node, value, called)
            return
        lazy = self._lazy_of(value, annotation)
        if lazy is None:
            cls.rels[attribute] = None
            return
        line = self._line(node)
        rel = LazyRelationship(cls.qualified, attribute, lazy.value, self.info.path, line)
        cls.rels[attribute] = rel
        self.lazy.append(rel)
        self._report(cls, rel, lazy)

    def _column(
        self, cls: _ClassInfo, attribute: str, node: libcst.CSTNode, value: libcst.Call, called: list[str]
    ) -> None:
        """Report what a class body, or a statement after the class, gives a model, when it is a deferred column."""
        column = LazyRelationship(cls.qualified, attribute, DEFERRED, self.info.path, self._line(node))
        if COLUMN_NAMES.isdisjoint(called):
            self.made.append((cls, column, called))
        else:
            self.report_column(cls, column, self._deferral(value))

    def report_column(self, cls: _ClassInfo, column: LazyRelationship, note: str | None) -> None:
        """Report a column that is deferred when there is a ``note`` on it, which may be empty."""
        cls.rels[column.attribute] = None if note is None else column
        if note is not None:
            where = f"{cls.name}.{column.attribute}"
            message = f"{where} is a deferred column, which its first read loads with a query{note}"
            fix = f"load it with the object where it is read, with `undefer({where})` in the options of the statement"
            self.entries.append(Entry("LZ004", column.path, column.line, message, fix, "review"))

    def _deferral(self, call: libcst.Call) -> str | None:
        """Return what to say of a deferred column that a call makes, often nothing; None when it makes none."""
        called = COLUMN_NAMES.intersection(self._qualified_names(call.func))
        given = {arg.keyword.value: arg.value for arg in call.args if arg.keyword is not None} if called else {}
        says = {name: value.value if isinstance(value, libcst.Name) else "" for name, value in given.items()}
        if not called or "True" in {says.get("raiseload"), says.get("deferred_raiseload")}:
            return None  # to read one that raises fails today, too
        if "deferred_group" in given or any(name.endswith(f".{DEFERRED}") for name in called):
            return ""
        option = says.get(DEFERRED, "False")
        return None if option == "False" else "" if option == "True" else f" (`{DEFERRED}` is not a literal)"

    def _report(self, cls: _ClassInfo, rel: LazyRelationship, lazy: _Lazy) -> None:
        where = f"{cls.name}.{rel.attribute}"
        if lazy.code == "LZ002":
            message = f"{where} is lazy={lazy.value!r}, which cannot be used implicitly with async sessions"
            fix = "query the related rows explicitly (select or AsyncSession.stream) or load them eagerly"
        else:
            message = f"{where} loads lazily{lazy.note}"
            fix = EAGER_FIX.format(rel.attribute)
        self.entries.append(Entry(lazy.code, rel.path, rel.line, message, fix, "edit"))

    def _lazy_of(self, call: libcst.Call, annotation: libcst.BaseExpression | None) -> _Lazy | None:
        """Classify the ``lazy`` option: ``None`` when the relationship is not lazy."""
        for arg in call.args:
            if arg.keyword is not None and arg.keyword.value == "lazy":
                return self._classify(arg.value)
        implied = self._annotation_lazy(annotation)
        if implied is not None:
            return _Lazy(implied, "LZ002")
        if any(arg.star == "**" for arg in call.args):
            return _Lazy(DEFAULT_LAZY, "LZ001", f" ({NOT_LITERAL}: options passed with **)")
        return _Lazy(DEFAULT_LAZY, "LZ001")

    def _annotation_lazy(self, annotation: libcst.BaseExpression | None) -> str | None:
        if annotation is None:
            return None
        target = annotation.value if isinstance(annotation, libcst.Subscript) else annotation
        return next((ANNOTATION_LAZY[n] for n in self._qualified_names(target) if n in ANNOTATION_LAZY), None)

    def _classify(self, value: libcst.BaseExpression) -> _Lazy | None:
        if isinstance(value, libcst.Name) and value.value in {"None", "False"}:
            return None
        if isinstance(value, libcst.Name) and value.value == "True":
            return _Lazy("True", "LZ001")
        if isinstance(value, libcst.SimpleString | libcst.ConcatenatedString) and isinstance(
            text := value.evaluated_value, str
        ):
            return _classify_string(text)
        return _Lazy(self.info.wrapper.module.code_for_node(value), "LZ001", f" ({NOT_LITERAL})")


def _classify_string(text: str) -> _Lazy | None:
    if text in EAGER:
        return None
    if text in ASYNC_UNSAFE:
        return _Lazy(text, "LZ002")
    if text == DEFAULT_LAZY:
        return _Lazy(text, "LZ001")
    return _Lazy(text, "LZ001", f" (unrecognised lazy value {text!r})")


def _effective(
    cls: _ClassInfo, classes: dict[str, _ClassInfo], seen: frozenset[str] = frozenset()
) -> dict[str, LazyRelationship | None]:
    """Return the relationships of ``cls`` including inherited ones, nearest definition winning."""
    merged: dict[str, LazyRelationship | None] = {}
    for base in reversed(cls.bases):
        parent = classes.get(base)
        if parent is not None and parent.qualified not in seen:
            merged.update(_effective(parent, classes, seen | {cls.qualified}))
    merged.update(cls.rels)
    return merged


def analyse(index: ProjectIndex) -> tuple[list[LazyRelationship], Report]:
    """
    List the lazy relationships of the indexed models, and report them, the deferred columns and what reads either.

    A column is followed into the function of the project that returns it, unless that is a method or gives it a name.
    """
    report = Report(root=index.root)
    report.extend(index.parse_errors)
    relationships: list[LazyRelationship] = []
    classes: dict[str, _ClassInfo] = {}
    collectors: list[_Collector] = []
    deferring: dict[str, str] = {}
    for module in index.iter_modules():
        collector = _Collector(module)
        module.wrapper.visit(collector)
        relationships.extend(collector.lazy)
        classes.update({c.qualified: c for c in collector.classes})
        collectors.append(collector)
        deferring |= collector.deferring
    for collector in collectors:
        for cls, column, called in collector.made:
            if (name := next((name for name in called if name in deferring), None)) is not None:
                collector.report_column(cls, column, deferring[name])
        report.extend(collector.entries)
    for cls in classes.values():
        lazy = {a: r for a, r in _effective(cls, classes).items() if r is not None}
        for method, attribute, line in cls.reads:
            if (rel := lazy.get(attribute)) is None:
                continue
            what, fix = ("deferred column", UNDEFER_FIX) if rel.lazy == DEFERRED else ("lazy relationship", READ_FIX)
            message = f"{cls.name}.{method} reads {what} {classes[rel.model].name}.{attribute}"
            report.add(Entry("LZ003", cls.path, line, message, fix, "review"))
    return relationships, report


IN_SRC = f"{SRC_DIR}."
_Site = tuple[str, int]


def _site(record: dict[str, Any]) -> _Site | None:
    """Return the ``(path, line)`` call site of a record, or ``None`` when it is missing or malformed."""
    path, line = record.get("path"), record.get("line")
    if not isinstance(path, str) or not isinstance(line, int):
        return None
    return path, line


def _times(count: int) -> str:
    return "once" if count == 1 else f"{count} times"


def _p95(values: list[int]) -> int:
    """Return the 95th percentile with the nearest-rank method."""
    ordered = sorted(values)
    return ordered[math.ceil(P95 * len(ordered)) - 1]


def _summary(name: str, values: list[int]) -> str:
    return f"{name} median {statistics.median(values):g}, p95 {_p95(values)}"


@dataclass
class _Recorded:
    """Recorded loads grouped by kind: call sites per ``(class, attribute)`` and identity-map counts."""

    relationships: dict[tuple[str, str], list[_Site]] = field(default_factory=lambda: defaultdict(list))
    columns: dict[tuple[str, str], list[_Site]] = field(default_factory=lambda: defaultdict(list))
    classes: list[int] = field(default_factory=list)
    objects: list[int] = field(default_factory=list)
    errors: dict[str, int] = field(default_factory=lambda: defaultdict(int))

    def add(self, record: object) -> None:
        """Add one record; records that are not objects or lack the fields of their kind are skipped."""
        if not isinstance(record, dict):
            return
        kind = record.get("kind")
        if kind == "identity_map":
            classes, objects = record.get("classes"), record.get("objects")
            if isinstance(classes, int) and isinstance(objects, int):
                self.classes.append(classes)
                self.objects.append(objects)
            return
        if kind == "error":
            message = record.get("message")
            if isinstance(message, str):
                self.errors[message] += 1
            return
        site = _site(record)
        owner, model, attribute = record.get("owner"), record.get("model"), record.get("attribute")
        if site is None or not isinstance(owner, str) or not isinstance(attribute, str):
            return
        if kind == "relationship":
            self.relationships[owner, attribute].append(site)
        elif kind == "column":
            self.columns[model if isinstance(model, str) else owner, attribute].append(site)


def merge_recorded(
    rels: list[LazyRelationship], recorded: Iterable[dict[str, Any]], *, root: Path | None = None
) -> Report:
    """
    Merge lazy loads recorded by the pytest plugin into the static list of lazy relationships.

    ``LZ010`` marks a static relationship the tests exercised, ``LZ011`` a recorded relationship the static
    analysis did not list, ``LZ012`` a recorded column load (grouped by model and attribute), ``LZ013``
    summarises the identity-map probe and ``LZ014`` reports a recorder failure (one entry per distinct message):
    loads may be missing from the recording.  The first call site is the smallest ``(path, line)``.  The recorder
    stores absolute call sites; the report renders them relative to ``root``, as the static entries.

    A class of ``src/app`` is one of ``app`` or of ``src.app``, as what the tests ran imports it.
    """
    static = {(r.model.removeprefix(IN_SRC), r.attribute): r for r in rels}
    grouped = _Recorded()
    for record in recorded:
        grouped.add(record)
    report = Report(root=root)
    for (owner, attribute), sites in grouped.relationships.items():
        path, line = min(sites)
        rel = static.get((owner.removeprefix(IN_SRC), attribute))
        if rel is not None:
            name = f"{owner.rpartition('.')[2]}.{attribute}"
            first = display_path(Path(path), root)
            message = f"{name} was loaded lazily {_times(len(sites))} by the tests, first at {first}:{line}"
            report.add(Entry("LZ010", rel.path, rel.line, message, None, "info"))
        else:
            message = (
                f"{owner}.{attribute} was loaded lazily {_times(len(sites))} by the tests"
                " but is not in the static list of lazy relationships"
            )
            report.add(Entry("LZ011", Path(path), line, message, READ_FIX, "edit"))
    for (model, attribute), sites in grouped.columns.items():
        path, line = min(sites)
        message = f"{model}.{attribute} was loaded from the database on access {_times(len(sites))} by the tests"
        report.add(Entry("LZ012", Path(path), line, message, COLUMN_FIX, "review"))
    if grouped.objects:
        message = (
            f"identity map per request ({len(grouped.objects)} requests): "
            f"{_summary('classes', grouped.classes)}; {_summary('objects', grouped.objects)}"
        )
        report.add(Entry("LZ013", RECORDED_PATH, 0, message, None, "info"))
    for error, count in sorted(grouped.errors.items()):
        message = f"the recorder failed {_times(count)} ({error}); lazy loads may be missing from the recording"
        report.add(Entry("LZ014", RECORDED_PATH, 0, message, RECORDER_FIX, "review"))
    return report
