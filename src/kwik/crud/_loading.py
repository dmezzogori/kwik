"""
Explicit-loading helpers the CRUD classes share.

`roles_with_user_count` reads roles with their current ``user_count``. The count is a deferred column property, and a
select that undefers it does not overwrite the value a role the session already holds has loaded; with
``populate_existing`` it would, but that also unloads the collections the role has loaded. So the count is selected
next to each role, in the same statement, and set on the role as loaded.

`reload_loaded` loads a relationship again after a change to the rows behind it, only when it is loaded.

`read_again` reads one row of which the session may hold the object, as `held_object` finds it. ``populate_existing``
would give that object the values of the database too, but it also reads every other row again that the options reach,
and unloads what those have loaded. So the object forgets what it has loaded, by `loaded_of`, and the statement loads
it like any other attribute that is missing.

`options_of` gives the options for lists of the class for the rows that another one reads: `crud_roles` lists users, and
`crud_users` roles. They are asked for at each read, since a test may replace the object.

`limits` and `with_conditions` are for `filtered`, whose statement says in ``WHERE`` what the criteria say.

`tuple_of_options` and `criteria_of` are for options that somebody has given, `forget_collections` and
`criteria_count_in_relationships` for a deletion, which goes by the rows behind the relationships of its row. The latter
is for each refresh of a relationship too, and with `replaced_by` and `read_whole` for an update that replaces such
rows.
"""

from collections.abc import Collection, Iterable
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from sqlalchemy import Select, event, inspect, literal, select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.associationproxy import AssociationProxy
from sqlalchemy.orm import LoaderCriteriaOption, RelationshipDirection, selectinload
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.collections import collection_adapter
from sqlalchemy.sql.selectable import FromGrouping, Join

from kwik._parts import PARTS
from kwik._sqlalchemy_private import is_flushing, limited_class
from kwik.database import _session_itself
from kwik.models._registry import declared

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator, Sequence

    from sqlalchemy import ColumnElement, FromClause
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.orm import InstrumentedAttribute, ORMExecuteState, Session, SessionTransaction
    from sqlalchemy.sql.base import ExecutableOption
    from sqlalchemy.types import TypeEngine

    from kwik.models import RoleColumns
    from kwik.models.base import Base

__all__ = [
    "criteria_count_in_relationships",
    "criteria_of",
    "forget_collections",
    "held_object",
    "limits",
    "loaded_of",
    "one_or_none",
    "options_of",
    "read_again",
    "read_whole",
    "reload_loaded",
    "replaced_by",
    "roles_with_user_count",
    "tables_of",
    "tuple_of_options",
    "with_conditions",
]

_USER_COUNT = "user_count"
# The execution option by which `read_again` knows its statement.
_READ_AGAIN = "kwik_read_again"


def one_or_none[T](objects: Sequence[T]) -> T | None:
    """
    Return the only object of `objects`, or None when there is none.

    Raises:
        MultipleResultsFound: If there is more than one, as ``Result.one_or_none`` does.

    """
    if len(objects) > 1:
        msg = "Multiple rows were found when one or none was required"
        raise MultipleResultsFound(msg)
    return objects[0] if objects else None


def tuple_of_options(options: Iterable[ExecutableOption]) -> tuple[ExecutableOption, ...]:
    """
    Return loader options that a class or a call has given, whatever gives them one after the other.

    Raises:
        TypeError: If it is none of that, as an option alone

    """
    if not isinstance(options, Iterable):
        got = type(options).__name__
        msg = f"loader options come in a tuple, also a single one: (selectinload(...),), and this is a {got}"
        raise TypeError(msg)
    return tuple(options)


def criteria_of(options: Sequence[ExecutableOption]) -> tuple[LoaderCriteriaOption, ...]:
    """Return those of `options` that say which rows there are, as ``with_loader_criteria`` does, and load nothing."""
    return tuple(option for option in options if isinstance(option, LoaderCriteriaOption))


