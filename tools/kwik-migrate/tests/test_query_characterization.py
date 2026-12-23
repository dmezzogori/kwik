"""Characterization tests: each translated ``session.query`` shape returns what the legacy ``Query`` returned."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import libcst
import pytest
from kwik_migrate.prepare.query import rewrite_module
from sqlalchemy import ForeignKey, create_engine, delete, event, func, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Engine, Row
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, joinedload, mapped_column, relationship
from sqlalchemy.pool import StaticPool

pytestmark = pytest.mark.filterwarnings("ignore::sqlalchemy.exc.LegacyAPIWarning")  # the legacy API runs on purpose

PATH = Path("m.py")
IMPORT_PREFIX = "from sqlalchemy import"
FIRST_OWNER = 1
SECOND_OWNER = 2
FIRST_OWNER_ITEMS = 3

SHAPES = [
    "session.query(A).join(B).all()",
    "session.query(A).filter(B.a_id == A.id).all()",  # implicit join
    "session.query(A).join(B).first()",
    "session.query(A).join(B).one()",
    "session.query(A, B).join(B).all()",  # row query
    "session.query(A, B).join(B).first()",
    "[pair for pair in session.query(A, B).join(B)]",
    "session.query(A.id).first()",
    "session.query(A.Rank).all()",  # a capitalised column attribute is a column, not an entity
    "session.query(A.Rank, A.id).all()",
    "session.query(B).scalar()",  # raises in both
    "session.query(B).filter(B.a_id == 1).count()",
    "session.query(A).get(1)",
    "[b for b in session.query(B).order_by(B.id)]",  # comprehension iteration
    "_r = session.query(B).filter(B.a_id == 1).update({B.a_id: 2})",  # result used: .rowcount appended
    "_r = session.query(B).filter(B.a_id == 1).delete()",  # filters existing rows
    "session.query(B).execution_options(populate_existing=True).all()",
    "session.query(B).execution_options(yield_per=2).all()",  # raises in both
    "session.query(B.id).execution_options(yield_per=2).order_by(B.id).all()",
    "session.query(B).with_for_update().all()",
    "session.query(A).filter(A.x == session.query(func.count(B.id)).filter(B.a_id == A.id).scalar_subquery()).all()",
    "session.query(A).filter(A.id.in_(select(session.query(B.a_id).subquery()))).all()",
    "session.query(A.id, A.x).order_by(A.id).subquery().c.keys()",
    "session.query(A, B).join(B).subquery().c.keys()",
]


class Base(DeclarativeBase):
    """Declarative base of the test models."""


class A(Base):
    """Owner with a collection of ``B``."""

    __tablename__ = "a"

    id: Mapped[int] = mapped_column(primary_key=True)
    x: Mapped[int]
    Rank: Mapped[int] = mapped_column(default=0)
    bs: Mapped[list[B]] = relationship()


class B(Base):
    """Item that belongs to an ``A``."""

    __tablename__ = "b"

    id: Mapped[int] = mapped_column(primary_key=True)
    a_id: Mapped[int] = mapped_column(ForeignKey("a.id"))


@pytest.fixture
def engine() -> Engine:
    """Return an in-memory SQLite engine seeded with two ``A`` (the first with three ``B``)."""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all([A(id=FIRST_OWNER, x=FIRST_OWNER), A(id=SECOND_OWNER, x=SECOND_OWNER)])
        session.add_all([B(a_id=FIRST_OWNER) for _ in range(FIRST_OWNER_ITEMS)])
        session.commit()
    return engine


def translate_expression(legacy: str) -> str:
    """Translate a one-line legacy snippet, check that each site has a ``QY001``, and drop the added imports."""
    module, entries = rewrite_module(libcst.parse_module(legacy + "\n"), path=PATH)
    assert {entry.code for entry in entries} == {"QY001"}
    lines = [line for line in module.code.splitlines() if line and not line.startswith(IMPORT_PREFIX)]
    return "\n".join(lines)


def normalise(value: object) -> object:
    """Reduce a result to comparable data: entities become ``(type, id)``; ``Row`` stays distinct from a scalar."""
    if isinstance(value, Row):
        return ("row", tuple(normalise(item) for item in value))
    if isinstance(value, list):
        return [normalise(item) for item in value]
    if isinstance(value, A | B):
        return (type(value).__name__, value.id)
    return value


def outcome(session: Session, snippet: str) -> tuple[Any, ...]:
    """Run ``snippet`` on ``session``; return ``("ok", result, rows_after)`` or ``("raises", exception_type)``."""
    namespace: dict[str, Any] = {
        "session": session,
        "A": A,
        "B": B,
        "select": select,
        "update": update,
        "delete": delete,
        "func": func,
        "joinedload": joinedload,
    }
    try:
        if snippet.startswith("_r = "):
            exec(snippet, namespace)  # noqa: S102
            result = namespace["_r"]
        else:
            result = eval(snippet, namespace)  # noqa: S307
        rows_after = sorted(tuple(row) for row in session.execute(select(B.id, B.a_id)))
    except Exception as error:  # noqa: BLE001
        return ("raises", type(error))
    return ("ok", normalise(result), rows_after)


LOCK = re.compile(r"\bFOR (?:NO KEY )?(?:UPDATE|SHARE)(?: OF \w+)?(?: NOWAIT| SKIP LOCKED)?")
LOCKED = [
    "session.query(A).filter(A.x == 1).with_for_update().all()",
    "session.query(A, B).join(B).with_for_update(of=B, nowait=True).all()",
    "session.query(A.id).with_for_update(read=True).order_by(A.id).limit(2).all()",
    "session.query(A).options(joinedload(A.bs)).with_for_update(skip_locked=True).limit(2).all()",
    "session.query(A).with_for_update(key_share=True).first()",
    "session.query(A).with_for_update(of=[A]).one_or_none()",
    "session.query(A.id).with_for_update().scalar()",
    "session.query(A).filter(session.query(B).filter(B.a_id == A.id).with_for_update().exists()).all()",
    "session.query(A).filter(A.id.in_(select(session.query(B.a_id).with_for_update().subquery()))).all()",
    "[a for a in session.query(A).with_for_update()]",
]


@pytest.mark.parametrize("legacy", LOCKED)
def test_same_lock(engine: Engine, legacy: str) -> None:
    """The translated snippet has the same locks in the same order in its SQL for PostgreSQL: SQLite has none."""
    ran: list[list[str]] = []
    for snippet in (legacy, translate_expression(legacy)):
        with Session(engine) as session:
            ran.append(statements := [])
            event.listen(
                session,
                "do_orm_execute",
                lambda state, into=statements: into.append(str(state.statement.compile(dialect=postgresql.dialect()))),
            )
            outcome(session, snippet)
    legacy_locks, locks = (LOCK.findall(" ".join(statements)) for statements in ran)
    assert locks == legacy_locks != []


@pytest.mark.parametrize("legacy", SHAPES)
def test_same_outcome(engine: Engine, legacy: str) -> None:
    """The translated snippet returns, raises and changes the same as the legacy one."""
    translated = translate_expression(legacy)
    assert translated != legacy  # the shape is really translated
    with Session(engine) as s1:
        legacy_outcome = outcome(s1, legacy)
        s1.rollback()
    with Session(engine) as s2:
        assert outcome(s2, translated) == legacy_outcome
