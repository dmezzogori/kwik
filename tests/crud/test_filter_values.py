"""What a client may give as the value of a filter, for the types of PostgreSQL that are neither numbers nor texts."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import BaseModel
from sqlalchemy import JSON, Enum, Numeric, String, Uuid, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Mapped, mapped_column, with_loader_criteria

from kwik.crud import ALL_FIELDS, AutoCRUD, Context, NoUserCtx
from kwik.database import KwikAsyncSession, create_async_engine
from kwik.exceptions import BadRequestError
from kwik.models import Base

if TYPE_CHECKING:
    from collections.abc import Callable

    from kwik.settings import BaseKwikSettings

ID = "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"
DIGITS = ID.replace("-", "")
# What a list sends: a statement for the total and one for the page.
LIST_STATEMENTS = 2
NOT_COMPARED = ["document", "binary_document", "span", "spans", "price", "words", "query", "relation", "bits"]


class Host(Base):
    """A row with a column of each type."""

    __tablename__ = "kwik_test_host"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(String(20))
    is_up: Mapped[bool] = mapped_column(default=True)
    address: Mapped[Any | None] = mapped_column(postgresql.INET)
    network: Mapped[Any | None] = mapped_column(postgresql.CIDR)
    card: Mapped[Any | None] = mapped_column(postgresql.MACADDR)
    long_card: Mapped[Any | None] = mapped_column(postgresql.MACADDR8)
    external_id: Mapped[str | None] = mapped_column(Uuid(as_uuid=False))
    size: Mapped[str | None] = mapped_column(Enum("small", "large", name="kwik_test_size"))
    checked_size: Mapped[str | None] = mapped_column(
        Enum("small", "large", name="kwik_test_checked", native_enum=False)
    )
    load: Mapped[Decimal | None] = mapped_column(Numeric)
    document: Mapped[Any | None] = mapped_column(JSON)
    binary_document: Mapped[Any | None] = mapped_column(postgresql.JSONB)
    span: Mapped[Any | None] = mapped_column(postgresql.INT4RANGE)
    spans: Mapped[Any | None] = mapped_column(postgresql.INT4MULTIRANGE)
    price: Mapped[Any | None] = mapped_column(postgresql.MONEY)
    words: Mapped[Any | None] = mapped_column(postgresql.TSVECTOR)
    query: Mapped[Any | None] = mapped_column(postgresql.TSQUERY)
    relation: Mapped[Any | None] = mapped_column(postgresql.REGCLASS)
    bits: Mapped[Any | None] = mapped_column(postgresql.BIT(4))


class HostIn(BaseModel):
    """What a client sends of a host."""


class HostCRUD(AutoCRUD[NoUserCtx, Host, HostIn, HostIn, int]):
    """Lists by every column."""

    list_allowed_fields = ALL_FIELDS
    list_search_fields = ("name",)


class HostsThatAreUp(HostCRUD):
    """Lists of some of the rows, by an option for every read."""

    select_options = (with_loader_criteria(Host, Host.is_up.is_(True)),)


@pytest.fixture
async def context(session: KwikAsyncSession) -> NoUserCtx:
    """Return a context over a database with two hosts, of which the second has nothing."""
    session.add_all(
        [
            Host(
                id=1,
                name="one",
                address="192.168.1.5/24",
                network="10.0.0.0/8",
                card="08:00:2b:01:02:03",
                long_card="08:00:2b:01:02:03:04:05",
                external_id=ID,
                size="small",
                checked_size="small",
                load=Decimal(16),
                binary_document={"a": 1},
            ),
            Host(id=2, name="two", is_up=False),
        ]
    )
    await session.flush()
    return Context(session=session, user=None)


async def found(context: NoUserCtx, field: str, value: object) -> list[int]:
    """Return the ids of the hosts that a filter finds."""
    total, page = await HostCRUD().get_multi(context=context, **{field: value})  # type: ignore[arg-type] - any value
    assert total == len(page)
    return [host.id for host in page]


@pytest.mark.parametrize(
    ("field", "values"),
    [
        ("address", ["192.168.1.5/24", "192.168.001.005/24"]),
        ("network", ["10.0.0.0/8", "10/8", "010/8"]),
        ("card", ["08:00:2b:01:02:03", "8:0:2b:1:2:3", "0800.2b01.0203", " 08002b010203"]),
        ("long_card", ["08:00:2b:01:02:03:04:05", "0800:2b01:0203:0405"]),
        ("external_id", [ID, ID.upper(), DIGITS, f"{{{ID}}}", "a0ee-bc99-9c0b-4ef8-bb6d-6bb9-bd38-0a11"]),
        ("size", ["small"]),
        ("checked_size", ["small"]),
        ("load", ["16", "1.6e1", " 16 "]),
    ],
)
async def test_a_value_that_finds_a_row(context: NoUserCtx, field: str, values: list[str]) -> None:
    """In each form that PostgreSQL reads, also those that no rule in Python has."""
    assert [await found(context, field, value) for value in values] == [[1]] * len(values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("address", "::1"),
        ("network", "10.1.2.3/8"),
        ("card", "08:00:2b:01:02:04"),
        ("long_card", "08:00:2b:01:02:03"),
        ("external_id", ID.replace("a", "b")),
        ("size", "large"),
        ("checked_size", "none of them"),
        ("load", Decimal("NaN")),
        ("load", "1e131071"),
        ("load", "1e-16383"),
    ],
)
async def test_a_value_that_finds_none(context: NoUserCtx, field: str, value: object) -> None:
    """It could be in the column, or is compared as a text."""
    assert await found(context, field, value) == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        *(("address", value) for value in ("", "x", "10", "1.2.3.4/33", "fe80::1%eth0", "a\0")),
        *(("network", value) for value in ("", "x", "10", "10.0.0.0/255.0.0.0")),
        *(("card", value) for value in ("", "x", "08:00:2b:01:02", "300:0:0:0:0:0")),
        *(("long_card", value) for value in ("", "x", "8:0:2b:1:2:3:4:5")),
        *(
            ("external_id", value)
            for value in ("", "x", ID[:-1], f"{{{ID}", f"urn:uuid:{ID}", f"0x{DIGITS[:30]}", f"{ID}\n")
        ),
        *(("size", value) for value in ("", "x", "SMALL")),
        *(("load", value) for value in ("", "x", "1e131072", "1e-16384", Decimal("1e131072"), Decimal("1e1000000"))),
    ],
)
async def test_a_value_that_the_column_cannot_have(context: NoUserCtx, field: str, value: object) -> None:
    """It is refused before the list, and the session goes on, with what it has not written yet too."""
    context.session.add(Host(id=3))

    with pytest.raises(BadRequestError, match=r"^Invalid filter value "):
        await found(context, field, value)

    assert await context.session.scalar(select(func.count()).select_from(Host)) == len(["one", "two", "three"])


@pytest.mark.parametrize("field", NOT_COMPARED)
@pytest.mark.parametrize("value", ["", "1", "{}", "[1,2)", "$1.00", "1010"])
async def test_a_column_that_is_not_compared_with_a_text(context: NoUserCtx, field: str, value: str) -> None:
    """The client reads what it reads for a field that is not allowed."""
    with pytest.raises(BadRequestError, match=rf"^Invalid filter field '{field}'$"):
        await found(context, field, value)
    with pytest.raises(BadRequestError, match=rf"^Invalid filter field '{field}'$"):
        HostCRUD().filtered(select(Host), **{field: value})


async def test_code_can_give_a_value_of_the_type(context: NoUserCtx) -> None:
    """Only a client has nothing but texts."""
    assert await found(context, "binary_document", {"a": 1}) == [1]


@pytest.mark.parametrize("isolation_level", ["READ COMMITTED", "AUTOCOMMIT"])
async def test_an_address_on_an_engine_of_the_model(
    settings: BaseKwikSettings,
    kwik_schema: None,  # noqa: ARG001 - the tables
    isolation_level: str,
) -> None:
    """Also when each statement is a transaction of its own, where PostgreSQL has no savepoints."""
    engine = create_async_engine(settings)
    try:
        bound = engine.execution_options(isolation_level=isolation_level)
        async with KwikAsyncSession(binds={Host: bound}) as session:
            context = Context(session=session, user=None)
            for _ in range(2):
                with pytest.raises(BadRequestError, match="Invalid filter value 'x'"):
                    await found(context, "address", "x")
                assert await found(context, "address", "10.0.0.1") == []
    finally:
        await engine.dispose()


async def test_an_error_of_what_waits_in_the_session_is_not_one_of_the_filter(context: NoUserCtx) -> None:
    """The list writes it first, and its error is that of the application."""
    context.session.add(Host(id=3, address="no address"))

    with pytest.raises(DataError, match="no address"):
        await found(context, "address", "10.0.0.1")


async def test_what_can_be_sorted(context: NoUserCtx) -> None:
    """PostgreSQL has no order for JSON, and one for the rest."""
    crud = HostCRUD()
    for field in NOT_COMPARED[1:]:
        total, _ = await crud.get_multi(sort=[(field, "desc")], context=context)
        assert total == len(["one", "two"])
    for direction in ("asc", "desc"):
        with pytest.raises(BadRequestError, match=r"^Invalid sort field 'document'$"):
            await crud.get_multi(sort=[("document", direction)], context=context)


async def test_a_statement_with_the_filters(context: NoUserCtx) -> None:
    """`filtered` sends nothing, so an address is left to the statement."""
    crud = HostCRUD()
    for field, value in (("size", "x"), ("external_id", "x"), ("load", "1e131072")):
        with pytest.raises(BadRequestError):
            crud.filtered(select(Host.id), **{field: value})

    assert list(await context.session.scalars(crud.filtered(select(Host.id), network="10/8"))) == [1]


async def test_what_a_list_sends(context: NoUserCtx, count_statements: Callable[[], int]) -> None:
    """One statement more for each address, and none for the others."""
    before = count_statements()
    await HostCRUD().get_multi(context=context, size="small", load="16", external_id=ID)
    assert count_statements() - before == LIST_STATEMENTS

    before = count_statements()
    await HostCRUD().get_multi(context=context, network="10/8", card="08002b010203", size="small")
    assert count_statements() - before == LIST_STATEMENTS + len(["network", "card"])


async def test_the_total_has_the_criteria_of_the_class(context: NoUserCtx) -> None:
    """The rows that `select_options` leave out are neither on the page nor in the total."""
    crud = HostsThatAreUp()
    context.session.add_all([Host(id=3, name="three"), Host(id=4, name="another one", is_up=False)])
    await context.session.flush()

    assert (await crud.get_multi(context=context))[0] == len(["one", "three"])
    assert (await crud.get_multi(context=context, limit=1, sort=[("name", "desc")]))[0] == len(["one", "three"])
    assert (await crud.get_multi(context=context, name="another one")) == (0, [])
    total, page = await crud.paginate(select(Host).where(Host.id > 1), context=context)
    assert (total, [host.id for host in page]) == (1, [3])
    total, page = await crud.paginate(select(Host), search="ONE", context=context)
    assert (total, [host.id for host in page]) == (1, [1])