def limits(criteria: LoaderCriteriaOption, model: type) -> bool:
    """
    Return whether `criteria` limit the rows of `model`: whether it is their class or is derived from it.

    Not the other way round: a condition on a subclass would join its table to that of `model` crosswise.
    """
    limited = limited_class(criteria)
    return limited is not None and issubclass(model, limited)


def _sides_of(from_clauses: Iterable[FromClause]) -> set[FromClause]:
    """Return what `from_clauses` are, with the two sides of each join in place of the join."""
    found: set[FromClause] = set()
    waiting = list(from_clauses)
    while waiting:
        each = waiting.pop()
        if isinstance(each, Join):
            waiting += [each.left, each.right]
        elif isinstance(each, FromGrouping):  # the join of a class with two tables, as a side of another join
            waiting.append(each.element)
        else:
            found.add(each)
    return found


def tables_of(statement: Select[*tuple[Any, ...]]) -> set[FromClause]:
    """
    Return the tables from which `statement` itself selects, also within its joins.

    What is behind an alias or a subquery is not among them. A class may be mapped to a subquery, which is then one of
    them as a table would be.

    For a collection that is loaded by a join, SQLAlchemy may put the statement into a subquery of itself, as with a
    ``LIMIT`` or a ``DISTINCT``. So the look is at a select of the columns alone, which loads no collection, and of a
    ``1``, since a text is no column.
    """
    return _sides_of(statement.with_only_columns(literal(1), *statement.selected_columns).get_final_froms())


def with_conditions[*Selected](
    statement: Select[*Selected], model: type[Base], conditions: Sequence[ColumnElement[bool]], *, caller: str
) -> Select[*Selected]:
    """
    Return `statement` with `conditions`, which are on the rows of `model`, in ``WHERE``.

    It has to select from `model` itself. With an alias of it alone, or with the model in a subquery alone, a condition
    would join the table of the model crosswise, and every row of what is selected would pass or none. The same holds
    for a condition on a table of a base class that the statement does not select from.

    Raises:
        TypeError: If it cannot have them. The text begins with `caller`, and says what to write

    """
    # Not, for example, a union of two of them, which has no ``WHERE``. As an object, or mypy forgets what is selected.
    if not isinstance(cast("object", statement), Select):
        msg = (
            f"{caller} needs a select, and not for example a union: give it each select of the union, and make the "
            "union of what it returns"
        )
        raise TypeError(msg)
    name, tables = model.__name__, tables_of(statement)
    if not _sides_of([inspect(model).local_table]) <= tables:
        msg = (
            f"{caller} needs a statement that selects from {name} itself, and this one has it only behind an alias or "
            f"in a subquery, or not at all: select from {name} itself, or, without filtered, write the condition for "
            "the alias into where"
        )
        raise TypeError(msg)
    # What the conditions alone would select from, and so join to a statement that does not have it.
    named = tables_of(select(literal(1)).where(*conditions))
    if missing := named - tables:
        tables_named = ", ".join(sorted(map(str, missing)))
        msg = (
            f"{caller} has a criteria on the table {tables_named}, which the statement does not select from, as that "  # noqa: S608 - a message, no SQL
            f"of a base class of {name}: select from {name} itself, as with select_from({name})"
        )
        raise TypeError(msg)
    return statement.where(*conditions)


def options_of(part: str) -> tuple[ExecutableOption, ...]:
    """
    Return the options for a list of the rows of the object that is in use as `part`, as ``"crud_roles"``.

    These are its ``list_options``, or else its ``select_options``, and the criteria of the latter in any case.
    """
    return PARTS[part].current()._options_of_lists()  # noqa: SLF001


async def roles_with_user_count[R: RoleColumns](session: AsyncSession, statement: Select[R]) -> list[R]:
    """
    Run `statement`, a select of roles, and return each role once, with its current ``user_count`` loaded.

    One statement: the count is selected next to each role. A role the session already holds gets the current count,
    and keeps everything else it has loaded as it was.
    """
    rows = (await session.execute(statement.add_columns(declared.Role.user_count))).unique().all()
    for role, user_count in rows:
        set_committed_value(role, _USER_COUNT, user_count)
    return [role for role, _ in rows]


