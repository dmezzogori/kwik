"""
Tests for the lists of a CRUD class: a statement of one's own, names for values that are no column, order and search.

`get_multi` lists the whole table, and `paginate` what a statement selects, by the same rules. The paintings here hang
in two places, and one of them has no painter.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from pydantic import BaseModel
from sqlalchemy import ForeignKey, Integer, String, TypeDecorator, func, inspect, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.hybrid import Comparator, hybrid_property
from sqlalchemy.orm import Mapped, aliased, contains_eager, mapped_column, relationship, selectinload

from kwik.crud import ALL_FIELDS, AllFields, AutoCRUD, Context, NoUserCtx
from kwik.exceptions import BadRequestError
from kwik.models import Base
from kwik.testing.query_counting import captured_statements
from tests.crud.models_for_tests import Bookmark, Reader, Seat

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy import ColumnElement, Dialect, Select, SQLColumnExpression
    from sqlalchemy.sql.base import ExecutableOption

    from kwik.database import KwikAsyncSession

ADA, BERTA = "Ada", "Berta"
OSLO, BERGEN = "Oslo", "Bergen"
# Each painting with its place and its painter, in the order of their keys.
PAINTINGS = {"Winter": (OSLO, BERTA), "Autumn": (BERGEN, ADA), "Spring": (OSLO, ADA), "Summer": (OSLO, None)}
IN_OSLO = ["Winter", "Spring", "Summer"]
UNKNOWN_NAME = "unknown"


class AnyCase(Comparator[str]):
    """Compares a text whatever its case, and does nothing else: it has no order and no search."""

    def __eq__(self, other: object) -> ColumnElement[bool]:  # type: ignore[override]
        """Compare both in small letters."""
        return func.lower(self.__clause_element__()) == func.lower(other)

    __hash__ = None  # type: ignore[assignment]


class Bracketed(TypeDecorator[str]):
    """A text that is stored in brackets."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value: str | None, _dialect: Dialect) -> str | None:
        """Put the brackets around it."""
        return None if value is None else f"[{value}]"


class Painter(Base):
    """Somebody who has painted."""

    __tablename__ = "kwik_test_painter"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))


class Painting(Base):
    """A painting, whose place is in a column of another name."""

    __tablename__ = "kwik_test_painting"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(100))
    place: Mapped[str] = mapped_column("kept_in", String(100))
    painter_id: Mapped[int | None] = mapped_column(ForeignKey(Painter.id))
    painter: Mapped[Painter | None] = relationship()
    mark: Mapped[str | None] = mapped_column(Bracketed)
    remarks: Mapped[list[Remark]] = relationship(order_by="Remark.id")

    @hybrid_property
    def caption(self) -> str:
        """Return the place and the title in one."""
        return self.place + ": " + self.title

    @hybrid_property
    def folded_title(self) -> str:
        """Return the title in small letters."""
        return self.title.lower()

    @folded_title.inplace.comparator
    @classmethod
    def _folded_title(cls) -> AnyCase:
        """Compare the title whatever its case."""
        return AnyCase(cls.title)

    @hybrid_property
    def signature(self) -> str:
        """Return the name of the painter, which only an object can read over its relationship."""
        return self.painter.name if self.painter else ""

    @hybrid_property
    def is_old(self) -> bool:
        """Return the same for every painting, so that the class has no expression for it."""
        return True


class Remark(Base):
    """What somebody has said about a painting."""

    __tablename__ = "kwik_test_remark"

    id: Mapped[int] = mapped_column(primary_key=True)
    painting_id: Mapped[int] = mapped_column(ForeignKey(Painting.id))


PAINTER_NAME = select(Painter.name).where(Painter.id == Painting.painter_id).correlate(Painting).scalar_subquery()
REMARK_COUNT = (
    select(func.count(Remark.id)).where(Remark.painting_id == Painting.id).correlate(Painting).scalar_subquery()
)


class Nothing(BaseModel):
    """The data to write a row, which no list needs."""


class PaintingCRUD(AutoCRUD[NoUserCtx, Painting, Nothing, Nothing, int]):
    """CRUD for paintings."""

    list_allowed_fields: ClassVar[set[str]] = {"title", "place", "caption", "painter_id"}


