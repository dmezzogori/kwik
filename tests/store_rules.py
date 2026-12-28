"""What every auth session store of kwik does, wherever it keeps the sessions: the tests that run for each of them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

from kwik.auth import AuthSession

if TYPE_CHECKING:
    from kwik.auth import AuthSessionStore

NOW = datetime(2026, 1, 1, tzinfo=UTC)
EXPIRES = NOW + timedelta(days=30)
LATER = NOW + timedelta(hours=1)
LATER_STILL = NOW + timedelta(hours=2)


class People(NamedTuple):
    """The ids of three accounts: somebody, an administrator who impersonates them, and somebody else."""

    user: int
    admin: int
    other: int


def record_of(user_id: int, session_id: str = "s-1", **overrides: object) -> AuthSession:
    """Build a session record with fixed times; keyword arguments override fields."""
    fields: dict[str, object] = {
        "id": session_id,
        "user_id": user_id,
        "created_at": NOW,
        "expires_at": EXPIRES,
        "refresh_token_id": "jti-1",
    }
    fields.update(overrides)
    return AuthSession(**fields)  # type: ignore[arg-type]


async def _revoked(store: AuthSessionStore, *session_ids: str) -> list[datetime | None]:
    """Return when each of the sessions was revoked."""
    records = [await store.get(session_id) for session_id in session_ids]
    return [record.revoked_at for record in records if record is not None]


class StoreRules:
    """The contract of a store. The module that takes these tests over has the fixtures `store` and `people`."""

    async def test_create_then_get_returns_equal_record(self, store: AuthSessionStore, people: People) -> None:
        """A created record is returned by get with the same field values."""
        parent = record_of(people.admin, "parent")
        record = record_of(
            people.user,
            impersonator_user_id=people.admin,
            parent_session_id=parent.id,
            previous_refresh_token_id="jti-0",
            rotated_at=LATER,
            revoked_at=LATER,
        )

        await store.create(parent)
        await store.create(record)

        assert await store.get(parent.id) == parent
        assert await store.get(record.id) == record

    async def test_get_unknown_returns_none(self, store: AuthSessionStore) -> None:
        """Get returns None for an id the store has never seen."""
        assert await store.get("missing") is None

    async def test_update_replaces_record(self, store: AuthSessionStore, people: People) -> None:
        """Update stores the new field values under the same id."""
        await store.create(record_of(people.user))
        updated = record_of(people.user, expires_at=LATER)

        await store.update(updated)

        assert await store.get(updated.id) == updated

    async def test_a_returned_record_is_a_copy(self, store: AuthSessionStore, people: People) -> None:
        """Changing a returned record, or the one that was given, does not change what the store holds."""
        record = record_of(people.user)
        await store.create(record)
        fetched = await store.get(record.id)
        assert fetched is not None

        fetched.revoked_at = LATER
        record.revoked_at = LATER

        assert await _revoked(store, record.id) == [None]

    async def test_rotate_matches_expected_id_and_returns_new_record(
        self, store: AuthSessionStore, people: People
    ) -> None:
        """Rotate with the current token id moves it to previous and installs the new id and expiry."""
        await store.create(record_of(people.user))
        new_expires = EXPIRES + timedelta(hours=1)

        rotated = await store.rotate(
            "s-1", expected_token_id="jti-1", new_token_id="jti-2", expires_at=new_expires, rotated_at=LATER
        )

        assert rotated == record_of(
            people.user,
            refresh_token_id="jti-2",
            previous_refresh_token_id="jti-1",
            expires_at=new_expires,
            rotated_at=LATER,
        )
        assert await store.get("s-1") == rotated

    async def test_rotate_with_stale_expected_id_returns_none_and_changes_nothing(
        self, store: AuthSessionStore, people: People
    ) -> None:
        """Rotate with a token id that is no longer current loses the compare-and-set."""
        original = record_of(people.user, refresh_token_id="jti-2", previous_refresh_token_id="jti-1", rotated_at=NOW)
        await store.create(original)

        for session_id in (original.id, "missing"):
            result = await store.rotate(
                session_id, expected_token_id="jti-1", new_token_id="jti-3", expires_at=LATER, rotated_at=LATER
            )
            assert result is None

        assert await store.get(original.id) == original

    async def test_revoke_ends_the_session_and_its_impersonations(
        self, store: AuthSessionStore, people: People
    ) -> None:
        """Revoke marks the session and every session whose parent it is, says which, and leaves others alone."""
        await store.create(record_of(people.admin, "parent"))
        await store.create(
            record_of(people.user, "child", impersonator_user_id=people.admin, parent_session_id="parent")
        )
        await store.create(record_of(people.user, "unrelated"))

        ended = await store.revoke("parent", at=LATER)

        assert sorted(ended or ()) == ["child", "parent"]
        assert await _revoked(store, "parent", "child", "unrelated") == [LATER, LATER, None]

    async def test_what_has_ended_keeps_its_time(self, store: AuthSessionStore, people: People) -> None:
        """A second revoke ends nothing, and says so, and one of the parent takes only what goes on."""
        await store.create(record_of(people.admin, "parent"))
        await store.create(
            record_of(people.user, "child", impersonator_user_id=people.admin, parent_session_id="parent")
        )

        assert list(await store.revoke("child", at=LATER) or ()) == ["child"]
        assert list(await store.revoke("parent", at=LATER_STILL) or ()) == ["parent"]
        assert await store.revoke("parent", at=LATER_STILL) in ([], ())
        assert await store.revoke("missing", at=LATER_STILL) in ([], ())
        assert await store.revoke_user(people.admin, at=LATER_STILL) in ([], ())

        assert await _revoked(store, "parent", "child") == [LATER_STILL, LATER]

    async def test_what_has_expired_has_not_ended_now(self, store: AuthSessionStore, people: People) -> None:
        """It is revoked, so that no later limit brings it back, but this call has not ended it."""
        await store.create(record_of(people.user, "expired", expires_at=NOW))
        await store.create(record_of(people.user, "expires now", expires_at=LATER))
        await store.create(record_of(people.user, "goes on"))

        assert await store.revoke("expired", at=LATER) in ([], ())
        assert list(await store.revoke_user(people.user, at=LATER) or ()) == ["goes on"]

        assert await _revoked(store, "expired", "expires now", "goes on") == [LATER] * 3

    async def test_revoke_user_ends_own_sessions_and_their_impersonations(
        self, store: AuthSessionStore, people: People
    ) -> None:
        """The user's sessions and the impersonation sessions opened from them are revoked."""
        await store.create(record_of(people.user, "own-1"))
        await store.create(record_of(people.user, "own-2"))
        await store.create(
            record_of(people.other, "child", impersonator_user_id=people.user, parent_session_id="own-1")
        )

        ended = await store.revoke_user(people.user, at=LATER)

        assert sorted(ended or ()) == ["child", "own-1", "own-2"]
        assert await _revoked(store, "own-1", "own-2", "child") == [LATER] * 3

    async def test_revoke_user_spares_the_excepted_session_and_other_users(
        self, store: AuthSessionStore, people: People
    ) -> None:
        """The excepted session and those opened from it, other users, and sessions impersonating the user go on."""
        await store.create(record_of(people.user, "current"))
        await store.create(
            record_of(people.other, "from-current", impersonator_user_id=people.user, parent_session_id="current")
        )
        await store.create(record_of(people.user, "elsewhere"))
        await store.create(record_of(people.other, "other-user"))
        await store.create(record_of(people.admin, "admin-parent"))
        await store.create(
            record_of(people.user, "impersonated", impersonator_user_id=people.admin, parent_session_id="admin-parent")
        )

        ended = await store.revoke_user(people.user, at=LATER, except_session_id="current")

        assert list(ended or ()) == ["elsewhere"]
        assert await _revoked(store, "elsewhere") == [LATER]
        spared = ("current", "from-current", "other-user", "admin-parent", "impersonated")
        assert await _revoked(store, *spared) == [None] * len(spared)