def _criteria_for(instance: Base) -> tuple[LoaderCriteriaOption, ...]:
    """Return the criteria of the object in use for the users, roles or permissions, of which `instance` is one."""
    for model, part in (("User", "crud_users"), ("Role", "crud_roles"), ("Permission", "crud_permissions")):
        if isinstance(instance, getattr(declared, model)):
            options = PARTS[part].current().select_options
            # A mock has another mock there, which says nothing.
            return criteria_of(tuple(options)) if isinstance(options, Collection) else ()
    return ()


async def reload_loaded(session: AsyncSession, instance: Base, attribute: str) -> None:
    """
    Load `attribute` of `instance` again when the session holds the instance with the attribute loaded.

    What the ``select_options`` of its class hide is not loaded, whichever statement has brought the instance.
    """
    if instance in session and attribute not in inspect(instance).unloaded:
        with criteria_count_in_relationships(session, _criteria_for(instance)):
            await session.refresh(instance, [attribute])


def loaded_of(held: object) -> dict[str, Any]:
    """
    Return what an object has loaded, by the names of its columns and relationships, for `set_committed_value`.

    Of a collection these are its items at this moment, since the collection itself may be changed later. One that is
    write-only or dynamic is never loaded: SQLAlchemy only notes there that something was added, and it is left out.
    """
    state = inspect(held)
    relationships = state.mapper.relationships
    loaded = {}
    for name, value in state.dict.items():
        if name in relationships and relationships[name].uselist:
            with suppress(AttributeError):  # no adapter, so no collection
                loaded[name] = list(collection_adapter(value))
        elif name in state.mapper.column_attrs or name in relationships:
            loaded[name] = value
    return loaded


def replaced_by(model: type[Base], names: Iterable[str]) -> dict[str, InstrumentedAttribute[Any]]:
    """
    Return the relationships of `model` whose rows are replaced when somebody sets `names`, each by the name given.

    A name may also be a synonym, or an association proxy, which sets the relationship that it goes through. A
    many-to-one is not among them, since setting it changes the row itself. Nor is one that is ``viewonly``,
    ``write_only`` or ``dynamic``: SQLAlchemy does not write the first, and never has the rows of the others loaded.
    """
    mapper = inspect(model)
    replaced = {}
    for name in names:
        key = name
        while key in mapper.synonyms:
            key = mapper.synonyms[key].name
        behind = mapper.all_orm_descriptors.get(key)
        if isinstance(behind, AssociationProxy):
            key = behind.target_collection
        relationship = mapper.relationships.get(key)
        if (
            relationship is not None
            and relationship.direction is not RelationshipDirection.MANYTOONE
            and not relationship.viewonly
            and relationship.lazy not in {"write_only", "dynamic"}
        ):
            replaced[name] = getattr(model, key)
    return replaced


async def read_whole(
    session: AsyncSession, instance: Base, relationships: Collection[InstrumentedAttribute[Any]]
) -> None:
    """
    Read from the database every row that `instance` has behind `relationships`, whatever it has loaded.

    For an update that replaces them. SQLAlchemy deletes the old rows, or takes their foreign key away, and goes by
    what the object has loaded: of a part, the rest would stay behind without a word. This is a statement of its own,
    since `AsyncSession.refresh` reads with the criteria of whichever statement has read the row before.

    What waits in the session is flushed first, also with autoflush off. An expiry forgets what was added to a
    collection, and the database would not know of a row that refers to this one and is not saved yet.

    Raises:
        NoResultFound: If the row is gone

    """
    state = inspect(instance)
    if not state.has_identity:  # a new object, which an override may return, has no rows yet
        return
    session.add(instance)  # an override may return an object of no session
    await session.flush()
    # The session alone does not keep an object, and what an option has loaded behind one of the rows would go with it.
    kept = loaded_of(instance)
    session.expire(instance, [relationship.key for relationship in relationships])
    # The class of the object: the relationship may be one of a class that is derived from that of the CRUD class.
    model = type(instance)
    statement = (
        select(model)
        .where(*(column == value for column, value in zip(state.mapper.primary_key, state.identity or (), strict=True)))
        .options(*map(selectinload, relationships))
    )
    (await session.scalars(statement)).unique().one()
    del kept