class LoadedPaintingCRUD(PaintingCRUD):
    """CRUD for paintings that loads the remarks."""

    select_options: ClassVar[tuple[ExecutableOption, ...]] = (selectinload(Painting.remarks),)


class DescribedPaintingCRUD(PaintingCRUD):
    """CRUD for paintings whose lists have values that are no column, one of them not for clients."""

    list_allowed_fields: ClassVar[set[str]] = {"title", "painter_name", "title_length"}
    list_expressions: ClassVar[Mapping[str, SQLColumnExpression[Any]]] = {
        "painter_name": PAINTER_NAME,
        "title_length": func.length(Painting.title, type_=Integer),
        "remark_count": REMARK_COUNT,
    }


class AnyColumnCRUD(DescribedPaintingCRUD):
    """The same, with every column for clients."""

    list_allowed_fields: ClassVar[AllFields] = ALL_FIELDS


class OrderedPaintingCRUD(DescribedPaintingCRUD):
    """CRUD for paintings that come by place, which clients cannot sort by, and then by painter."""

    list_default_sort: ClassVar[Sequence[tuple[str, str]]] = (("place", "desc"), ("painter_name", "asc"))


class SearchedPaintingCRUD(DescribedPaintingCRUD):
    """CRUD for paintings with a search in two columns and in the name of the painter."""

    list_search_fields: ClassVar[Sequence[str]] = ("title", "place", "painter_name")


class SeatCRUD(AutoCRUD[NoUserCtx, Seat, Nothing, Nothing, tuple[int, int]]):
    """CRUD for seats, whose key has two columns."""

    list_allowed_fields: ClassVar[set[str]] = {"row", "number"}


class ReaderCRUD(AutoCRUD[NoUserCtx, Reader, Nothing, Nothing, int]):
    """CRUD for readers, which have the columns of two tables."""

    list_allowed_fields: ClassVar[set[str]] = {"name"}


@pytest.fixture
def context(session: KwikAsyncSession) -> NoUserCtx:
    """Return a context over the test's session, without a user."""
    return Context(session=session, user=None)


@pytest.fixture(autouse=True)
async def paintings(session: KwikAsyncSession) -> None:
    """Add the painters and the paintings, each painting with two remarks, and empty the session."""
    painters = {name: Painter(name=name) for name in (ADA, BERTA)}
    for title, (place, painter) in PAINTINGS.items():
        remarks = [Remark(), Remark()]
        session.add(Painting(title=title, place=place, painter=painters.get(painter), remarks=remarks))
        await session.flush()
    session.expunge_all()


def titles(found: tuple[int, list[Painting]]) -> tuple[int, list[str]]:
    """Return the total of a list, and the titles of its page."""
    total, page = found
    return total, [painting.title for painting in page]


def order_of(statement: str) -> str:
    """Return the order of a statement for a page."""
    return statement.split("ORDER BY ", 1)[1].splitlines()[0].strip()


