"""
Models the 2.0 CRUD tests run against, on kwik's declarative base so that `kwik_schema` creates their tables.

`Parent` has a deferred column with a server default, its timestamps and its children; `Child` belongs to a parent.
`Shelf` maps its `books` with `lazy="joined"`, so every select of shelves joins their books.
"""

from __future__ import annotations

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from kwik.models import Base, TimeStampsMixin

# The value the database gives `Parent.notes` when a row is inserted without it.
DEFAULT_NOTES = "no notes"


class Parent(TimeStampsMixin, Base):
    """A parent row: a name, notes loaded only on request, and children."""

    __tablename__ = "kwik_test_next_parent"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    notes: Mapped[str] = mapped_column(Text, server_default=DEFAULT_NOTES, deferred=True)
    children: Mapped[list[Child]] = relationship(back_populates="parent")


class Child(TimeStampsMixin, Base):
    """A child row of a parent."""

    __tablename__ = "kwik_test_next_child"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    parent_id: Mapped[int] = mapped_column(ForeignKey(Parent.id))
    parent: Mapped[Parent] = relationship(back_populates="children")


class Shelf(TimeStampsMixin, Base):
    """A shelf whose books the mapping itself loads with a join, on every load of the shelf."""

    __tablename__ = "kwik_test_next_shelf"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    books: Mapped[list[Book]] = relationship(back_populates="shelf", lazy="joined")


class Book(Base):
    """A book on a shelf."""

    __tablename__ = "kwik_test_next_book"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(100))
    shelf_id: Mapped[int] = mapped_column(ForeignKey(Shelf.id))
    shelf: Mapped[Shelf] = relationship(back_populates="books")
