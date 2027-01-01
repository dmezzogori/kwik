"""Test AutoCRUD context validation functionality."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar
from unittest.mock import Mock, patch

import pytest
from pydantic import BaseModel
from sqlalchemy import JSON, Column, Enum, ForeignKey, Integer, String, Text, TypeDecorator, func, literal, select
from sqlalchemy.dialects.postgresql import CITEXT
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, aliased, column_property, mapped_column, relationship, synonym

import kwik.crud
from kwik.crud import Context
from kwik.crud.autocrud import AutoCRUD, sort_query
from kwik.crud.context import MaybeUserCtx, NoUserCtx, UserCtx
from kwik.dependencies import NoUserContext, UserContext
from kwik.models import Base, UserColumns
from tests.app_models import User

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement

    from kwik.database import KwikAsyncSession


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


type _AppCtx = Context[User]
type _AppMaybeCtx = Context[User | None]
type _CtxOf[U: UserColumns | None] = Context[U]
type _AnyUser = User


@dataclass(slots=True, frozen=True)
class _TenantContext[U: UserColumns | None](Context[U]):
    """A context of an application, with something besides."""


class _AuditedFor[Ctx: Context](AutoCRUD[Ctx, ModelWithAuditFields, _CreateSchema, _UpdateSchema, int]):
    """A base class that leaves the context open."""


class _AuditedBy[U: UserColumns | None](AutoCRUD[Context[U], ModelWithAuditFields, _CreateSchema, _UpdateSchema, int]):
    """A base class that leaves the user of the context open."""


@pytest.mark.parametrize(
    "context",
    [
        UserCtx,
        Context[UserColumns],
        Context[User],
        Context[_AnyUser],
        _AppCtx,
        _CtxOf[User],
        UserContext,
        _TenantContext[User],
    ],
    ids=["kwiks", "columns", "own", "own_by_a_name", "alias", "alias_with_a_parameter", "dependency", "derived"],
)
def test_a_context_whose_user_cannot_be_none_fits_a_model_with_audit_fields(context: Any) -> None:  # noqa: ANN401 - a type
    """Whatever class with kwik's columns it has, and whatever name an application gives it."""

    class Directly(AutoCRUD[context, ModelWithAuditFields, _CreateSchema, _UpdateSchema, int]):
        """It names the context itself."""

    class Through(_AuditedFor[context]):
        """It names the context for a base class."""

    assert Directly().record_creator_user_id
    assert Through().record_creator_user_id


@pytest.mark.parametrize(
    "context",
    [
        Context,
        NoUserCtx,
        MaybeUserCtx,
        Context[None],
        Context[User | None],
        Context[Any],
        _AppMaybeCtx,
        _CtxOf[None],
        NoUserContext,
        _TenantContext,
        _TenantContext[User | None],
    ],
    ids=[
        "open",
        "kwiks_without_a_user",
        "kwiks_with_or_without_one",
        "none",
        "own_or_none",
        "any",
        "alias",
        "alias_with_a_parameter",
        "dependency",
        "derived_and_open",
        "derived",
    ],
)
def test_a_context_whose_user_may_be_none_does_not_fit_a_model_with_audit_fields(context: Any) -> None:  # noqa: ANN401 - a type
    """There would be nobody to write into the audit columns."""

    class Directly(AutoCRUD[context, ModelWithAuditFields, _CreateSchema, _UpdateSchema, int]):
        """It names the context itself."""

    class Through(_AuditedFor[context]):
        """It names the context for a base class."""

    for crud in (Directly, Through):
        with pytest.raises(ValueError, match="Use UserCtx as the first generic parameter"):
            crud()


def test_a_base_class_that_leaves_the_user_open() -> None:
    """The class of the user reaches the context, and without one the user may be None."""

    class Fits(_AuditedBy[User]):
        """It says that there is a user."""

    class DoesNotFit(_AuditedBy[User | None]):
        """It says that there may be none."""

    assert Fits().record_creator_user_id
    for crud in (DoesNotFit, _AuditedBy):
        with pytest.raises(ValueError, match="but Context parameter is Context"):
            crud()


