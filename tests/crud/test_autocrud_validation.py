"""Test AutoCRUD context validation functionality."""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar
from unittest.mock import Mock, patch

import pytest
from pydantic import BaseModel
from sqlalchemy import Column, ForeignKey, Integer, String, func, select
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, column_property, mapped_column, relationship, synonym

import kwik.crud
from kwik.crud import Context
from kwik.crud.autocrud import AutoCRUD, sort_query
from kwik.crud.context import NoUserCtx, UserCtx
from kwik.models import Base

if TYPE_CHECKING:
    from kwik.database import KwikAsyncSession
    from kwik.models import User


class _LocalBase(DeclarativeBase):
    """The base of the models that a test declares: `Base` would keep tables that no database has."""


class ModelWithAuditFields(Base):
    """Test model with audit trail fields."""

    __tablename__ = "kwik_test_model_with_audit"

    id = Column(Integer, primary_key=True)
    name = Column(String(50))
    creator_user_id = Column(Integer)  # Audit field
    last_modifier_user_id = Column(Integer)  # Audit field


class ModelWithoutAuditFields(Base):
    """Test model without audit trail fields."""

    __tablename__ = "kwik_test_model_without_audit"

    id = Column(Integer, primary_key=True)
    name = Column(String(50))


class _CreateSchema(BaseModel):
    """Test create schema."""

    name: str


class _UpdateSchema(BaseModel):
    """Test update schema."""

    name: str | None = None


class _AuditedCRUD(AutoCRUD[UserCtx, ModelWithAuditFields, _CreateSchema, _UpdateSchema, int]):
    """CRUD for the model with audit trail fields."""


def _recording_add(session: KwikAsyncSession, added: list[set[str]]) -> Mock:
    """Return a stand-in for `session.add` that records the attributes each object has when added, then adds it."""
    real_add = session.add

    def add(instance: object) -> None:
        added.append(set(vars(instance)))
        real_add(instance)

    return Mock(side_effect=add)


