"""
What a CRUD class of an application adds to `AutoCRUD`: values of the server, and errors of its own.

`create_from_values` and `update_from_values` write values that no client has sent. A class with `refuse_duplicates`
answers a duplicate with `DuplicatedEntityError`, and one with a `not_found_error` of its own a missing row with that.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

import pytest
from pydantic import BaseModel
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from kwik.crud import AutoCRUD, UserCtx, refuse_duplicate
from kwik.exceptions import DuplicatedEntityError, EntityNotFoundError
from tests.crud.models_for_tests import Book, Loan, Reader, Shelf

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.sql.base import ExecutableOption

CODE = "code"
OTHER_CODE = "another code"
RECEIPT = "receipt"
READER_EMAIL = "reader@example.com"
CODE_CONSTRAINT = "uq_kwik_test_loan_code"
RECEIPT_CONSTRAINT = "uq_kwik_test_loan_receipt"
NO_ROW = 0
UNKNOWN_DETAIL = "No such loan"


class LoanCreate(BaseModel):
    """What a client says of a new loan. The column for the note is none."""

    code: str
    note: str | None = None


class LoanCode(BaseModel):
    """A new loan, with nothing but columns."""

    code: str


class LoanUpdate(BaseModel):
    """What a client may change."""

    code: str | None = None
    note: str | None = None


class LoanCRUD(AutoCRUD[UserCtx, Loan, LoanCreate, LoanUpdate, int]):
    """Loans whose receipt the server writes, whatever the client sends besides."""

    select_options: ClassVar[tuple[ExecutableOption, ...]] = (selectinload(Loan.book),)

    async def create(self, *, obj_in: LoanCreate, context: UserCtx) -> Loan:
        """Leave out what is no column, and add the receipt."""
        values = obj_in.model_dump(exclude={"note"}) | {"receipt": f"{RECEIPT} for {obj_in.code}"}
        return await self.create_from_values(values=values, context=context)

    def not_found_error(self, entity_id: int) -> EntityNotFoundError:  # noqa: ARG002
        """Say it in the words of the application."""
        return EntityNotFoundError(UNKNOWN_DETAIL)


class StrictLoanCRUD(AutoCRUD[UserCtx, Loan, LoanCode, LoanUpdate, int]):
    """Loans whose duplicates are an answer, and no error of the database."""

    refuse_duplicates = True


loans = LoanCRUD()
strict_loans = StrictLoanCRUD()


async def _book(context: UserCtx) -> Book:
    """Add a book on a shelf."""
    book = Book(title="a book", shelf=Shelf(name="a shelf"))
    context.session.add(book)
    await context.session.flush()
    return book


async def test_values_of_the_server_are_written_with_those_of_the_client(admin_context: UserCtx) -> None:
    """An override of `create` hands on what it has put together; the row is stamped and loaded as by `create`."""
    loan = await loans.create(obj_in=LoanCreate(code=CODE, note="not a column"), context=admin_context)

    assert (loan.code, loan.receipt) == (CODE, f"{RECEIPT} for {CODE}")
    assert loan.creator_user_id == admin_context.user.id
    assert not {"book", "creation_time"} & inspect(loan).unloaded


async def test_an_update_with_values_of_the_server(admin_context: UserCtx) -> None:
    """Only the values change, the row is stamped, and the options load what belongs to it now."""
    loan = await loans.create(obj_in=LoanCreate(code=CODE), context=admin_context)
    book = await _book(admin_context)

    updated = await loans.update_from_values(entity_id=loan.id, values={"book_id": book.id}, context=admin_context)

    assert updated is loan
    assert updated.book is book
    assert updated.code == CODE
    assert updated.last_modifier_user_id == admin_context.user.id


async def test_a_value_that_the_model_does_not_have_is_an_error(admin_context: UserCtx) -> None:
    """A misspelled name in the code of the server is not dropped, as a field of a schema that is no column is."""
    loan = await loans.create(obj_in=LoanCreate(code=CODE), context=admin_context)

    with pytest.raises(TypeError, match="recipt"):
        await loans.create_from_values(values={"code": OTHER_CODE, "recipt": RECEIPT}, context=admin_context)
    with pytest.raises(TypeError, match=r"Loan.*'recipt'"):
        await loans.update_from_values(
            entity_id=loan.id, values={"code": OTHER_CODE, "recipt": RECEIPT}, context=admin_context
        )
    assert loan.code == CODE

    updated = await loans.update(
        entity_id=loan.id, obj_in=LoanUpdate(code=OTHER_CODE, note="ignored"), context=admin_context
    )
    assert updated.code == OTHER_CODE


async def test_the_error_of_a_missing_row_is_that_of_the_class(admin_context: UserCtx) -> None:
    """Every method that needs the row raises it."""
    calls: list[Awaitable[object]] = [
        loans.get_if_exist(entity_id=NO_ROW, context=admin_context),
        loans.update(entity_id=NO_ROW, obj_in=LoanUpdate(), context=admin_context),
        loans.update_from_values(entity_id=NO_ROW, values={}, context=admin_context),
        loans.delete(entity_id=NO_ROW, context=admin_context),
    ]
    for call in calls:
        with pytest.raises(EntityNotFoundError, match=UNKNOWN_DETAIL):
            await call


@pytest.mark.parametrize(
    "write",
    [
        lambda _, context: strict_loans.create(obj_in=LoanCode(code=CODE), context=context),
        lambda _, context: strict_loans.create_from_values(values={"code": CODE}, context=context),
        lambda other, context: strict_loans.update(entity_id=other.id, obj_in=LoanUpdate(code=CODE), context=context),
        lambda other, context: strict_loans.update_from_values(
            entity_id=other.id, values={"code": CODE}, context=context
        ),
    ],
    ids=["create", "create_from_values", "update", "update_from_values"],
)
async def test_a_class_can_refuse_duplicates(
    admin_context: UserCtx, write: Callable[[Loan, UserCtx], Awaitable[Loan]]
) -> None:
    """The error names the constraint for the application, and the transaction goes on."""
    session = admin_context.session
    for code in (CODE, OTHER_CODE):
        other = await strict_loans.create_from_values(values={"code": code}, context=admin_context)

    with pytest.raises(DuplicatedEntityError) as refused:
        await write(other, admin_context)

    assert refused.value.constraint == CODE_CONSTRAINT
    assert CODE_CONSTRAINT not in str(refused.value.http_exc.detail) + str(refused.value)
    assert set(await session.scalars(select(Loan.code))) == {CODE, OTHER_CODE}


async def test_a_unique_column_of_the_parent_table_counts_too(admin_context: UserCtx) -> None:
    """A model of joined inheritance has the columns of two tables."""
    session = admin_context.session
    session.add(Reader(name="a", surname="b", email=READER_EMAIL, hashed_password="hash"))
    await session.flush()

    with pytest.raises(DuplicatedEntityError) as refused:
        async with refuse_duplicate(session, Reader):
            session.add(Reader(name="c", surname="d", email=READER_EMAIL, hashed_password="hash"))

    assert refused.value.constraint is not None
    assert "email" in refused.value.constraint


async def test_the_constraints_are_a_collection_of_names(admin_context: UserCtx) -> None:
    """A single name would be searched for a part of itself."""
    with pytest.raises(TypeError, match="constraints"):
        async with refuse_duplicate(admin_context.session, Loan, constraints=CODE_CONSTRAINT):
            pytest.fail("the block must not run")


async def test_another_violation_is_no_duplicate(admin_context: UserCtx) -> None:
    """A class that refuses duplicates leaves a wrong foreign key an error of the database."""
    with pytest.raises(IntegrityError):
        await strict_loans.create_from_values(values={"code": CODE, "book_id": NO_ROW}, context=admin_context)


async def test_without_the_switch_a_duplicate_is_an_error_of_the_database(admin_context: UserCtx) -> None:
    """As it was: an application may catch the `IntegrityError` around `create`."""
    await loans.create(obj_in=LoanCreate(code=CODE), context=admin_context)

    with pytest.raises(IntegrityError):
        await loans.create(obj_in=LoanCreate(code=CODE), context=admin_context)


async def test_a_block_may_name_the_constraints_that_make_a_duplicate(admin_context: UserCtx) -> None:
    """Another unique constraint of the model is then another mistake, which the caller did not expect."""
    session = admin_context.session
    author = admin_context.user.id
    session.add(Loan(code=CODE, receipt=RECEIPT, creator_user_id=author))
    await session.flush()

    with pytest.raises(DuplicatedEntityError) as refused:
        async with refuse_duplicate(session, Loan, constraints={CODE_CONSTRAINT}):
            session.add(Loan(code=CODE, receipt=OTHER_CODE, creator_user_id=author))
    assert refused.value.constraint == CODE_CONSTRAINT

    with pytest.raises(IntegrityError, match=RECEIPT_CONSTRAINT):
        async with refuse_duplicate(session, Loan, constraints={CODE_CONSTRAINT}):
            session.add(Loan(code=OTHER_CODE, receipt=RECEIPT, creator_user_id=author))
