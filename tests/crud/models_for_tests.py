"""
Models the CRUD tests run against, on kwik's declarative base so that `kwik_schema` creates their tables.

`Parent` has a deferred column with a server default, its timestamps and its children, also by their names; `Child`
belongs to a parent.
`Shelf` maps its `books` with `lazy="joined"`, so every select of shelves joins their books. `Seat` has a composite key.
`Loan` keeps who has written it, and has two unique columns and a foreign key.
`Reader` is a user of an application, with a relationship that kwik's own `User` has not: a session that a reader is
added to takes the bookmarks too.
"""

from sqlalchemy import ForeignKey, SmallInteger, String, Text
from sqlalchemy.orm import Mapped, attribute_keyed_dict, mapped_column, relationship

from kwik.models import Base, RecordInfoMixin, TimeStampsMixin
from tests.app_models import User

# The value the database gives `Parent.notes` when a row is inserted without it.
DEFAULT_NOTES = "no notes"


class Parent(TimeStampsMixin, Base):
    """A parent row: a name, notes loaded only on request, and children."""

    __tablename__ = "kwik_test_parent"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    notes: Mapped[str] = mapped_column(Text, server_default=DEFAULT_NOTES, deferred=True)
    children: Mapped[list[Child]] = relationship(back_populates="parent")
    children_by_name: Mapped[dict[str, Child]] = relationship(
        viewonly=True, collection_class=attribute_keyed_dict("name")
    )


class Child(TimeStampsMixin, Base):
    """A child row of a parent."""

    __tablename__ = "kwik_test_child"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    parent_id: Mapped[int] = mapped_column(ForeignKey(Parent.id))
    parent: Mapped[Parent] = relationship(back_populates="children")


class Shelf(TimeStampsMixin, Base):
    """A shelf whose books the mapping itself loads with a join, on every load of the shelf."""

    __tablename__ = "kwik_test_shelf"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    books: Mapped[list[Book]] = relationship(back_populates="shelf", lazy="joined")


class Book(Base):
    """A book on a shelf."""

    __tablename__ = "kwik_test_book"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(100))
    shelf_id: Mapped[int] = mapped_column(ForeignKey(Shelf.id))
    shelf: Mapped[Shelf] = relationship(back_populates="books")


class Loan(RecordInfoMixin, Base):
    """A loan of a book, with who has written it, two unique numbers and a foreign key."""

    __tablename__ = "kwik_test_loan"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(100), unique=True)
    receipt: Mapped[str | None] = mapped_column(String(100), unique=True)
    book_id: Mapped[int | None] = mapped_column(ForeignKey(Book.id))
    book: Mapped[Book | None] = relationship()


class Seat(Base):
    """A seat of a theatre, by its row and its number in the row."""

    __tablename__ = "kwik_test_seat"

    row: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[int] = mapped_column(SmallInteger, primary_key=True)


class Reader(User):
    """A user with bookmarks."""

    __tablename__ = "kwik_test_reader"

    id: Mapped[int] = mapped_column(ForeignKey(User.id), primary_key=True)
    bookmarks: Mapped[list[Bookmark]] = relationship(back_populates="reader")


class Bookmark(Base):
    """A bookmark of a reader."""

    __tablename__ = "kwik_test_bookmark"

    id: Mapped[int] = mapped_column(primary_key=True)
    page: Mapped[int]
    reader_id: Mapped[int] = mapped_column(ForeignKey(Reader.id))
    reader: Mapped[Reader] = relationship(back_populates="bookmarks")