class TestAutoCRUDValidation:
    """Test AutoCRUD context validation."""

    def test_autocrud_with_audit_fields_and_userctx_succeeds(self) -> None:
        """Test that models with audit fields work with UserCtx."""

        class ValidCRUD(AutoCRUD[UserCtx, ModelWithAuditFields, _CreateSchema, _UpdateSchema, int]):
            pass

        # Should not raise any exception
        crud = ValidCRUD()
        assert crud.record_creator_user_id is True
        assert crud.record_modifier_user_id is True

    def test_autocrud_with_audit_fields_and_nouserctx_fails(self) -> None:
        """Test that models with audit fields fail with NoUserCtx."""
        with pytest.raises(  # noqa: PT012
            ValueError,
            match=r"Model ModelWithAuditFields has audit trail fields.*but Context parameter is NoUserCtx",
        ):

            class InvalidCRUD(AutoCRUD[NoUserCtx, ModelWithAuditFields, _CreateSchema, _UpdateSchema, int]):
                pass

            InvalidCRUD()

    def test_autocrud_without_audit_fields_and_nouserctx_succeeds(self) -> None:
        """Test that models without audit fields work with NoUserCtx."""

        class ValidCRUD(AutoCRUD[NoUserCtx, ModelWithoutAuditFields, _CreateSchema, _UpdateSchema, int]):
            pass

        # Should not raise any exception
        crud = ValidCRUD()
        assert crud.record_creator_user_id is False
        assert crud.record_modifier_user_id is False

    def test_autocrud_without_audit_fields_and_userctx_succeeds(self) -> None:
        """Test that models without audit fields also work with UserCtx."""

        class ValidCRUD(AutoCRUD[UserCtx, ModelWithoutAuditFields, _CreateSchema, _UpdateSchema, int]):
            pass

        # Should not raise any exception
        crud = ValidCRUD()
        assert crud.record_creator_user_id is False
        assert crud.record_modifier_user_id is False

    def test_autocrud_with_only_creator_field_requires_userctx(self) -> None:
        """Test that having only creator_user_id field requires UserCtx."""

        class ModelWithOnlyCreator(_LocalBase):
            __tablename__ = "kwik_test_model_with_only_creator"

            id = Column(Integer, primary_key=True)
            name = Column(String(50))
            creator_user_id = Column(Integer)  # Only creator field

        with pytest.raises(  # noqa: PT012
            ValueError,
            match=r"Model ModelWithOnlyCreator has audit trail fields.*but Context parameter is NoUserCtx",
        ):

            class InvalidCRUD(AutoCRUD[NoUserCtx, ModelWithOnlyCreator, _CreateSchema, _UpdateSchema, int]):
                pass

            InvalidCRUD()

    def test_autocrud_with_only_modifier_field_requires_userctx(self) -> None:
        """Test that having only last_modifier_user_id field requires UserCtx."""

        class ModelWithOnlyModifier(_LocalBase):
            __tablename__ = "kwik_test_model_with_only_modifier"

            id = Column(Integer, primary_key=True)
            name = Column(String(50))
            last_modifier_user_id = Column(Integer)  # Only modifier field

        with pytest.raises(  # noqa: PT012
            ValueError,
            match=r"Model ModelWithOnlyModifier has audit trail fields.*but Context parameter is NoUserCtx",
        ):

            class InvalidCRUD(AutoCRUD[NoUserCtx, ModelWithOnlyModifier, _CreateSchema, _UpdateSchema, int]):
                pass

            InvalidCRUD()

    def test_sort_query_invalid_field(self) -> None:
        """Test sort_query function with invalid field name."""
        mock_sort = [("invalid_field", "asc")]
        stmt = select(ModelWithoutAuditFields)

        with pytest.raises(ValueError, match=r"^Invalid sort field 'invalid_field'$"):
            sort_query(model=ModelWithoutAuditFields, stmt=stmt, sort=mock_sort)

    def test_sort_query_orders_by_each_pair(self) -> None:
        """Test sort_query adds one ORDER BY term per pair, in order and direction."""
        stmt = select(ModelWithoutAuditFields)

        sorted_stmt = sort_query(model=ModelWithoutAuditFields, stmt=stmt, sort=[("name", "desc"), ("id", "asc")])

        order_by = str(sorted_stmt).split("ORDER BY", 1)[1].strip()
        assert order_by == "kwik_test_model_without_audit.name DESC, kwik_test_model_without_audit.id ASC"

    def test_sort_query_is_exported_from_kwik_crud(self) -> None:
        """Test sort_query is part of the public kwik.crud API."""
        assert kwik.crud.sort_query is sort_query
        assert "sort_query" in kwik.crud.__all__

    async def test_get_multi_invalid_filter_field(self, no_user_context: NoUserCtx) -> None:
        """Test get_multi with invalid filter field."""

        class TestCRUD(AutoCRUD[NoUserCtx, ModelWithoutAuditFields, _CreateSchema, _UpdateSchema, int]):
            pass

        crud = TestCRUD()

        with pytest.raises(ValueError, match=r"^Invalid filter field 'invalid_field'$"):
            await crud.get_multi(context=no_user_context, invalid_field="test")

    async def test_get_multi_invalid_sort_field(self, no_user_context: NoUserCtx) -> None:
        """Test get_multi with invalid sort field."""

        class TestCRUD(AutoCRUD[NoUserCtx, ModelWithoutAuditFields, _CreateSchema, _UpdateSchema, int]):
            pass

        crud = TestCRUD()
        mock_sort = [("invalid_field", "asc")]

        with pytest.raises(ValueError, match=r"^Invalid sort field 'invalid_field'$"):
            await crud.get_multi(context=no_user_context, sort=mock_sort)

    def test_autocrud_empty_generic_args(self) -> None:
        """Test AutoCRUD constructor with empty generic args."""

        class TestCRUDEmptyArgs(AutoCRUD):
            def __init__(self) -> None:
                # Simulate empty args scenario
                self.__orig_bases__ = (AutoCRUD,)  # No generic args
                super().__init__()

        parameters = r"AutoCRUD\[Context, Model, CreateSchema, UpdateSchema, PrimaryKeyType\]$"
        with pytest.raises(ValueError, match=f"Model type must be specified via generic type parameters: {parameters}"):
            TestCRUDEmptyArgs()

    async def test_get_multi_model_without_primary_key(self, no_user_context: NoUserCtx) -> None:
        """Test get_multi with model that has no primary key columns."""

        class TestCRUD(AutoCRUD[NoUserCtx, ModelWithoutAuditFields, _CreateSchema, _UpdateSchema, int]):
            pass

        crud = TestCRUD()

        # Mock the inspect function to return no primary key columns
        with patch("kwik.crud.autocrud.inspect") as mock_inspect:
            # Mock empty primary key columns to test the branch
            mock_pk = Mock()
            mock_pk.__iter__ = Mock(return_value=iter([]))  # Empty primary key
            mock_inspect.return_value.primary_key = mock_pk

            # This should work but won't add default ordering since there are no PK columns
            count, results = await crud.get_multi(context=no_user_context)
            assert count == 0
            assert results == []

    async def test_create_with_audit_fields_no_user(self, session: KwikAsyncSession) -> None:
        """Test create with audit fields but context.user is None."""
        crud = _AuditedCRUD()

        # A context with user=None, on the test's session, whose `add` records what it is given
        added: list[set[str]] = []
        context = Context(session=session, user=None)

        schema = _CreateSchema(name="test")
        with patch.object(session, "add", _recording_add(session, added)) as mock_add:
            created = await crud.create(obj_in=schema, context=context)  # type: ignore[arg-type]

        # Verify that the create method was called but audit field was not set
        mock_add.assert_called_once()
        # The field should not have been added to the object data since user is None
        assert "creator_user_id" not in added[0]
        assert created.creator_user_id is None

    async def test_update_with_audit_fields_no_user(self, session: KwikAsyncSession) -> None:
        """Test update with audit fields but context.user is None."""
        crud = _AuditedCRUD()

        # An existing row
        existing_obj = ModelWithAuditFields(name="existing")
        session.add(existing_obj)
        await session.flush()

        # A context with user=None, on the test's session, whose `add` records what it is given
        added: list[set[str]] = []
        context = Context(session=session, user=None)

        schema = _UpdateSchema(name="updated")
        with patch.object(session, "add", _recording_add(session, added)) as mock_add:
            result = await crud.update(entity_id=existing_obj.id, obj_in=schema, context=context)  # type: ignore[arg-type]

        # Verify that the audit fields are not set when user is None
        mock_add.assert_called_once()
        assert result.name == "updated"
        # Check that last_modifier_user_id was not updated since user is None
        assert result.last_modifier_user_id is None


