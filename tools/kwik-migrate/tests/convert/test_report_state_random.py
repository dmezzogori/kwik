"""
Random functions, read by the report and then run with SQLAlchemy.

A read of an attribute that sends a query is one that fails with an async session. The functions run with a sync one,
which sends it: each of these reads has to be reported, and in a function without branches no other one is.
"""

import ast
import random
from collections.abc import Callable, Iterator
from itertools import product
from pathlib import Path

import pytest
import sqlalchemy as sa
from kwik_migrate.convert.objects import LazyRead, ObjectReader, StaleRead
from kwik_migrate.convert.session_calls import SessionCalls
from sqlalchemy import orm
from sqlalchemy.pool import StaticPool

from .conftest import analyse_, project

MODELS = """
from sqlalchemy import Computed, FetchedValue, ForeignKey, func, literal_column
from sqlalchemy.orm import DeclarativeBase, Mapped, column_property, mapped_column, relationship
class Base(DeclarativeBase): ...
class Label(Base):
    __tablename__ = "labels"
    id: Mapped[int] = mapped_column(primary_key=True)
class Shelf(Base):
    __tablename__ = "shelves"
    id: Mapped[int] = mapped_column(primary_key=True)
    label_id: Mapped[int | None] = mapped_column(ForeignKey("labels.id"))
    label: Mapped[Label | None] = relationship()
    books: Mapped[list["Book"]] = relationship(back_populates="shelf")
class Page(Base):
    __tablename__ = "pages"
    id: Mapped[int] = mapped_column(primary_key=True)
    book_id: Mapped[int | None] = mapped_column(ForeignKey("books.id"))
class Columns:
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]
    visits: Mapped[int] = mapped_column(default=0)
    created: Mapped[str] = mapped_column(server_default=func.current_timestamp())
    inserted: Mapped[str | None] = mapped_column(default=func.current_timestamp())
    updated: Mapped[str | None] = mapped_column(onupdate=func.current_timestamp())
    marked: Mapped[str | None] = mapped_column(server_onupdate=FetchedValue())
    size: Mapped[int | None] = mapped_column(Computed("id * 2"))
class Draft(Columns, Base):
    __tablename__ = "drafts"
    __mapper_args__ = {"eager_defaults": False}
    upper = column_property(func.upper(literal_column("title")))
class Note(Columns, Base):
    __tablename__ = "notes"
    __mapper_args__ = {"eager_defaults": True}
    upper = column_property(func.upper(literal_column("title")))
class Book(Columns, Base):
    __tablename__ = "books"
    shelf_id: Mapped[int | None] = mapped_column(ForeignKey("shelves.id"))
    label_id: Mapped[int | None] = mapped_column(ForeignKey("labels.id"))
    shelf: Mapped[Shelf | None] = relationship(back_populates="books")
    label: Mapped[Label | None] = relationship(lazy="joined")
    pages: Mapped[list[Page]] = relationship()
    upper = column_property(func.upper(literal_column("title")))
"""
HEADER = (
    "from fastapi import APIRouter\nfrom sqlalchemy import func, select\n"
    "from sqlalchemy.orm import Session, defaultload, joinedload, selectinload\n"
    "from vendor import use\nfrom app.models import Book, Draft, Note, Shelf\nrouter = APIRouter()\n"
)
SEEDS = 4
FUNCTIONS = 50
ROWS = 40
NAMES = ("one", "two")
COLUMNS = ("id", "title", "visits", "created", "inserted", "updated", "marked", "size", "upper")
RELATIONSHIPS = ("shelf", "label", "pages")
OPTIONS = (
    "",
    "selectinload(Book.shelf)",
    "selectinload(Book.label)",
    "selectinload(Book.pages)",
    "joinedload(Book.shelf).selectinload(Shelf.label)",
    "selectinload(Book.shelf).options(selectinload(Shelf.books))",
    "defaultload(Book.shelf).selectinload(Shelf.label)",
)

Read = tuple[int, int, str]
"""The line of a read in its function, the column where it ends, and the attribute."""