class TestPaginate:
    """`paginate` gives the total and a page of what a statement selects."""

    async def test_the_total_and_the_page_are_those_of_the_statement(self, context: NoUserCtx) -> None:
        """In the order of the key, as `get_multi`, and in two statements."""
        in_oslo = select(Painting).where(Painting.place == OSLO)
        crud = PaintingCRUD()

        with captured_statements(context.session) as sent:
            assert titles(await crud.paginate(in_oslo, skip=1, limit=1, context=context)) == (3, ["Spring"])

        assert [statement.startswith("SELECT count(*)") for statement in sent] == [True, False]
        assert titles(await crud.paginate(in_oslo, limit=None, context=context)) == (3, IN_OSLO)

    async def test_a_filter_and_a_sort_of_the_client_come_on_top(self, context: NoUserCtx) -> None:
        """A value is read as the type of its column, and a name is that of the attribute, not of the column."""
        in_oslo = select(Painting).where(Painting.place == OSLO)
        ada_id = await context.session.scalar(select(Painter.id).where(Painter.name == ADA))
        crud = PaintingCRUD()

        assert titles(await crud.paginate(in_oslo, sort=[("title", "asc")], context=context)) == (3, sorted(IN_OSLO))
        assert titles(await crud.paginate(in_oslo, painter_id=str(ada_id), context=context)) == (1, ["Spring"])
        assert titles(await crud.paginate(in_oslo, place=BERGEN, context=context)) == (0, [])

    @pytest.mark.parametrize(
        "query", [{"id": "1"}, {"sort": [("id", "asc")]}, {UNKNOWN_NAME: "1"}, {"sort": [(UNKNOWN_NAME, "asc")]}]
    )
    async def test_a_field_that_is_not_allowed_is_refused(self, context: NoUserCtx, query: dict[str, Any]) -> None:
        """Before anything is sent."""
        with captured_statements(context.session) as sent, pytest.raises(BadRequestError, match=r"^Invalid \w+ field"):
            await PaintingCRUD().paginate(select(Painting), context=context, **query)

        assert sent == []

    async def test_the_order_of_the_statement_counts_without_a_sort(self, context: NoUserCtx) -> None:
        """A client that asks for an order gets that one alone. The rest of the key comes last in both."""
        by_place = select(Painting).order_by(Painting.place, Painting.title.desc())
        crud = PaintingCRUD()

        with captured_statements(context.session) as sent:
            own = await crud.paginate(by_place, context=context)
            sorted_by_title = await crud.paginate(by_place, sort=[("title", "desc")], context=context)

        assert titles(own) == (4, ["Autumn", "Winter", "Summer", "Spring"])
        assert titles(sorted_by_title) == (4, ["Winter", "Summer", "Spring", "Autumn"])
        own_count, own_page, sorted_count, sorted_page = sent
        table = Painting.__tablename__
        assert order_of(own_page) == f"{table}.kept_in, {table}.title DESC, {table}.id ASC"
        assert order_of(sorted_page) == f"{table}.title DESC, {table}.id ASC"
        assert "ORDER BY" not in own_count + sorted_count

    async def test_none_as_the_value_of_a_filter_finds_the_rows_without_a_value(self, context: NoUserCtx) -> None:
        """It does not leave the filter out, in none of the methods."""
        crud = PaintingCRUD()

        assert titles(await crud.paginate(select(Painting), painter_id=None, context=context)) == (1, ["Summer"])
        assert titles(await crud.get_multi(painter_id=None, context=context)) == (1, ["Summer"])

    async def test_a_statement_keeps_its_loader_options(self, context: NoUserCtx) -> None:
        """The relationship that it joins comes loaded, and the one of `select_options` too."""
        with_painter = select(Painting).join(Painting.painter).options(contains_eager(Painting.painter))

        total, page = await LoadedPaintingCRUD().paginate(
            with_painter.where(Painter.name == ADA), sort=[("title", "asc")], context=context
        )

        assert (total, [painting.title for painting in page]) == (2, ["Autumn", "Spring"])
        assert not any(inspect(painting).unloaded for painting in page)
        assert [painting.painter.name for painting in page if painting.painter] == [ADA, ADA]

    async def test_two_ways_to_load_one_relationship_are_an_error(self, context: NoUserCtx) -> None:
        """SQLAlchemy refuses a loader option of the statement for what `select_options` load in another way."""
        with_remarks = select(Painting).join(Painting.remarks).options(contains_eager(Painting.remarks))

        with pytest.raises(InvalidRequestError, match="conflict with existing strategy"):
            await LoadedPaintingCRUD().paginate(with_remarks, context=context)

    async def test_the_rows_are_read_with_the_method_for_all_reads(self, context: NoUserCtx) -> None:
        """A class that overrides `_all`, to load more with the same statement, does so for its lists too."""

        class RecordedPaintingCRUD(PaintingCRUD):
            async def _all(self, statement: Select[Painting], context: NoUserCtx) -> list[Painting]:
                return list(reversed(await super()._all(statement, context)))

        total, page = await RecordedPaintingCRUD().paginate(select(Painting), limit=2, context=context)

        assert (total, [painting.title for painting in page]) == (4, ["Autumn", "Winter"])

    async def test_a_condition_on_other_rows_gives_each_row_once(self, context: NoUserCtx) -> None:
        """As the handbook says to write it, where a join would repeat the paintings for each remark."""
        remarked = select(Painting).where(Painting.id.in_(select(Remark.painting_id)))

        assert titles(await PaintingCRUD().paginate(remarked, context=context)) == (4, list(PAINTINGS))

    @pytest.mark.parametrize(
        "statement",
        [
            select(Painting).union(select(Painting)),
            select(Painting.id),
            select(Painting, Painter),
            select(aliased(Painting)),
            select(Painter),
            select(Painting.__table__),
        ],
        ids=["union", "column", "two models", "alias", "other model", "table"],
    )
    async def test_only_a_select_of_the_model_is_taken(self, context: NoUserCtx, statement: Any) -> None:  # noqa: ANN401
        """Whatever else a statement gives is no page of paintings."""
        with pytest.raises(TypeError, match=r"^paginate needs a select of Painting and of nothing else"):
            await PaintingCRUD().paginate(statement, context=context)

    @pytest.mark.parametrize(
        "statement",
        [
            select(Painting).limit(1),
            select(Painting).offset(1),
            select(Painting).fetch(1),
            select(Painting).distinct(),
            select(Painting).ext(distinct_on(Painting.place)),
        ],
        ids=["limit", "offset", "fetch", "distinct", "distinct on"],
    )
    async def test_a_statement_that_cuts_or_merges_rows_is_refused(
        self, context: NoUserCtx, statement: Select[Painting]
    ) -> None:
        """The page would replace its bound, and PostgreSQL sorts distinct rows by nothing that is not selected."""
        with pytest.raises(TypeError, match=r"Painting\.id\.in_\("):
            await PaintingCRUD().paginate(statement, context=context)

    async def test_a_statement_that_locks_rows_is_refused(self, context: NoUserCtx) -> None:
        """The count would lock every row that matches, whatever is on the page."""
        free = select(Painting).with_for_update(skip_locked=True)

        with captured_statements(context.session) as sent, pytest.raises(TypeError, match=r"^paginate .* lock"):
            await PaintingCRUD().paginate(free, limit=1, context=context)

        assert sent == []

    async def test_the_error_names_the_key_of_the_model(self, context: NoUserCtx) -> None:
        """Which is not always `id`."""
        with pytest.raises(TypeError, match=r"Seat\.row\.in_\("):
            await SeatCRUD().paginate(select(Seat).limit(1), context=context)

    async def test_the_bound_goes_into_a_condition(self, context: NoUserCtx) -> None:
        """As the error says: the last two paintings, and a client can sort them."""
        last = select(Painting.id).order_by(Painting.id.desc()).limit(2)

        found = await PaintingCRUD().paginate(
            select(Painting).where(Painting.id.in_(last)), sort=[("title", "desc")], context=context
        )

        assert titles(found) == (2, ["Summer", "Spring"])


