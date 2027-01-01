"""API keys that kwik issues, lists and revokes."""

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta, timezone
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from kwik.applications import Kwik
from kwik.crud import Context, NewApiKey, crud_api_keys
from kwik.dependencies import ApiKeyContext, Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik.exceptions import BadRequestError, EntityNotFoundError
from kwik.routers import ApiKeyRouter
from kwik.schemas import ApiKeyDefinition, ApiKeyIssued, ApiKeyProfile
from kwik.security import hash_api_key
from kwik.testing.client import KwikClient
from kwik.testing.fixtures import bind_app_sessions
from tests.app_models import ApiKey, User

if TYPE_CHECKING:
    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings
    from kwik.testing.fixtures.factories import UserFactory

NAME = "ERP"
PREFIX = "acme_"
# 256 random bits in base64.
RANDOM_CHARACTERS = 43
SUFFIX_LENGTH = 4
TOO_LONG_NAME = "x" * 256
NO_ID = 2**63
HOUR = timedelta(hours=1)
PATH = "/api/v1/erp/stock"
# The columns of `ApiKeyColumns`, which no caller gives, in the order in which an error has them.
KWIK_COLUMNS = (
    "created_at",
    "expires_at",
    "id",
    "key_hash",
    "key_suffix",
    "last_used_at",
    "name",
    "prefix",
    "revoked_at",
    "user_id",
)
VALUE = "a value of the caller"
# Those of them that `issue` has an argument for, and what the error says of them.
ARGUMENTS = "`expires_at`, `name`, `prefix` and `user_id` are arguments of `issue`"


async def issue(context: Context, user: User, **given: object) -> NewApiKey:
    """Issue a key for the user."""
    return await crud_api_keys.issue(name=NAME, user_id=user.id, context=context, **given)  # type: ignore[arg-type]


async def test_a_new_key(admin_context: Context, regular_user: User) -> None:
    """The row has all but the key, which is in the answer alone."""
    issued = await issue(admin_context, regular_user)

    row = issued.api_key
    assert issued.key.startswith("kwik_")
    assert len(issued.key) == len("kwik_") + RANDOM_CHARACTERS
    assert row.key_hash == hash_api_key(issued.key) == hashlib.sha256(issued.key.encode()).hexdigest()
    assert (row.user_id, row.name, row.prefix, row.key_suffix) == (
        regular_user.id,
        NAME,
        "kwik_",
        issued.key[-SUFFIX_LENGTH:],
    )
    assert (row.expires_at, row.revoked_at, row.last_used_at) == (None, None, None)
    assert abs(datetime.now(UTC) - row.created_at) < HOUR
    assert (await issue(admin_context, regular_user)).key != issued.key


async def test_a_key_with_a_prefix_and_an_expiry(admin_context: Context, regular_user: User) -> None:
    """A time of another zone is the same moment."""
    expires_at = datetime.now(timezone(HOUR)) + HOUR

    issued = await issue(admin_context, regular_user, prefix=PREFIX, expires_at=expires_at)

    assert issued.key.startswith(PREFIX)
    assert issued.api_key.prefix == PREFIX
    assert issued.api_key.expires_at == expires_at


async def test_the_key_is_not_shown(admin_context: Context, regular_user: User, loguru_messages: list[str]) -> None:
    """Neither the key nor its hash gets into a log by the way, nor the hash into an answer."""
    issued = await issue(admin_context, regular_user)
    answer = ApiKeyIssued.model_validate(issued)
    profile = ApiKeyProfile.model_validate(issued.api_key)

    assert answer.key == issued.key
    assert answer.api_key == profile
    for shown in (repr(issued), str(issued), repr(answer), profile.model_dump_json(), *loguru_messages):
        assert issued.key not in shown
    assert issued.api_key.key_hash not in answer.model_dump_json() + repr(issued) + "".join(loguru_messages)


@pytest.mark.parametrize("prefix", ["nine_char", "mit ä_", "a b_", "a\n"])
async def test_a_prefix_that_no_key_can_have(admin_context: Context, regular_user: User, prefix: str) -> None:
    """It is the application's, so that is a mistake in its code."""
    with pytest.raises(ValueError, match="prefix") as caught:
        await issue(admin_context, regular_user, prefix=prefix)
    assert not isinstance(caught.value, BadRequestError)


async def test_an_expiry_that_cannot_be(admin_context: Context, regular_user: User) -> None:
    """One without a time zone is a mistake in the code, and one that has passed is a mistake of whoever asks."""
    with pytest.raises(ValueError, match="time zone") as caught:
        await issue(admin_context, regular_user, expires_at=datetime.now() + HOUR)  # noqa: DTZ005 - the mistake
    assert not isinstance(caught.value, BadRequestError)
    with pytest.raises(BadRequestError):
        await issue(admin_context, regular_user, expires_at=datetime.now(UTC) - HOUR)


