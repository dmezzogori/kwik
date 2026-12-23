"""What an API key is stored with when the application gives only what is its own."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from kwik.models import ApiKey

if TYPE_CHECKING:
    from kwik.database import KwikAsyncSession
    from kwik.models import User

DEFAULT_PREFIX = "kwik_"
OWN_PREFIX = "acme_"
# Less than the offset of any other time zone, and more than the clocks of the test and the database differ.
TOLERANCE = timedelta(minutes=10)


@pytest.mark.parametrize(("given", "stored"), [({}, DEFAULT_PREFIX), ({"prefix": OWN_PREFIX}, OWN_PREFIX)])
async def test_the_prefix(session: KwikAsyncSession, admin_user: User, given: dict[str, str], stored: str) -> None:
    """The prefix is the one of kwik unless the application gives its own."""
    key = ApiKey(user_id=admin_user.id, name="key", key_hash="hash", key_suffix="last", **given)
    session.add(key)
    await session.flush()
    await session.refresh(key)

    assert key.prefix == stored


async def test_created_at_has_a_time_zone(session: KwikAsyncSession, admin_user: User) -> None:
    """The time of the creation can be compared with the other times of the key, all of which have a time zone."""
    key = ApiKey(user_id=admin_user.id, name="key", key_hash="hash", key_suffix="last", last_used_at=datetime.now(UTC))
    session.add(key)
    await session.flush()
    await session.refresh(key)

    assert key.created_at.tzinfo is not None
    assert abs(key.last_used_at - key.created_at) < TOLERANCE