class TestKeys:
    """The key that ends every order is that of the model, whatever its shape."""

    async def test_a_key_of_two_columns(self, context: NoUserCtx) -> None:
        """What a client does not sort by comes after it."""
        context.session.add_all(Seat(row=row, number=number) for row in (1, 2) for number in (1, 2))
        await context.session.flush()

        total, page = await SeatCRUD().paginate(
            select(Seat).where(Seat.number > 0), sort=[("number", "desc")], context=context
        )

        assert (total, [(seat.row, seat.number) for seat in page]) == (4, [(1, 2), (2, 2), (1, 1), (2, 1)])

    async def test_a_model_of_two_tables(self, context: NoUserCtx) -> None:
        """A reader is sorted by a column of the users, and found by a bookmark."""
        for name in (BERTA, ADA, UNKNOWN_NAME):
            context.session.add(
                Reader(
                    name=name,
                    surname=name,
                    email=f"{name}@example.com",
                    hashed_password=name,
                    bookmarks=[] if name == UNKNOWN_NAME else [Bookmark(page=1)],
                )
            )
        await context.session.flush()
        with_bookmarks = select(Reader).where(Reader.id.in_(select(Bookmark.reader_id)))

        total, page = await ReaderCRUD().paginate(with_bookmarks, sort=[("name", "asc")], context=context)

        assert (total, [reader.name for reader in page]) == (2, [ADA, BERTA])


class TestFiltered:
    """`filtered` gives a statement with the filters of a list, and sends nothing."""

    async def test_every_match_without_a_page(self, context: NoUserCtx) -> None:
        """Of whatever the statement selects."""
        with captured_statements(context.session) as sent:
            statement = PaintingCRUD().filtered(select(Painting.title).order_by(Painting.id), place=OSLO)

        assert sent == []
        assert (await context.session.scalars(statement)).all() == IN_OSLO

    def test_a_field_that_is_not_allowed_is_refused(self) -> None:
        """As in a list."""
        with pytest.raises(BadRequestError, match=r"^Invalid filter field 'id'$"):
            PaintingCRUD().filtered(select(Painting.title), id="1")