def test_a_model_without_audit_fields_takes_every_context() -> None:
    """Its context is not looked at, so it may also name a class that is imported for type checkers only."""
    type Unreadable = Context[NotImported]  # noqa: F821

    for context in (Context, NoUserCtx, MaybeUserCtx, _AppMaybeCtx, Unreadable):

        class Plain(AutoCRUD[context, ModelWithoutAuditFields, _CreateSchema, _UpdateSchema, int]):
            """It has nobody to name."""

        assert not Plain().record_creator_user_id


class _Repository[Model: Base](AutoCRUD[UserCtx, Model, _CreateSchema, _UpdateSchema, int]):
    """A base class of an application for all of its models."""


class _AuditedRepository[Model: ModelWithAuditFields](_Repository[Model]):
    """A base class for one model, and for those that are derived from it."""


class _DefaultRepository[Model: Base = ModelWithoutAuditFields](_Repository[Model]):
    """A base class for every model, and for one of them when nobody names another."""


def test_the_model_of_a_class_that_names_none() -> None:
    """It is what a type checker takes too: the default of the parameter, or else its bound."""

    class Derived(_AuditedRepository):
        """It names no model either."""

    assert _AuditedRepository().model is ModelWithAuditFields
    assert Derived().model is ModelWithAuditFields
    assert _DefaultRepository().model is ModelWithoutAuditFields


def test_a_bound_that_is_no_model_is_no_answer() -> None:
    """`Base` says nothing, and neither does an abstract class."""

    class Named(Base):
        """What several models have."""

        __abstract__ = True

    class NamedRepository[Model: Named](_Repository[Model]):
        """A base class for those models."""

    for crud in (_Repository, NamedRepository):
        with pytest.raises(ValueError, match="Model type must be specified via generic type parameters"):
            crud()


def test_a_model_that_is_named_comes_before_a_bound() -> None:
    """Also when a base class that names none comes first."""

    class Both(_AuditedRepository, _Repository[ModelWithoutAuditFields]):
        """The second base class names a model."""

    assert Both().model is ModelWithoutAuditFields


class _SpecialModel(ModelWithAuditFields):
    """A model derived from the bound of `_AuditedRepository`, with the same table."""


class _Linked[First: ModelWithAuditFields, Model: Base = First](_Repository[Model]):
    """A base class whose second parameter is the first one when nobody names it."""


class _After[*Others, Model: Base](_Repository[Model]):
    """A base class that takes any number of types before its model."""


class _Before[Model: Base, *Others](_Repository[Model]):
    """A base class that takes any number of types after its model."""


class _PassedOn[*Others, Model: Base](_After[*Others, Model]):
    """A base class that hands all of them on."""


type _Named[Model: Base] = Model


@pytest.mark.parametrize(
    "base",
    [
        _Linked[_SpecialModel],
        _After[int, ModelWithoutAuditFields, _SpecialModel],
        _After[_SpecialModel],
        _Before[_SpecialModel, int, ModelWithoutAuditFields],
        _PassedOn[int, str, _SpecialModel],
        _Repository[_Named[_SpecialModel]],
    ],
    ids=["default_of_a_parameter", "after_two", "after_none", "before_two", "passed_on", "alias"],
)
def test_the_model_reaches_the_class_through_every_kind_of_parameter(base: Any) -> None:  # noqa: ANN401 - a type
    """It is the one that a type checker finds there."""

    class Derived(base):
        """It names the model for a base class."""

    assert Derived().model is _SpecialModel


def test_a_default_that_is_a_parameter_nobody_names() -> None:
    """It is the bound of that one then."""
    assert _Linked().model is ModelWithAuditFields


@dataclass(slots=True, frozen=True)
class _LinkedContext[First: UserColumns | None, U: UserColumns | None = First](Context[U]):
    """A context whose user is its first parameter when nobody names the second."""


@dataclass(slots=True, frozen=True)
class _ContextAfter[*Others, U: UserColumns | None](Context[U]):
    """A context that takes any number of types before its user."""


type _LinkedCtx[First: UserColumns | None, U: UserColumns | None = First] = Context[U]


class _AuditedWithDefault[First, Ctx: Context = Context[First]](_AuditedFor[Ctx]):
    """A base class whose context is made of its first parameter."""