async def forget_collections(session: AsyncSession, instance: Base) -> dict[str, Any]:
    """
    Expire what `instance` has loaded of the rows that go with it when it is deleted, or that refer to it.

    Return what it had loaded of them, by the names of the relationships, for `set_committed_value`.

    SQLAlchemy reads what is not loaded when it deletes a row, and goes by what is there otherwise. The session may hold
    only some of these rows, and the others would stay, so that the database refuses the deletion. Or it holds one that
    a criteria hides, which would go along unseen: so a many-to-one is expired too, if its row goes along. What the
    database itself deletes, by ``passive_deletes``, and a ``viewonly`` relationship have no part in this, and stay
    loaded.

    This is for the relationships of `instance` itself. What one of the rows behind them has loaded is taken as it is.

    What was added to such a relationship or taken out of it is flushed first, since an expiry forgets it.
    """
    # An override may return an object of no session, which has nothing to expire.
    if instance not in session:
        return {}
    state = inspect(instance)
    relationships = state.mapper.relationships
    forgotten = {
        name: value
        for name, value in loaded_of(instance).items()
        if name in relationships
        and (relationships[name].direction is not RelationshipDirection.MANYTOONE or relationships[name].cascade.delete)
        and not relationships[name].viewonly
        and not relationships[name].passive_deletes
    }
    if any(state.attrs[name].history.has_changes() for name in forgotten):
        await session.flush()
    if forgotten:
        session.expire(instance, list(forgotten))
    return forgotten


@contextmanager
def criteria_count_in_relationships(session: AsyncSession, criteria: Sequence[LoaderCriteriaOption]) -> Generator[None]:
    """
    Let `criteria` count in each relationship that `session` loads while the block runs.

    For a deletion, or an update that replaces rows, which load the rows that go along, and for a refresh of a
    relationship. SQLAlchemy hands the
    criteria of a statement on to these only from an object that the statement has made, and not from one that the
    session held before. Then a row that the criteria hide would be deleted without a word, or be in an answer.

    They count for the whole session. So a flush in the block goes by them also for another object, one that the
    application has deleted and not flushed yet: what they hide behind that one is not deleted either.
    """
    handed_on = [option for option in criteria if option.propagate_to_loaders]
    if not handed_on:
        yield
        return
    sync_session = _session_itself(session).sync_session

    def add(state: ORMExecuteState) -> None:
        """Add them to a statement that loads a relationship."""
        if state.is_select and state.is_relationship_load:
            state.statement = state.statement.options(*handed_on)

    event.listen(sync_session, "do_orm_execute", add)
    try:
        yield
    finally:
        event.remove(sync_session, "do_orm_execute", add)


def _as_in_a_key(value: object, column_type: TypeEngine[Any]) -> object:
    """Return `value` as an object has it in a column of this type, if it is a text or has to be one, as from a path."""
    try:
        wanted = column_type.python_type
        return wanted(value) if isinstance(value, str) or wanted is str else value
    except ArithmeticError, AttributeError, NotImplementedError, TypeError, ValueError:
        return value


def held_object[M: Base](session: AsyncSession, model: type[M], key: Sequence[object]) -> M | None:
    """
    Return the object of `model` that `session` holds for the primary key `key`, or None.

    The key is looked up as it is first, as an object has it. The statement for the row converts each value as its
    column needs it, and so does this then: ``"7"`` finds the object with 7. What cannot be converted finds nothing, and
    the statement says what is wrong with it.
    """
    mapper, held_by_key = inspect(model), _session_itself(session).identity_map
    converted = (_as_in_a_key(value, column.type) for column, value in zip(mapper.primary_key, key, strict=True))
    for values in (tuple(key), tuple(converted)):
        with suppress(TypeError):  # a value that is not hashable
            held = held_by_key.get(mapper.identity_key_from_primary_key(values))
            if isinstance(held, model):
                return held
    return None


