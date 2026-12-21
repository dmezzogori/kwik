from sqlalchemy import ForeignKey
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Shelf(Base):
    __tablename__ = "shelf"

    id: Mapped[int] = mapped_column(primary_key=True)
    books = relationship("Book", lazy="dynamic")


class Book(Base):
    __tablename__ = "book"

    id: Mapped[int] = mapped_column(primary_key=True)
    shelf_id: Mapped[int] = mapped_column(ForeignKey("shelf.id"))
    author_id: Mapped[int] = mapped_column(ForeignKey("author.id"))
    shelf = relationship("Shelf")
    author = relationship("Author", lazy="select")
    labels = relationship("Label", lazy="selectin")

    @property
    def shelf_name(self):
        return self.shelf.name


class RareBook(Book):
    def author_label(self):
        return self.author.name


class Author(Base):
    __tablename__ = "author"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]


class Label(Base):
    __tablename__ = "label"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