@pytest.mark.parametrize(
    ("fits", "does_not_fit"),
    [
        (_AuditedFor[_LinkedContext[User]], _AuditedFor[_LinkedContext[User | None]]),
        (_AuditedFor[_LinkedCtx[User]], _AuditedFor[_LinkedCtx[None]]),
        (_AuditedFor[_ContextAfter[int, None, User]], _AuditedFor[_ContextAfter[int, User, None]]),
        (_AuditedWithDefault[User], _AuditedWithDefault[None]),
    ],
    ids=["default_of_a_parameter", "alias", "after_two", "default_with_a_parameter_inside"],
)
def test_the_user_reaches_the_context_through_every_kind_of_parameter(fits: Any, does_not_fit: Any) -> None:  # noqa: ANN401 - types
    """So a context whose user may be None is not taken for one that has a user, nor the other way round."""

    class Fits(fits):
        """There is a user."""

    class DoesNotFit(does_not_fit):
        """There may be none."""

    assert Fits().record_creator_user_id
    with pytest.raises(ValueError, match="Use UserCtx as the first generic parameter"):
        DoesNotFit()


def test_an_alias_with_too_few_types_is_refused() -> None:
    """Python lets them pass, and nobody knows which parameter got which."""
    type Two[First, U: UserColumns | None] = Context[U]

    class Derived(_AuditedFor[Two[User]]):
        """It leaves out the user."""

    with pytest.raises(TypeError, match=rf"Two\[.*{User.__name__}\] does not name every type that Two needs"):
        Derived()


def test_a_model_that_is_no_class_is_refused() -> None:
    """A name in quotes is one: the error has the class, and what to write."""

    class Quoted(_Repository["ModelWithAuditFields"]):
        """It names the model in quotes."""

    with pytest.raises(ValueError, match=r"Quoted names ForwardRef\('ModelWithAuditFields'.* write the class itself"):
        Quoted()


def test_brackets_without_a_class_statement() -> None:
    """Python tells an object its brackets after `__init__`, so one that has missed another model is refused."""
    assert _AuditedRepository[ModelWithAuditFields]().model is ModelWithAuditFields

    made = _AuditedRepository[_SpecialModel]()
    for _ in range(2):
        with pytest.raises(TypeError, match=r"_SpecialModel.*ModelWithAuditFields.*class .*\(_AuditedRepository\["):
            _ = made.model


async def test_the_first_use_of_an_object_that_has_missed_its_brackets(admin_context: UserCtx) -> None:
    """No method works with the other class before somebody looks at `model`."""
    made = _AuditedRepository[_SpecialModel]()

    with pytest.raises(TypeError, match="write a class statement"):
        await made.get(entity_id=1, context=admin_context)
    with pytest.raises(TypeError, match="write a class statement"):
        await made.create(obj_in=_CreateSchema(name="a"), context=admin_context)


def test_a_context_in_brackets_without_a_class_statement() -> None:
    """A context that does not fit the model is missed in the same way."""

    class Open[Ctx: Context = UserCtx](_AuditedFor[Ctx]):
        """A base class with a context for those that name none."""

    assert Open[_AppCtx]().model is ModelWithAuditFields
    with pytest.raises(TypeError, match="write a class statement"):
        _ = Open[NoUserCtx]().model


class _Replaces[Kind](_Repository[ModelWithAuditFields]):
    """A base class that sets its model itself, and whose parameter is about something else."""

    def __init__(self) -> None:
        """Work with another class than the one that is named."""
        super().__init__()
        self.model = _SpecialModel


class _Handed[Model: Base](_Repository[Model]):
    """A base class that names no model, and works with the one that it is given."""

    def __init__(self, model: type[Model]) -> None:
        """Take the model."""
        self.model = model


def test_a_class_that_sets_its_model_itself_may_have_brackets() -> None:
    """The brackets are compared with what the class says without them, and not with what its `__init__` has set."""
    assert _Replaces[int]().model is _SpecialModel
    assert _Handed[_SpecialModel](_SpecialModel).model is _SpecialModel
    assert _Handed[ModelWithAuditFields](_SpecialModel).model is _SpecialModel


def test_brackets_that_name_the_model_that_the_object_was_given() -> None:
    """They hold, although the class says something else without them."""

    class WithDefault[Model: Base = ModelWithoutAuditFields](_Handed[Model]):
        """It names a model for those that name none."""

    assert WithDefault[_SpecialModel](_SpecialModel).model is _SpecialModel
    with pytest.raises(TypeError, match="write a class statement"):
        _ = WithDefault[_SpecialModel](ModelWithAuditFields).model


