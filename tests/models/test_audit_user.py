"""Who has written a row is noted on it, also when no CRUD class does that."""

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter, BackgroundTasks, WebSocket
from pydantic import BaseModel
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from kwik.applications import Kwik
from kwik.crud import AutoCRUD, Context, UserCtx, crud_api_keys
from kwik.database import after_commit, create_async_engine, create_async_session, set_audit_user
from kwik.dependencies import (  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
    AuthSessions,
    Session,
    Settings,
    UserContext,
)
from kwik.routers import ApiKeyRouter, AuthenticatedRouter
from kwik.security import authenticate_from_token, create_token
from kwik.testing.client import KwikClient
from kwik.testing.fixtures import bind_app_sessions
from kwik.testing.query_counting import captured_statements
from tests.models.models_for_audit import Label, Ledger, Line, Memo, SpecialLedger
from tests.support import converse, running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import UserFactory
    from tests.app_models import User

NAME = "2027"
OTHER_NAME = "2028"
THIRD_NAME = "2029"
API = "/api/v1"


class LedgerIn(BaseModel):
    """What a client sends of a ledger."""

    name: str


class LedgerCRUD(AutoCRUD[UserCtx, Ledger, LedgerIn, LedgerIn, int]):
    """The CRUD class of the ledgers."""


@pytest.fixture
async def third_user(user_factory: UserFactory) -> User:
    """Return a third user."""
    return await user_factory()


@pytest.fixture
async def ledger(session: KwikAsyncSession, admin_user: User, regular_user: User) -> Ledger:
    """Return a ledger of the admin, and note the regular user for what the test does."""
    ledger = Ledger(name=NAME, creator_user_id=admin_user.id)
    session.add(ledger)
    await session.flush()
    await session.refresh(ledger)
    set_audit_user(session, regular_user.id)
    return ledger


@pytest.mark.parametrize("model", [Ledger, SpecialLedger, Memo])
async def test_a_new_row(session: KwikAsyncSession, regular_user: User, model: type[Ledger | Memo]) -> None:
    """With the mixin, with a table of its own, and with the columns alone; nobody has changed it yet."""
    set_audit_user(session, regular_user.id)
    row = {Ledger: Ledger(name=NAME), SpecialLedger: SpecialLedger(name=NAME, reason="none"), Memo: Memo()}[model]
    session.add(row)
    await session.flush()

    assert (row.creator_user_id, row.last_modifier_user_id) == (regular_user.id, None)


async def test_a_row_that_keeps_nobody(session: KwikAsyncSession, regular_user: User) -> None:
    """It is written as ever."""
    set_audit_user(session, regular_user.id)
    label = Label(name=NAME)
    session.add(label)
    await session.flush()
    label.name = OTHER_NAME
    await session.flush()

    assert not hasattr(label, "creator_user_id")


async def test_a_creator_that_is_given(session: KwikAsyncSession, admin_user: User, regular_user: User) -> None:
    """As a value, also None, or as a relationship."""
    set_audit_user(session, regular_user.id)
    creator = await session.merge(admin_user, load=False)
    rows = [
        Ledger(name=NAME, creator_user_id=admin_user.id),
        Ledger(name=NAME, creator=creator),
        Memo(creator_user_id=None),
    ]
    session.add_all(rows)
    await session.flush()

    assert [row.creator_user_id for row in rows] == [admin_user.id, admin_user.id, None]


async def test_nobody(session: KwikAsyncSession, regular_user: User) -> None:
    """Without a user, and after None, nothing is noted: the database refuses a row that needs a creator."""
    for user_id in (None, regular_user.id, None):
        set_audit_user(session, user_id)
    memo = Memo()
    session.add(memo)
    await session.flush()
    assert memo.creator_user_id is None

    savepoint = await session.begin_nested()
    session.add(Ledger(name=NAME))
    with pytest.raises(IntegrityError):
        await session.flush()
    await savepoint.rollback()


async def test_a_changed_row(session: KwikAsyncSession, ledger: Ledger, regular_user: User, third_user: User) -> None:
    """The last one who has changed it counts, and the creator stays."""
    creator = ledger.creator_user_id
    ledger.name = OTHER_NAME
    await session.flush()
    assert ledger.last_modifier_user_id == regular_user.id
    set_audit_user(session, third_user.id)
    ledger.name = THIRD_NAME
    await session.commit()
    assert ledger.last_modifier_user_id == third_user.id
    set_audit_user(session, regular_user.id)
    ledger.name = NAME
    await session.commit()

    assert ledger.last_modifier_user_id == regular_user.id
    assert ledger.creator_user_id == creator


async def test_a_modifier_that_is_given(
    session: KwikAsyncSession, ledger: Ledger, third_user: User, regular_user: User
) -> None:
    """Also when it is the one that the row has already; the next change is one of its own."""
    for name in (OTHER_NAME, THIRD_NAME):
        ledger.name = name
        ledger.last_modifier_user_id = third_user.id
        await session.flush()
        assert ledger.last_modifier_user_id == third_user.id
    ledger.name = NAME
    await session.flush()

    assert ledger.last_modifier_user_id == regular_user.id