class _Forgotten(NamedTuple):
    """What an object had when `_forget` took it away."""

    loaded: dict[str, Any]
    transaction: SessionTransaction | None


def _forget(held: object, session: Session) -> _Forgotten:
    """
    Expire what `held` has loaded, and return it. An attribute with an unsaved change keeps it.

    By name: an expiry of the whole object goes on to those behind a relationship with ``cascade="all"``. The history
    of an attribute loads nothing, and the same value set again is no change.

    With such a change an object also keeps the version of its row, if the model has one (``version_id_col``). The
    change was made on that version, and with the one of the database it would overwrite, without a `StaleDataError`,
    what somebody else has written since.
    """
    state = inspect(held)
    changed = {attribute.key for attribute in state.attrs if attribute.history.has_changes()}
    version = state.mapper.version_id_col
    if changed and version is not None:
        changed.add(state.mapper.get_property_by_column(version).key)
    loaded = {name: value for name, value in loaded_of(held).items() if name not in changed}
    forgotten = _Forgotten(loaded, session.get_transaction())
    if loaded:  # without names, all of it would expire
        session.expire(held, list(loaded))
    return forgotten


def _give_back(held: object, session: Session, forgotten: _Forgotten) -> None:
    """Let `held` have again what `_forget` took away."""
    if forgotten.transaction not in {None, session.get_transaction()}:
        # The transaction is over. A rollback has expired every object, and what this one had may never have
        # been committed.
        return
    for name, value in forgotten.loaded.items():
        set_committed_value(held, name, value)


async def read_again[M: Base](
    session: AsyncSession, held: M | None, statement: Select[M], read: Callable[[Select[M]], Awaitable[Sequence[M]]]
) -> M | None:
    """
    Return the one object that `read` gets with `statement`, or None, and read no other object of `session` again.

    `held` is the object that the session has for the row. It gets every value from the database, and a relationship or
    a deferred column that the statement does not load is unloaded. When no row comes, or `read` raises, `held` has
    again what it had.

    With autoflush on, what was not saved is flushed first. Where the session will not flush, as with autoflush off or
    inside of a flush, each attribute with such a change keeps it, and all others but the version are read again: a
    method of the application that hides the row by what the options load has to see what the database has. It sees an
    attribute with such a change as the application has left it, and of a changed collection only what the object had
    and what was changed: whoever has such a rule flushes before the call.

    It forgets what it has in the moment in which the session runs the statement, and not before: an override of `_all`
    may read the user of the context to make the statement, and that user can be `held`.

    Raises:
        MultipleResultsFound: If there is more than one object

    """
    if held is None:
        return one_or_none(await read(statement))
    sync_session = _session_itself(session).sync_session
    mark = object()
    forgotten: list[_Forgotten] = []

    def forget(state: ORMExecuteState) -> None:
        """Let `held` forget, once: the statements that load relationships have the option too."""
        if forgotten or state.is_relationship_load or state.execution_options.get(_READ_AGAIN) is not mark:
            return
        # The session itself flushes only after this, and not at all in a handler of a flush.
        if sync_session.autoflush and not is_flushing(sync_session):
            sync_session.flush()
        if held in sync_session:
            forgotten.append(_forget(held, sync_session))

    found: M | None = None
    event.listen(sync_session, "do_orm_execute", forget)
    try:
        found = one_or_none(await read(statement.execution_options(**{_READ_AGAIN: mark})))
    finally:
        event.remove(sync_session, "do_orm_execute", forget)
        if forgotten and found is not held:
            _give_back(held, sync_session, forgotten[0])
    return found