class TestExpressions:
    """A name of `list_expressions` is a field like a column, for whoever may use it."""

    async def test_a_list_is_sorted_and_filtered_by_them(self, context: NoUserCtx) -> None:
        """The painting without a painter comes last, and first the other way round, as PostgreSQL has it."""
        crud = DescribedPaintingCRUD()

        by_painter = await crud.get_multi(sort=[("painter_name", "asc")], context=context)
        backwards = await crud.get_multi(sort=[("painter_name", "desc"), ("title", "asc")], context=context)

        assert titles(by_painter) == (4, ["Autumn", "Spring", "Winter", "Summer"])
        assert titles(backwards) == (4, ["Summer", "Winter", "Autumn", "Spring"])
        assert titles(await crud.get_multi(painter_name=ADA, context=context)) == (2, ["Autumn", "Spring"])

    async def test_a_statement_can_be_sorted_and_filtered_by_them(self, context: NoUserCtx) -> None:
        """Also one that joins the table which the expression reads."""
        by_ada = select(Painting).join(Painting.painter).where(Painter.name == ADA)
        crud = DescribedPaintingCRUD()

        found = await crud.paginate(
            by_ada, sort=[("painter_name", "asc"), ("title", "desc")], painter_name=ADA, context=context
        )
        titled = await context.session.scalars(crud.filtered(select(Painting.title), painter_name=BERTA))

        assert titles(found) == (2, ["Spring", "Autumn"])
        assert titled.all() == ["Winter"]

    async def test_a_value_is_read_as_the_type_of_the_expression(self, context: NoUserCtx) -> None:
        """As that of a column."""
        crud = DescribedPaintingCRUD()

        assert titles(await crud.get_multi(title_length="6", context=context)) == (4, list(PAINTINGS))
        assert titles(await crud.get_multi(title_length="7", context=context)) == (0, [])
        for wrong in ("long", str(2**31)):
            with pytest.raises(BadRequestError, match=f"^Invalid filter value '{wrong}'"):
                await crud.get_multi(title_length=wrong, context=context)

    @pytest.mark.parametrize("crud", [DescribedPaintingCRUD(), AnyColumnCRUD()], ids=["named", "all fields"])
    @pytest.mark.parametrize("query", [{"remark_count": "2"}, {"sort": [("remark_count", "asc")]}])
    async def test_one_that_is_not_allowed_is_refused(
        self, context: NoUserCtx, crud: PaintingCRUD, query: dict[str, Any]
    ) -> None:
        """`ALL_FIELDS` are the columns: an expression for the order of a list is no filter for everybody."""
        with pytest.raises(BadRequestError, match=r"^Invalid \w+ field 'remark_count'$"):
            await crud.get_multi(context=context, **query)

    async def test_pages_have_each_row_once_where_the_value_is_missing(self, context: NoUserCtx) -> None:
        """Two paintings have no painter, and pages of one row show both."""
        context.session.add(Painting(title="Evening", place=OSLO))
        await context.session.flush()
        crud = DescribedPaintingCRUD()

        for direction in ("asc", "desc"):
            pages = [
                await crud.get_multi(sort=[("painter_name", direction)], skip=skip, limit=1, context=context)
                for skip in range(len(PAINTINGS) + 1)
            ]

            assert sorted(painting.title for _, page in pages for painting in page) == sorted([*PAINTINGS, "Evening"])