async def test_create_and_update_record_the_acting_user(admin_context: UserCtx, admin_user: User) -> None:
    """With a user in the context, `create` records it as the creator and `update` as the last modifier."""
    crud = _AuditedCRUD()

    created = await crud.create(obj_in=_CreateSchema(name="audited"), context=admin_context)
    assert created.creator_user_id == admin_user.id
    assert created.last_modifier_user_id is None

    updated = await crud.update(entity_id=created.id, obj_in=_UpdateSchema(name="renamed"), context=admin_context)
    assert updated.creator_user_id == admin_user.id
    assert updated.last_modifier_user_id == admin_user.id


class _OwnedCRUD[Model: Base](AutoCRUD[NoUserCtx, Model, _CreateSchema, _UpdateSchema, int]):
    """A base class whose context has no user."""


def test_a_model_with_audit_fields_needs_a_user_through_a_base_class() -> None:
    """The context counts that the base class gives."""

    class TestCRUD(_OwnedCRUD[ModelWithAuditFields]):
        pass

    with pytest.raises(ValueError, match="Use UserCtx as the first generic parameter"):
        TestCRUD()


class _Listed(_LocalBase):
    """A model with every kind of attribute that a list can be filtered by, and a relationship."""

    __tablename__ = "kwik_test_listed"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50))
    label = synonym("name")
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("kwik_test_listed.id"))
    parent: Mapped[_Listed | None] = relationship(remote_side="_Listed.id")

    @hybrid_property
    def shouted(self) -> str:
        """Return the name in capitals."""
        return self.name.upper()


_Listed.length = column_property(func.length(_Listed.name))
_Listed.lowered = func.lower(_Listed.name)


def _crud_of_listed(*allowed: str) -> AutoCRUD:
    """Return a CRUD object for `_Listed` whose lists allow these fields."""

    class ListedCRUD(AutoCRUD[NoUserCtx, _Listed, _CreateSchema, _UpdateSchema, int]):
        list_allowed_fields: ClassVar[set[str]] = set(allowed)

    return ListedCRUD()


def test_every_attribute_that_a_statement_can_compare_is_allowed() -> None:
    """Columns, column properties, synonyms, hybrids and plain expressions can be filtered by, and so be named."""
    _crud_of_listed("id", "name", "length", "label", "shouted", "lowered")


@pytest.mark.parametrize("wrong", ["nmae", "parent", "metadata"])
def test_an_allowed_field_that_the_model_cannot_be_filtered_by_is_refused(wrong: str) -> None:
    """The mistake shows when the CRUD object is made, and not as an error 500 of the first client that uses it."""
    with pytest.raises(ValueError, match=rf"ListedCRUD.*'{wrong}'.*_Listed"):
        _crud_of_listed("name", wrong)


def test_the_check_of_the_allowed_fields_needs_no_other_model() -> None:
    """A CRUD object is made at import, when a model that a relationship names may not be imported yet."""

    class LonelyBase(DeclarativeBase):
        pass

    class Lonely(LonelyBase):
        __tablename__ = "kwik_test_lonely"

        id: Mapped[int] = mapped_column(primary_key=True)
        friend_id: Mapped[int] = mapped_column(ForeignKey("kwik_test_friend.id"))
        friend = relationship("NotImportedYet")

    class LonelyCRUD(AutoCRUD[NoUserCtx, Lonely, _CreateSchema, _UpdateSchema, int]):
        list_allowed_fields: ClassVar[set[str]] = {"id", "friend_id"}

    LonelyCRUD()