class _Writer:
    """Writes random functions that load, change, expire and read books."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.rows = iter(range(1, ROWS))

    def load(self) -> str:
        row, option = next(self.rows), self.rng.choice(OPTIONS)
        if self.rng.random() < 1 / 4:
            return f"session.get({self.rng.choice(('Draft', 'Note'))}, {row})"
        found = f"select(Book).where(Book.id == {row})" + (f".options({option})" if option else "")
        return self.rng.choice(
            (
                f"session.get(Book, {row}, options=[{option}])",
                f"session.scalar({found})",
                f"session.scalars({found}).one()",
                f"session.execute({found}).one()[0]",
                f"[book for book in session.scalars({found})][0]",
            )
        )

    def new(self, name: str) -> str:
        cls = self.rng.choice(("Book", "Book", "Note"))  # what the insert of a draft leaves out is not reported
        given = ["title='new'", "title=func.upper('new')"]
        given += [f"title='new', shelf_id={next(self.rows)}", "title='new', shelf=None"] if cls == "Book" else []
        return f"{name} = {cls}({self.rng.choice(given)})"

    def loop(self) -> list[str]:
        """Return a loop over two books, which reads one attribute of each, and then the same or another one."""
        rng, rows = self.rng, [next(self.rows), next(self.rows)]
        first, second = rng.choice(RELATIONSHIPS), rng.choice(RELATIONSHIPS)
        body = rng.choice((["    if flag:", f"        use(item.{first})"], [f"    use(item.{first})"]))
        return [
            f"found = session.scalars(select(Book).where(Book.id.in_({rows}))).all()",
            "for item in found:",
            *body,
            f"use([item.{second} for item in found])",
        ]

    def statement(self) -> list[str]:
        rng, name = self.rng, self.rng.choice(NAMES)
        columns = rng.sample(COLUMNS, 2)
        loaded = f"use({name}.shelf and {name}.shelf.label)"
        inverse = f"use({name}.shelf and [book.shelf for book in {name}.shelf.books])"
        statements: list[tuple[int, Callable[[], list[str]]]] = [
            (3, lambda: [f"{name} = {self.load()}"]),
            (4, lambda: [self.new(name), f"session.add({name})"]),
            (2, lambda: [self.new(name)]),
            (4, lambda: [f"{name}.title = 'changed'"]),
            (2, lambda: [f"{name}.visits = func.abs(1)"]),
            (1, lambda: [f"{name}.shelf = None"]),
            (2, lambda: [f"{name}.pages = []"]),
            (6, lambda: ["session.flush()"]),
            (2, lambda: [f"session.expire({name})"]),
            (2, lambda: [f"session.expire({name}, {columns!r})"]),
            (1, lambda: ["session.expire_all()"]),
            (2, lambda: [f"session.refresh({name})"]),
            (2, lambda: [f"session.refresh({name}, {columns!r})"]),
            (1, lambda: [f"session.refresh({name}, ['shelf'])"]),
            (9, lambda: [f"use({name}.{rng.choice((*COLUMNS, *RELATIONSHIPS))})"]),
            (2, lambda: [rng.choice((loaded, inverse))]),
            (1, self.loop),
        ]
        [make] = rng.choices([make for _, make in statements], [weight for weight, _ in statements])
        return make()

    def block(self, size: int, depth: int) -> list[str]:
        lines: list[str] = []
        for _ in range(size):
            if depth and self.rng.random() < 1 / 4:
                lines += [f"if {self.rng.choice(('flag', 'other'))}:", *self.inner(depth)]
                lines += ["else:", *self.inner(depth)] if self.rng.random() < 1 / 2 else []
            else:
                lines += self.statement()
        return lines

    def inner(self, depth: int) -> list[str]:
        return [f"    {line}" for line in self.block(self.rng.randint(1, 3), depth - 1)]

    def function(self, *, has_branches: bool) -> list[str]:
        start = [f"{name} = {self.load()}" for name in NAMES]
        return [*start, *self.block(self.rng.randint(4, 9), 2 if has_branches else 0)]


class _Stop(Exception):  # noqa: N818
    """Ends a function where it would have failed."""


class _Marked(ast.NodeTransformer):
    """Replaces each read of an attribute, and each assignment to one, by a call of a function that notes it."""

    @staticmethod
    def _call(name: str, node: ast.Attribute, *values: ast.expr) -> ast.Call:
        given = [node.value, *map(ast.Constant, (node.lineno - 1, node.end_col_offset, node.attr)), *values]
        return ast.copy_location(ast.Call(ast.Name(name, ast.Load()), given, []), node)

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        self.generic_visit(node)
        return self._call("read", node) if isinstance(node.ctx, ast.Load) else node

    def visit_Assign(self, node: ast.Assign) -> ast.AST:
        self.generic_visit(node)
        [target] = node.targets
        if not isinstance(target, ast.Attribute):
            return node
        return ast.copy_location(ast.Expr(self._call("assign", target, node.value)), node)


class _Database:
    """The books of a database in memory; what a function does to them is rolled back."""

    def __init__(self) -> None:
        self.models: dict[str, type] = {}
        exec(MODELS, self.models)  # noqa: S102
        self.engine = sa.create_engine("sqlite://", poolclass=StaticPool)
        self.models["Base"].metadata.create_all(self.engine)
        with orm.Session(self.engine) as session:
            for row in range(1, ROWS):
                session.add_all([self.models["Label"](id=row), self.models["Label"](id=row + ROWS)])
                session.add(self.models["Shelf"](id=row, label_id=row))
                session.add(self.models["Book"](id=row, title="old", shelf_id=row, label_id=row + ROWS))
                session.add_all([self.models["Draft"](id=row, title="old"), self.models["Note"](id=row, title="old")])
            session.commit()
        self.queries = 0
        sa.event.listen(self.engine, "before_cursor_execute", self._count)

    def _count(self, *_: object) -> None:
        self.queries += 1

    def run(self, lines: list[str], *, flag: bool, other: bool) -> tuple[list[Read], Read | None]:
        """Return the reads that sent no query, and the first that did, where the function ends."""
        done: list[Read] = []
        failed: list[Read] = []

        def note(holder: object, place: Read, act: Callable[[], object]) -> object:
            before = self.queries
            value = act()
            if isinstance(holder, self.models["Base"]):
                (done if self.queries == before else failed).append(place)
            if failed:
                raise _Stop
            return value

        def read(holder: object, line: int, column: int, attribute: str) -> object:
            return note(holder, (line, column, attribute), lambda: getattr(holder, attribute))

        def assign(holder: object, line: int, column: int, attribute: str, value: object) -> None:
            getattr(type(holder), attribute)  # a function that sets what the model does not have ends there
            note(holder, (line, column, attribute), lambda: setattr(holder, attribute, value))

        body = "\n".join(f"    {line}" for line in lines)
        tree = ast.fix_missing_locations(_Marked().visit(ast.parse(f"def function(session, flag, other):\n{body}")))
        loaders = {name: getattr(orm, name) for name in ("defaultload", "joinedload", "selectinload")}
        scope: dict[str, object] = {
            **self.models, **loaders, "func": sa.func, "select": sa.select, "use": id, "read": read, "assign": assign
        }  # fmt: skip
        exec(compile(tree, "function", "exec"), scope)  # noqa: S102
        with orm.Session(self.engine, autoflush=False, expire_on_commit=False) as session:
            try:
                scope["function"](session, flag, other)  # type: ignore[operator]
            except (_Stop, AttributeError, KeyError, sa.exc.SQLAlchemyError):
                pass
            finally:
                session.rollback()
        return done, failed[0] if failed else None


@pytest.fixture(scope="module")
def database() -> Iterator[_Database]:
    """Return the database in which the functions run."""
    made = _Database()
    yield made
    made.engine.dispose()


def _reported(tmp_path: Path, functions: list[list[str]]) -> list[dict[Read, LazyRead | StaleRead]]:
    """Return what is reported of each function, by the read."""
    source = "".join(
        f"@router.get('/{number}')\ndef function{number}(session: Session, flag, other):\n"
        + "".join(f"    {line}\n" for line in lines)
        for number, lines in enumerate(functions)
    )
    analysis = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": HEADER + source, "src/app/models.py": MODELS}))
    symbols, reader = analysis.facts.symbols, ObjectReader(SessionCalls(analysis))
    found = []
    for number in range(len(functions)):
        info = symbols.functions[f"app.m.function{number}"]
        assert info.name in analysis.in_event_loop
        items = [(symbols.span_of("app.m", item.node), item) for item in reader.read(info)]
        first = info.span.line
        found.append({(span.end_line - first, span.end_column, item.node.attr.value): item for span, item in items})
    return found


@pytest.mark.parametrize("seed", range(SEEDS))
def test_reads_that_send_a_query_are_reported(tmp_path: Path, database: _Database, seed: int) -> None:
    """Whatever the branches do, a read that sends a query is in the report."""
    writer = random.Random(seed)
    functions = [_Writer(writer).function(has_branches=True) for _ in range(FUNCTIONS)]
    count = 0
    for lines, reported in zip(functions, _reported(tmp_path, functions), strict=True):
        for flag, other in product((True, False), repeat=2):
            _, failed = database.run(lines, flag=flag, other=other)
            count += failed is not None
            code = "\n".join(lines)
            assert failed is None or failed in reported, f"{failed}\n{code}"
    assert count > FUNCTIONS / 4  # the functions do send some


@pytest.mark.parametrize("seed", range(SEEDS))
def test_reads_that_send_no_query_are_not_reported(tmp_path: Path, database: _Database, seed: int) -> None:
    """In a function without branches, each read that is reported for certain and is reached sends a query."""
    writer = random.Random(-seed - 1)
    functions = [_Writer(writer).function(has_branches=False) for _ in range(FUNCTIONS)]
    for lines, reported in zip(functions, _reported(tmp_path, functions), strict=True):
        done, _ = database.run(lines, flag=True, other=True)
        code = "\n".join(lines)
        if "expire" in code and "['shelf']" in code:
            continue  # to load the relationship of an expired object, SQLAlchemy loads its columns as well
        for read in set(done) & reported.keys():
            assert getattr(reported[read], "doubt", None) is not None, f"{read}\n{code}"