async def test_a_change_that_a_savepoint_takes_back(
    session: KwikAsyncSession, ledger: Ledger, third_user: User, regular_user: User
) -> None:
    """The row has the user of the last change that was kept."""
    ledger.name = OTHER_NAME
    await session.flush()
    set_audit_user(session, third_user.id)
    savepoint = await session.begin_nested()
    ledger.name = THIRD_NAME
    await session.flush()
    await savepoint.rollback()
    await session.refresh(ledger)

    assert (ledger.name, ledger.last_modifier_user_id) == (OTHER_NAME, regular_user.id)


async def test_what_changes_no_column_of_a_row(session: KwikAsyncSession, ledger: Ledger, regular_user: User) -> None:
    """The row of a new memo, line or label says who, and the ledger is not updated."""
    memo, line = Memo(), Line()
    ledger.memo = memo
    ledger.lines.append(line)
    ledger.labels.append(Label())
    ledger.name = ledger.name
    with captured_statements(session) as statements:
        await session.flush()

    assert [statement for statement in statements if statement.startswith("INSERT")]
    assert not [statement for statement in statements if statement.startswith("UPDATE")]
    assert ledger.last_modifier_user_id is None
    assert memo.creator_user_id == line.creator_user_id == regular_user.id
    assert ledger.last_modification_time is None


async def test_a_row_that_changes_by_a_list(session: KwikAsyncSession, ledger: Ledger, regular_user: User) -> None:
    """The line gets the key of the ledger it is added to, or loses it: that changes the line."""
    line, memo = Line(creator_user_id=regular_user.id), Memo()
    session.add_all([line, memo])
    await session.flush()
    ledger.lines.append(line)
    memo.ledger = ledger
    await session.flush()

    assert (line.last_modifier_user_id, memo.last_modifier_user_id) == (regular_user.id, regular_user.id)
    assert ledger.last_modifier_user_id is None


async def test_attributes_that_are_not_loaded(session: KwikAsyncSession, ledger: Ledger, regular_user: User) -> None:
    """An expired row and a deferred column are changed without a read before."""
    ledger.pages = 1
    await session.flush()
    assert ledger.last_modifier_user_id == regular_user.id
    await session.refresh(ledger)
    set_audit_user(session, None)
    ledger.last_modifier_user_id = None
    await session.flush()
    set_audit_user(session, regular_user.id)
    session.expire(ledger)
    ledger.name = OTHER_NAME
    await session.flush()

    assert await session.scalar(select(Ledger.last_modifier_user_id)) == regular_user.id


async def test_a_merged_row(session: KwikAsyncSession, ledger: Ledger, regular_user: User, admin_user: User) -> None:
    """It keeps the modifier that it brings, and gets one when it brings none."""
    session.expunge(ledger)
    await session.merge(Ledger(id=ledger.id, kind="plain", name=OTHER_NAME))
    await session.flush()
    assert await session.scalar(select(Ledger.last_modifier_user_id)) == regular_user.id

    await session.merge(Ledger(id=ledger.id, kind="plain", name=THIRD_NAME, last_modifier_user_id=admin_user.id))
    await session.flush()
    assert await session.scalar(select(Ledger.last_modifier_user_id)) == admin_user.id


async def test_the_statements_of_the_application(session: KwikAsyncSession, ledger: Ledger, admin_user: User) -> None:
    """They write what they say."""
    await session.execute(insert(Memo).values(text=NAME))
    await session.execute(update(Ledger).where(Ledger.id == ledger.id).values(name=OTHER_NAME))

    assert await session.scalar(select(Memo.creator_user_id).where(Memo.text == NAME)) is None
    assert await session.scalar(select(Ledger.last_modifier_user_id)) is None
    assert ledger.creator_user_id == admin_user.id


async def test_a_crud_class_goes_by_its_context(
    session: KwikAsyncSession, admin_user: User, regular_user: User, third_user: User
) -> None:
    """Whoever the session names."""
    crud = LedgerCRUD()
    set_audit_user(session, regular_user.id)
    as_admin = Context(session=session, user=admin_user)

    ledger = await crud.create(obj_in=LedgerIn(name=NAME), context=as_admin)
    assert ledger.creator_user_id == admin_user.id
    for name in (OTHER_NAME, THIRD_NAME):
        ledger = await crud.update(entity_id=ledger.id, obj_in=LedgerIn(name=name), context=as_admin)
        assert ledger.last_modifier_user_id == admin_user.id
    as_other = Context(session=session, user=third_user)
    ledger = await crud.update(entity_id=ledger.id, obj_in=LedgerIn(name=NAME), context=as_other)
    assert ledger.last_modifier_user_id == third_user.id


@pytest.mark.parametrize("end", ["close", "reset", "invalidate"])
@pytest.mark.usefixtures("kwik_schema")
async def test_a_session_that_is_used_again_has_nobody(settings: BaseKwikSettings, end: str) -> None:
    """Whoever gets it next is not the one before."""
    engine = create_async_engine(settings, poolclass=NullPool)
    session = create_async_session(engine)
    try:
        set_audit_user(session, 1)
        await getattr(session, end)()
        memo = Memo()
        session.add(memo)
        await session.flush()
        assert memo.creator_user_id is None
    finally:
        await session.rollback()
        await session.close()
        await engine.dispose()


