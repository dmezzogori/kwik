"""Database base configuration and declarative base."""

from typing import TYPE_CHECKING, Any, ClassVar

from sqlalchemy import MetaData
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import DeclarativeBase, declared_attr, registry

from kwik._sqlalchemy_private import has_begun_to_map

from ._registry import note, refuse_other_base, refuse_unfit, table_to_note


class Base(AsyncAttrs, DeclarativeBase):
    """Declarative base class for all database models; ``AsyncAttrs`` adds ``awaitable_attrs`` for async sessions."""

    # Configure naming convention for constraints
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(column_0_label)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )

    def __init_subclass__(cls, **kwargs: Any) -> None:  # noqa: ANN401 - as SQLAlchemy takes them
        """
        Map a model, and look at one for a table of kwik before that, and note it afterwards.

        Here and not in the mixins, whose turn comes after SQLAlchemy when a class names them after the base.
        """
        table = table_to_note(cls)
        if table is not None:
            refuse_unfit(cls, table, Base.metadata)
        super().__init_subclass__(**kwargs)
        if table is not None:
            note(cls, table)


if TYPE_CHECKING:

    class KwikTable(Base):
        """
        What the columns of kwik's tables have in common, as a type checker sees it.

        For that they are models: whatever kwik hands out with the type `UserColumns` is an object of a class on `Base`.
        """

        __abstract__ = True
        __kwik_table__: ClassVar[str]

else:

    class KwikTable:
        """What the columns of kwik's tables have in common: the name of the table, and that they need kwik's base."""

        def __init_subclass__(cls, **kwargs: Any) -> None:  # noqa: ANN401 - as the other base takes them
            """Refuse a class with another declarative base."""
            if not issubclass(cls, Base) and isinstance(getattr(cls, "registry", None), registry):
                refuse_other_base(cls)
            super().__init_subclass__(**kwargs)

        @declared_attr.directive
        def _kwik_has_its_base(cls) -> None:  # noqa: N805 - as SQLAlchemy calls it
            """
            Refuse the same when the other base comes first: SQLAlchemy reads this before it makes the table.

            `inspect` and `mock` read it from the mixins too, which SQLAlchemy has not begun to map.
            """
            if not issubclass(cls, Base) and has_begun_to_map(cls):
                refuse_other_base(cls)


__all__ = ["Base"]