def test_the_model_is_an_attribute_like_every_other() -> None:
    """A class has none, and that of an object can be replaced and put back."""
    crud = _AuditedCRUD()

    assert not hasattr(_AuditedCRUD, "model")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(crud, "model", _SpecialModel)
        assert crud.model is _SpecialModel
    assert crud.model is ModelWithAuditFields
    del crud.model
    assert not hasattr(crud, "model")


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

    @shouted.inplace.expression
    @classmethod
    def _shouted(cls) -> ColumnElement[str]:
        """Return the same in a statement."""
        return func.upper(cls.name)

    @property
    def initial(self) -> str:
        """Return the first letter of the name."""
        return self.name[:1]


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


def _crud_with_lists(**attributes: object) -> AutoCRUD:
    """Return a CRUD object for `_Listed` that has these attributes."""

    class ListedCRUD(AutoCRUD[NoUserCtx, _Listed, _CreateSchema, _UpdateSchema, int]):
        pass

    for name, value in attributes.items():
        setattr(ListedCRUD, name, value)
    return ListedCRUD()


_LENGTH = func.length(_Listed.name, type_=Integer)


def test_what_an_expression_of_a_list_can_be() -> None:
    """A column under another name, a hybrid, a function and a subquery; without a type if clients do not use it."""
    parent = aliased(_Listed)
    _crud_with_lists(
        list_allowed_fields={"name", "title", "loud", "size", "parent_name"},
        list_expressions={
            "title": _Listed.name,
            "loud": _Listed.shouted + literal("!", String),
            "size": _LENGTH,
            "parent_name": select(parent.name).where(parent.id == _Listed.parent_id).scalar_subquery(),
            "position": func.row_number().over(),
            "untyped": func.reverse(_Listed.name),
            "described": _LENGTH,
        },
        list_default_sort=[("untyped", "asc"), ("shouted", "desc"), ("label", "asc"), ("length", "asc")],
    )


@pytest.mark.parametrize("name", ["id", "label", "shouted", "parent", "length", "lowered"])
def test_an_expression_with_the_name_of_an_attribute_is_refused(name: str) -> None:
    """One name would mean two values."""
    with pytest.raises(ValueError, match=rf"ListedCRUD\.list_expressions.*'{name}'.*_Listed"):
        _crud_with_lists(list_expressions={name: _LENGTH})


def test_an_expression_can_have_the_name_of_a_python_property() -> None:
    """The response may show under this name what the list is sorted by, and no statement can use the property."""
    _crud_with_lists(list_allowed_fields={"initial"}, list_expressions={"initial": _LENGTH})


@pytest.mark.parametrize("name", ["skip", "limit", "sort", "search", "context", "self", "two words", "a-b", ""])
def test_an_expression_that_no_client_could_name_is_refused(name: str) -> None:
    """The names of the parameters of a list, and what the sorting of a request cannot contain."""
    with pytest.raises(ValueError, match=rf"ListedCRUD\.list_expressions.*'{name}'"):
        _crud_with_lists(list_expressions={name: _LENGTH})


@pytest.mark.parametrize(
    "wrong", ["name", _Listed.parent, select(_Listed.name), None], ids=["text", "relationship", "select", "none"]
)
def test_an_expression_that_is_none_is_refused(wrong: object) -> None:
    """A select needs `scalar_subquery()` to be a value."""
    with pytest.raises(ValueError, match=r"ListedCRUD\.list_expressions.*'other'.*scalar_subquery"):
        _crud_with_lists(list_expressions={"other": wrong})


def test_an_expression_for_clients_needs_a_type() -> None:
    """Without one the value of a filter would reach PostgreSQL as a text, which is an error 500 for a number."""
    with pytest.raises(ValueError, match=r"ListedCRUD\.list_expressions.*'size'.*type_="):
        _crud_with_lists(list_allowed_fields={"size"}, list_expressions={"size": func.length(_Listed.name)})


@pytest.mark.parametrize("name", ["nmae", "parent"])
def test_a_default_order_by_an_unknown_field_is_refused(name: str) -> None:
    """As an allowed field."""
    with pytest.raises(ValueError, match=rf"ListedCRUD\.list_default_sort.*'{name}'.*_Listed"):
        _crud_with_lists(list_default_sort=[("name", "asc"), (name, "asc")])