async def test_the_columns_that_kwik_sets(admin_context: Context, regular_user: User) -> None:
    """None of them can be given, the error has their names and no value, and no key is made."""
    columns = dict.fromkeys(reversed(KWIK_COLUMNS), VALUE)

    with pytest.raises(TypeError) as caught:
        await issue(admin_context, regular_user, columns=columns)

    assert str(caught.value) == f"kwik sets these columns itself: {', '.join(KWIK_COLUMNS)}; {ARGUMENTS}"
    assert await crud_api_keys.keys_of(user_id=regular_user.id, context=admin_context) == []


@pytest.mark.parametrize(
    ("name", "said"),
    [("name", "; `name` is an argument of `issue`"), ("key_hash", "")],
)
async def test_a_column_that_issue_has_an_argument_for(
    admin_context: Context, regular_user: User, name: str, said: str
) -> None:
    """The error says to give it as the argument, and says nothing of the kind for the others."""
    with pytest.raises(TypeError) as caught:
        await issue(admin_context, regular_user, columns={name: VALUE})

    assert str(caught.value) == f"kwik sets these columns itself: {name}{said}"


@pytest.mark.parametrize("name", ["user", "scopse"])
async def test_a_name_that_is_no_column(admin_context: Context, regular_user: User, name: str) -> None:
    """A relationship is none, and neither is a name that the class does not have."""
    with pytest.raises(TypeError) as caught:
        await issue(admin_context, regular_user, columns={name: VALUE})

    assert str(caught.value) == f"{ApiKey.__name__} has no column for: {name}"
    assert await crud_api_keys.keys_of(user_id=regular_user.id, context=admin_context) == []


@pytest.mark.parametrize(
    ("names", "said"),
    [((1,), "1"), ((b"note",), "b'note'"), (("scopse", 1), "1, scopse")],
)
async def test_a_name_that_is_no_string(
    admin_context: Context, regular_user: User, names: tuple[object, ...], said: str
) -> None:
    """It is refused as a name that is no column, and shown by its `repr`."""
    with pytest.raises(TypeError) as caught:
        await issue(admin_context, regular_user, columns=dict.fromkeys(names, VALUE))

    assert str(caught.value) == f"{ApiKey.__name__} has no column for: {said}"


async def test_a_key_for_nobody(admin_context: Context, session: KwikAsyncSession) -> None:
    """The foreign key refuses it."""
    async with session.begin_nested():
        with pytest.raises(IntegrityError):
            await crud_api_keys.issue(name=NAME, user_id=0, context=admin_context)
        await session.rollback()


async def test_the_keys_of_a_user(admin_context: Context, admin_user: User, regular_user: User) -> None:
    """The newest first, also of those that were made in the same transaction, and with those that were revoked."""
    first = (await issue(admin_context, regular_user)).api_key
    await issue(admin_context, admin_user)
    second = (await issue(admin_context, regular_user)).api_key
    await crud_api_keys.revoke(key_id=first.id, user_id=regular_user.id, context=admin_context)

    assert await crud_api_keys.keys_of(user_id=regular_user.id, context=admin_context) == [second, first]
    assert await crud_api_keys.keys_of(user_id=NO_ID, context=admin_context) == []


async def test_a_key_is_revoked_once(admin_context: Context, regular_user: User) -> None:
    """The first time stays."""
    key_id = (await issue(admin_context, regular_user)).api_key.id

    revoked = await crud_api_keys.revoke(key_id=key_id, user_id=regular_user.id, context=admin_context)
    at = revoked.revoked_at
    assert at is not None
    assert abs(datetime.now(UTC) - at) < HOUR
    again = await crud_api_keys.revoke_any(key_id=key_id, context=admin_context)

    assert (again.id, again.revoked_at) == (key_id, at)


async def test_the_key_of_somebody_else(admin_context: Context, admin_user: User, regular_user: User) -> None:
    """It is not found, as one that does not exist, in the same words."""
    key_id = (await issue(admin_context, regular_user)).api_key.id
    texts = set()

    for wrong_id, user_id in ((key_id, admin_user.id), (0, admin_user.id), (NO_ID, admin_user.id), (key_id, NO_ID)):
        with pytest.raises(EntityNotFoundError) as caught:
            await crud_api_keys.revoke(key_id=wrong_id, user_id=user_id, context=admin_context)
        texts.add(str(caught.value))
    for wrong_id in (0, NO_ID):
        with pytest.raises(EntityNotFoundError):
            await crud_api_keys.revoke_any(key_id=wrong_id, context=admin_context)

    assert len(texts) == 1
    (key,) = await crud_api_keys.keys_of(user_id=regular_user.id, context=admin_context)
    assert key.revoked_at is None


async def test_all_keys_of_a_user(admin_context: Context, admin_user: User, regular_user: User) -> None:
    """Those that were revoked before keep their time, and those of others stay."""
    keys = [
        (await issue(admin_context, user)).api_key for user in (regular_user, regular_user, regular_user, admin_user)
    ]
    first = await crud_api_keys.revoke(key_id=keys[0].id, user_id=regular_user.id, context=admin_context)
    at = first.revoked_at

    revoked = await crud_api_keys.revoke_all_of(user_id=regular_user.id, context=admin_context)

    assert revoked == len(keys) - 2
    assert first.revoked_at == at
    assert [key.revoked_at is None for key in keys] == [False, False, False, True]
    assert await crud_api_keys.revoke_all_of(user_id=regular_user.id, context=admin_context) == 0
    assert await crud_api_keys.revoke_all_of(user_id=NO_ID, context=admin_context) == 0