async def test_a_session_that_is_not_of_kwik(engine: object) -> None:
    """It would not forget the user."""
    async with AsyncSession(engine) as other:  # type: ignore[arg-type] - the fixture
        with pytest.raises(TypeError, match="set_audit_user needs a KwikAsyncSession"):
            set_audit_user(other, 1)


@pytest.fixture
async def client(
    settings: BaseKwikSettings, session: KwikAsyncSession, request: pytest.FixtureRequest
) -> AsyncGenerator[KwikClient]:
    """Return a client of an application whose routes write memos without a word of the user."""
    api_router = APIRouter()
    signed_in, with_key = AuthenticatedRouter(prefix="/memos"), ApiKeyRouter(prefix="/key")

    def write(session: AsyncSession, text: str) -> None:
        session.add(Memo(text=text))

    @signed_in.post("/")
    async def add_memo(context: UserContext, tasks: BackgroundTasks) -> None:
        write(context.session, "in the endpoint")
        await context.session.commit()
        write(context.session, "after a commit")
        after_commit(context.session, write, context.session, "after the last commit")
        tasks.add_task(write, context.session, "in a task")

    @with_key.post("/")
    async def add_memo_with_key(session: Session) -> None:
        write(session, "with a key")

    @api_router.post("/open")
    async def add_memo_as_anybody(session: Session) -> None:
        write(session, "as anybody")

    @api_router.websocket("/socket")
    async def listen(websocket: WebSocket, session: Session, settings: Settings, store: AuthSessions) -> None:
        await websocket.accept()
        token = await websocket.receive_text()
        await authenticate_from_token(token=token, settings=settings, session=session, store=store)
        write(session, "over a socket")
        await session.commit()
        await websocket.close()

    for router in (signed_in, with_key):
        api_router.include_router(router)
    changed = settings.model_copy(update={"RECORD_AUDIT_USER": getattr(request, "param", True)})
    app = Kwik(settings=changed, api_router=api_router).app
    async with running(app), bind_app_sessions(app, session), KwikClient(app) as client:
        yield client


async def creators(session: KwikAsyncSession) -> dict[str, int | None]:
    """Return who has written each memo."""
    rows = await session.execute(select(Memo.text, Memo.creator_user_id))
    return {text: creator for text, creator in rows}  # noqa: C416 - rows are no pairs for a type checker


async def write_in_every_way(client: KwikClient, session: KwikAsyncSession, user: User) -> dict[str, int | None]:
    """Write a memo by each route, and return who has written them."""
    token = create_token(user_id=user.id, settings=client.app.state.settings).access_token
    issued = await crud_api_keys.issue(name="ERP", user_id=user.id, context=Context(session=session, user=None))
    answers = [
        await client.post(f"{API}/memos/", headers={"Authorization": f"Bearer {token}"}),
        await client.post(f"{API}/key/", headers={"X-API-Key": issued.key}),
        await client.post(f"{API}/open"),
    ]
    assert [answer.status_code for answer in answers] == [HTTPStatus.OK] * len(answers)
    await converse(client.app, f"{API}/socket", token)
    return await creators(session)


async def test_whoever_is_signed_in(client: KwikClient, session: KwikAsyncSession, regular_user: User) -> None:
    """With a bearer token, an API key and on a WebSocket, in each transaction of the request and after it."""
    written = await write_in_every_way(client, session, regular_user)

    assert written.pop("as anybody") is None
    assert set(written) == {
        "in the endpoint",
        "after a commit",
        "after the last commit",
        "in a task",
        "with a key",
        "over a socket",
    }
    assert set(written.values()) == {regular_user.id}


@pytest.mark.parametrize("client", [False], indirect=True)
async def test_an_application_that_has_not_asked(
    client: KwikClient, session: KwikAsyncSession, regular_user: User
) -> None:
    """Its rows are as before."""
    written = await write_in_every_way(client, session, regular_user)

    assert set(written.values()) == {None}


async def test_an_impersonation(
    client: KwikClient, session: KwikAsyncSession, regular_user: User, admin_user: User
) -> None:
    """The user whose account it is counts, as for a CRUD class."""
    token = create_token(
        user_id=regular_user.id, impersonator_user_id=admin_user.id, settings=client.app.state.settings
    ).access_token

    await client.post(f"{API}/memos/", headers={"Authorization": f"Bearer {token}"})

    assert set((await creators(session)).values()) == {regular_user.id}


async def test_the_session_of_the_test_has_nobody(
    client: KwikClient, session: KwikAsyncSession, regular_user: User
) -> None:
    """Who signs in with a request is nobody to the test, which would hide a row that needs a creator."""
    await write_in_every_way(client, session, regular_user)
    memo = Memo()
    session.add(memo)
    await session.flush()

    assert memo.creator_user_id is None