class TestDefaultSort:
    """`list_default_sort` is the order of a list that nobody has asked one for."""

    async def test_it_counts_without_a_sort(self, context: NoUserCtx) -> None:
        """Clients need not be allowed to sort by it, and what they ask for replaces it."""
        crud = OrderedPaintingCRUD()

        with captured_statements(context.session) as sent:
            assert titles(await crud.get_multi(context=context)) == (4, ["Spring", "Winter", "Summer", "Autumn"])
            by_title = await crud.get_multi(sort=[("title", "asc")], context=context)

        assert titles(by_title) == (4, sorted(PAINTINGS))
        table = Painting.__tablename__
        assert order_of(sent[-1]) == f"{table}.title ASC, {table}.id ASC"
        with pytest.raises(BadRequestError, match=r"^Invalid sort field 'place'$"):
            await crud.get_multi(sort=[("place", "asc")], context=context)

    async def test_the_order_of_a_statement_comes_before_it(self, context: NoUserCtx) -> None:
        """Two titles end in the same letter, and the place and the painter put them in order."""
        by_last_letter = select(Painting).order_by(func.right(Painting.title, 1))

        found = await OrderedPaintingCRUD().paginate(by_last_letter, context=context)

        assert titles(found) == (4, ["Spring", "Autumn", "Winter", "Summer"])

    async def test_the_key_is_not_named_twice(self, context: NoUserCtx) -> None:
        """An order by the key needs no other key behind it."""

        class NewestPaintingCRUD(PaintingCRUD):
            list_default_sort = (("id", "desc"),)

        with captured_statements(context.session) as sent:
            found = await NewestPaintingCRUD().get_multi(context=context)

        assert titles(found) == (4, list(reversed(PAINTINGS)))
        assert order_of(sent[-1]) == f"{Painting.__tablename__}.id DESC"


class TestSearch:
    """A search finds a text in one of the `list_search_fields`, as it is, whatever the case."""

    @pytest.mark.parametrize(
        ("search", "expected"),
        [
            ("WIN", ["Winter"]),
            ("oslo", IN_OSLO),
            ("berta", ["Winter"]),
            ("  Ada\t", ["Autumn", "Spring"]),
            ("summer", ["Summer"]),
            ("er", ["Winter", "Autumn", "Summer"]),
            ("win ter", []),
        ],
    )
    async def test_it_looks_in_every_field(self, context: NoUserCtx, search: str, expected: list[str]) -> None:
        """In the columns and in the expression, which has no value for one of the rows."""
        found = await SearchedPaintingCRUD().paginate(select(Painting), search=search, context=context)

        assert titles(found) == (len(expected), expected)

    async def test_it_goes_with_filters_an_order_and_pages(self, context: NoUserCtx) -> None:
        """Each of them narrows what the others leave, and the total is that of all of them."""
        in_oslo = select(Painting).where(Painting.place == OSLO)

        found = await SearchedPaintingCRUD().paginate(
            in_oslo, search="r", painter_name=None, sort=[("title", "desc")], context=context
        )
        page = await SearchedPaintingCRUD().paginate(
            in_oslo, search="r", sort=[("title", "desc")], skip=1, limit=1, context=context
        )

        assert titles(found) == (1, ["Summer"])
        assert titles(page) == (3, ["Summer"])

    async def test_every_match_without_a_page(self, context: NoUserCtx) -> None:
        """The same search in a statement of one's own."""
        statement = SearchedPaintingCRUD().filtered(
            select(Painting.title).where(Painting.place == OSLO), search="ada", title_length="6"
        )

        assert (await context.session.scalars(statement)).all() == ["Spring"]

    @pytest.mark.parametrize("text", ["%", "_", "\\", "/", "'", "100%", "a_b", "/%", "İz", "é"])
    async def test_no_character_is_a_wildcard(self, context: NoUserCtx, text: str) -> None:
        """Only the painting whose title has the text is found."""
        context.session.add(Painting(title=f"One {text} two", place=OSLO))
        await context.session.flush()

        found = await SearchedPaintingCRUD().paginate(select(Painting), search=text, context=context)

        assert titles(found) == (1, [f"One {text} two"])

    async def test_a_hybrid_property_and_a_function_can_be_searched(self, context: NoUserCtx) -> None:
        """Also a function whose type SQLAlchemy does not know."""

        class CaptionCRUD(PaintingCRUD):
            list_expressions: ClassVar[Mapping[str, SQLColumnExpression[Any]]] = {
                "backwards": func.reverse(Painting.title)
            }
            list_search_fields: ClassVar[Sequence[str]] = ("caption", "backwards")

        crud = CaptionCRUD()

        assert titles(await crud.paginate(select(Painting), search="oslo: w", context=context)) == (1, ["Winter"])
        assert titles(await crud.paginate(select(Painting), search="retn", context=context)) == (1, ["Winter"])

    async def test_a_text_of_a_type_of_ones_own_is_searched_as_it_is_stored(self, context: NoUserCtx) -> None:
        """The type would put its brackets around the text to look for, and only whole values would be found."""

        class MarkedPaintingCRUD(PaintingCRUD):
            list_search_fields: ClassVar[Sequence[str]] = ("mark",)

        context.session.add(Painting(title="Evening", place=OSLO, mark="A-17"))
        await context.session.flush()

        for text in ("-1", "a-17", "[a"):
            found = await MarkedPaintingCRUD().paginate(select(Painting), search=text, context=context)
            assert titles(found) == (1, ["Evening"])

    @pytest.mark.parametrize("crud", [SearchedPaintingCRUD(), PaintingCRUD()], ids=["search", "no search"])
    @pytest.mark.parametrize("search", [None, "", "  ", "\t\n"])
    async def test_nothing_to_look_for_is_no_search(
        self, context: NoUserCtx, crud: PaintingCRUD, search: str | None
    ) -> None:
        """An empty field on a screen shows the whole list."""
        with captured_statements(context.session) as sent:
            found = await crud.paginate(select(Painting), search=search, context=context)

        assert titles(found) == (4, list(PAINTINGS))
        assert "LIKE" not in "".join(sent)

    async def test_a_text_that_no_row_can_have_is_refused(self, context: NoUserCtx) -> None:
        """PostgreSQL has an error for a NUL."""
        with pytest.raises(BadRequestError, match=r"^Invalid search$"):
            await SearchedPaintingCRUD().paginate(select(Painting), search="a\0", context=context)

    async def test_a_class_without_fields_to_search_in_refuses_it(
        self, context: NoUserCtx, loguru_messages: list[str]
    ) -> None:
        """Rather than to show rows that do not match. The log says what is missing."""
        with pytest.raises(BadRequestError, match=r"^This list has no search$"):
            await PaintingCRUD().paginate(select(Painting), search="win", context=context)

        (warning,) = loguru_messages
        assert "PaintingCRUD has no list_search_fields" in warning

    async def test_get_multi_has_no_search(self, context: NoUserCtx) -> None:
        """There it is the name of a filter, as before, and so an error for a model without such a column."""
        with pytest.raises(BadRequestError, match=r"^Invalid filter field 'search'$"):
            await SearchedPaintingCRUD().get_multi(search="win", context=context)