@pytest.mark.parametrize("wrong", [("name", "up"), ("name", "DESC"), ("name",), "name"])
def test_a_default_order_without_a_direction_is_refused(wrong: object) -> None:
    """The last one is what a comma that is missing gives: `(("name", "asc"))`."""
    with pytest.raises(ValueError, match=r"ListedCRUD\.list_default_sort.*'asc' or 'desc'"):
        _crud_with_lists(list_default_sort=(wrong,))


def test_what_a_search_can_look_in() -> None:
    """Texts, and whatever has no known type: a hybrid is not read, and a type of one's own may be a text."""

    class Trimmed(TypeDecorator[str]):
        impl = String
        cache_ok = True

    _crud_with_lists(
        list_expressions={
            "typed": func.lower(_Listed.name, type_=Text),
            "untyped": func.lower(_Listed.name),
            "trimmed": func.lower(_Listed.name, type_=Trimmed),
            "folded": func.lower(_Listed.name, type_=CITEXT),
            "varied": func.lower(_Listed.name, type_=JSON().with_variant(Text(), "postgresql")),
        },
        list_search_fields=("name", "label", "shouted", "lowered", "typed", "untyped", "trimmed", "folded", "varied"),
    )


@pytest.mark.parametrize("name", ["nmae", "parent"])
def test_a_search_in_an_unknown_field_is_refused(name: str) -> None:
    """As an allowed field."""
    with pytest.raises(ValueError, match=rf"ListedCRUD\.list_search_fields names '{name}'.*_Listed"):
        _crud_with_lists(list_search_fields=("name", name))


def test_the_fields_to_search_in_are_no_text() -> None:
    """The comma of a tuple with one field is easy to forget."""
    with pytest.raises(ValueError, match=r"ListedCRUD\.list_search_fields is the text 'name'.*\('name',\)"):
        _crud_with_lists(list_search_fields="name")


def test_the_expressions_of_a_class_that_has_none_cannot_be_changed() -> None:
    """They are those of every other class too."""
    with pytest.raises(TypeError):
        AutoCRUD.list_expressions["size"] = _LENGTH  # type: ignore[index]


@pytest.mark.parametrize("name", ["id", "size", "kind", "moment"])
def test_a_search_in_what_is_no_text_is_refused(name: str) -> None:
    """PostgreSQL has no such search in a number or an enum, and the error says how to get a text."""
    expressions = {
        "size": _LENGTH,
        "kind": literal("a", Enum("a", "b", name="kwik_test_kind")),
        "moment": func.now(),
    }
    with pytest.raises(ValueError, match=rf"ListedCRUD\.list_search_fields names '{name}'.*cast"):
        _crud_with_lists(list_expressions=expressions, list_search_fields=(name,))


def test_the_check_of_the_allowed_fields_needs_no_other_model() -> None:
    """A CRUD object is made at import, when a model that a relationship names may not be imported yet."""

    class LonelyBase(DeclarativeBase):
        pass

    class Lonely(LonelyBase):
        __tablename__ = "kwik_test_lonely"

        id: Mapped[int] = mapped_column(primary_key=True)
        friend_id: Mapped[int] = mapped_column(ForeignKey("kwik_test_friend.id"))
        friend = relationship("NotImportedYet")

        @hybrid_property
        def friend_name(self) -> str:
            """Return the name of the friend."""
            return self.friend.name

        @friend_name.inplace.expression
        @classmethod
        def _friend_name(cls) -> ColumnElement[str]:
            """Read the other model, which is not there."""
            return cls.friend.property.mapper.class_.name

    class LonelyCRUD(AutoCRUD[NoUserCtx, Lonely, _CreateSchema, _UpdateSchema, int]):
        list_allowed_fields: ClassVar[set[str]] = {"id", "friend_id", "friend_name", "number"}
        list_expressions: ClassVar[dict[str, Any]] = {"number": Lonely.friend_id}
        list_default_sort = (("friend_name", "asc"),)
        list_search_fields = ("friend_name",)

    with pytest.raises(InvalidRequestError, match="NotImportedYet"):
        _ = Lonely.friend_name

    LonelyCRUD()
