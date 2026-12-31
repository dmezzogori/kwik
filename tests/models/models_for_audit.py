"""
Models that keep who has written their rows, for the tests of the audit user.

`Ledger` has lines without a back reference, a memo whose key is on the memo, labels in a table between, and its
creator as a relationship. `SpecialLedger` is a ledger with a table of its own. `Memo` has the two columns and no mixin,
and `Label` has neither.
"""

from sqlalchemy import BigInteger, Column, ForeignKey, String, Table
from sqlalchemy.orm import Mapped, mapped_column, relationship

from kwik.models import Base, RecordInfoMixin
from tests.app_models import User  # noqa: TC001 - SQLAlchemy reads the annotations of a model

ledger_labels = Table(
    "kwik_test_ledger_label",
    Base.metadata,
    Column("ledger_id", ForeignKey("kwik_test_ledger.id"), primary_key=True),
    Column("label_id", ForeignKey("kwik_test_label.id"), primary_key=True),
)


class Ledger(RecordInfoMixin, Base):
    """A row with every kind of relationship."""

    __tablename__ = "kwik_test_ledger"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), default="plain")
    name: Mapped[str] = mapped_column(String(100))
    pages: Mapped[int] = mapped_column(default=0, deferred=True)
    lines: Mapped[list[Line]] = relationship(lazy="selectin")
    memo: Mapped[Memo | None] = relationship(back_populates="ledger", lazy="selectin")
    labels: Mapped[list[Label]] = relationship(secondary=ledger_labels, lazy="selectin")
    creator: Mapped[User] = relationship(foreign_keys="Ledger.creator_user_id")

    __mapper_args__ = {"polymorphic_on": "kind", "polymorphic_identity": "plain"}  # noqa: RUF012 - as SQLAlchemy has it


class SpecialLedger(Ledger):
    """A ledger whose own column is in another table."""

    __tablename__ = "kwik_test_special_ledger"

    id: Mapped[int] = mapped_column(ForeignKey("kwik_test_ledger.id"), primary_key=True)
    reason: Mapped[str] = mapped_column(String(100))

    __mapper_args__ = {"polymorphic_identity": "special"}  # noqa: RUF012 - as SQLAlchemy has it


class Line(RecordInfoMixin, Base):
    """A line of a ledger, which does not know it."""

    __tablename__ = "kwik_test_line"

    id: Mapped[int] = mapped_column(primary_key=True)
    ledger_id: Mapped[int | None] = mapped_column(ForeignKey("kwik_test_ledger.id"))


class Memo(Base):
    """A memo of a ledger, with the columns as an application may write them itself."""

    __tablename__ = "kwik_test_memo"

    id: Mapped[int] = mapped_column(primary_key=True)
    text: Mapped[str] = mapped_column(String(100), default="")
    ledger_id: Mapped[int | None] = mapped_column(ForeignKey("kwik_test_ledger.id"))
    creator_user_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("users.id"))
    last_modifier_user_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("users.id"))
    ledger: Mapped[Ledger | None] = relationship(back_populates="memo")


class Label(Base):
    """A row that keeps nobody."""

    __tablename__ = "kwik_test_label"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), default="")