@pytest.mark.parametrize(
    ("direction", "expected"),
    [("asc", ["Autumn", "Spring", "Summer", "Winter"]), ("desc", ["Winter", "Summer", "Spring", "Autumn"])],
)
async def test_a_client_can_sort_by_a_hybrid_property(context: NoUserCtx, direction: str, expected: list[str]) -> None:
    """Which `list_allowed_fields` could name before, and only a filter could use."""
    assert titles(await PaintingCRUD().get_multi(sort=[("caption", direction)], context=context)) == (4, expected)


@pytest.mark.parametrize("name", ["folded_title", "signature", "is_old"])
async def test_a_hybrid_property_without_an_order_is_refused(context: NoUserCtx, name: str) -> None:
    """One that can only be compared, and those without an expression: a client may still filter by the first."""

    class ComparedPaintingCRUD(PaintingCRUD):
        list_allowed_fields: ClassVar[set[str]] = {"folded_title", "signature", "is_old"}

    crud = ComparedPaintingCRUD()

    for direction in ("asc", "desc"):
        with pytest.raises(BadRequestError, match=rf"^Invalid sort field '{name}'$"):
            await crud.get_multi(sort=[(name, direction)], context=context)
    assert titles(await crud.get_multi(folded_title="WINTER", context=context)) == (1, ["Winter"])


async def test_a_class_with_methods_of_these_names_keeps_its_lists(context: NoUserCtx) -> None:
    """`get_multi` calls none of them, so an application that had them before kwik goes on working."""

    class OwnPaintingCRUD(PaintingCRUD):
        def _page(self, number: int) -> int:
            return number

        def _narrow(self) -> None:
            return None

        def _value_of(self) -> None:
            return None

        def paginate(self, page: int) -> int:  # type: ignore[override]
            return page

        def filtered(self) -> None:  # type: ignore[override]
            return None

    found = await OwnPaintingCRUD().get_multi(place=OSLO, sort=[("title", "asc")], context=context)
    assert titles(found) == (3, sorted(IN_OSLO))