async def test_a_change_of_the_user_that_waits_is_kept(session: KwikAsyncSession, regular_user: User) -> None:
    """The statement that locks the keys reads their user again, over what the session has not written."""
    context = Context(session=session, user=None)
    key = (await issue(context, regular_user)).api_key
    user = await session.get_one(User, regular_user.id)
    with session.no_autoflush:
        user.surname = NAME
        await crud_api_keys.revoke(key_id=key.id, user_id=user.id, context=context)

    assert user.surname == NAME


async def test_a_rollback_leaves_no_key(admin_context: Context, regular_user: User, session: KwikAsyncSession) -> None:
    """The transaction is the caller's."""
    savepoint = await session.begin_nested()
    await issue(admin_context, regular_user)
    await savepoint.rollback()

    assert await crud_api_keys.keys_of(user_id=regular_user.id, context=admin_context) == []


async def test_two_who_revoke_at_once(concurrent_client: KwikClient, regular_user: User) -> None:
    """The second waits for the first, and does not change its time."""
    sessions = concurrent_client.app.state.SessionLocal
    async with sessions.begin() as session:
        key_id = (await issue(Context(session=session, user=None), regular_user)).api_key.id

    async def revoke() -> datetime | None:
        async with sessions.begin() as session:
            context = Context(session=session, user=None)
            # Both hold the key as it was before.
            held = await crud_api_keys.keys_of(user_id=regular_user.id, context=context)
            await meeting.wait()
            key = await crud_api_keys.revoke(key_id=key_id, user_id=regular_user.id, context=context)
            assert held == [key]
            return key.revoked_at

    meeting = asyncio.Barrier(2)

    first, second = await asyncio.gather(revoke(), revoke())

    assert first == second
    async with sessions() as session:
        assert await session.scalar(select(ApiKey.revoked_at).where(ApiKey.id == key_id)) == first


async def test_a_key_opens_a_route(
    settings: BaseKwikSettings, session: KwikAsyncSession, admin_context: Context, user_factory: UserFactory
) -> None:
    """Until it is revoked, or its owner is deactivated."""
    router = APIRouter()
    erp_router = ApiKeyRouter(prefix="/erp")

    @erp_router.get("/stock")
    async def stock(context: ApiKeyContext, _session: Session) -> int:
        return context.user.id

    router.include_router(erp_router)
    app = Kwik(settings=settings, api_router=router).app
    app.state.settings = settings
    user = await user_factory()
    issued = await issue(admin_context, user, prefix=PREFIX)
    headers = {"X-API-Key": issued.key}

    async with bind_app_sessions(app, session), KwikClient(app) as client:
        opened = await client.get(PATH, headers=headers)
        user.is_active = False
        await session.flush()
        inactive = await client.get(PATH, headers=headers)
        user.is_active = True
        await crud_api_keys.revoke(key_id=issued.api_key.id, user_id=user.id, context=admin_context)
        revoked = await client.get(PATH, headers=headers)

    assert (opened.status_code, opened.json()) == (HTTPStatus.OK, user.id)
    assert (inactive.status_code, revoked.status_code) == (HTTPStatus.UNAUTHORIZED,) * 2


@pytest.mark.parametrize(
    "definition",
    [
        {"name": ""},
        {"name": "  "},
        {"name": TOO_LONG_NAME},
        {"name": "a\0b"},
        {"name": NAME, "expires_at": "2020-01-01T00:00:00Z"},
        {"name": NAME, "expires_at": "2999-01-01T00:00:00"},
    ],
)
def test_what_a_client_cannot_ask_for(definition: dict[str, str]) -> None:
    """The name is a text that the column can have, and the expiry is a moment to come."""
    with pytest.raises(ValidationError):
        ApiKeyDefinition.model_validate(definition)


def test_the_longest_prefix_is_that_of_the_column() -> None:
    """The check of `issue` comes before the database."""
    assert ApiKey.__table__.c.prefix.type.length == len("eight_ch")


async def test_what_a_client_can_ask_for(admin_context: Context, regular_user: User) -> None:
    """The longest name goes into the column, and the spaces around it do not count."""
    definition = ApiKeyDefinition.model_validate(
        {"name": f" {TOO_LONG_NAME[1:]} ", "expires_at": "2999-01-01T00:00:00Z"}
    )

    issued = await crud_api_keys.issue(**definition.model_dump(), user_id=regular_user.id, context=admin_context)

    assert issued.api_key.name == TOO_LONG_NAME[1:]
    assert ApiKeyDefinition(name=NAME).expires_at is None
    count = await admin_context.session.scalar(select(func.count()).select_from(ApiKey))
    assert count == 1
