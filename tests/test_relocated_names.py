"""
Tests for the shared helpers that moved into modules the 2.0 build does not replace.

The helpers moved so the 2.0 modules can import them without importing the modules they replace; every former
import path keeps working.
"""

from __future__ import annotations

import inspect

import kwik.applications._time_zone
import kwik.applications.kwik
import kwik.auth._records
import kwik.auth.service
import kwik.auth.store
import kwik.crud._query
import kwik.crud.autocrud
import kwik.security
import kwik.testing._threads
import kwik.testing.fixtures
from kwik import _security_core

# The names the former modules re-export in 1.x and keep re-exporting in 2.0. The fixtures package's
# `seed_admin_user` is left out: 2.0 has a coroutine function of that name, and no shared module with a sync one.
MOVED_NAMES = {
    kwik.applications._time_zone: {
        kwik.applications.kwik: (
            "TIME_ZONE_CHECK_CONNECT_TIMEOUT_SECONDS",
            "TIME_ZONE_CHECK_TIMEOUT_SECONDS",
            "_read_database_time_zone",
            "_warn_if_database_time_zone_is_not_utc",
        ),
    },
    kwik.auth._records: {
        kwik.auth.service: ("ID_BYTES", "_new_id", "_pair", "_refresh_expiry", "_whole_seconds"),
        kwik.auth.store: ("AuthSession",),
    },
    kwik.crud._query: {
        kwik.crud.autocrud: (
            "_SENSITIVE_COLUMN_NAME_PARTS",
            "NoDatabaseConnectionError",
            "_coerce_filter_value",
            "_is_sensitive_column",
            "sort_query",
        ),
    },
    _security_core: {
        kwik.security: (
            "ALGORITHM",
            "SECONDS_PER_MINUTE",
            "burn_password_check",
            "configure_password_policy",
            "create_refresh_token",
            "create_token",
            "decode_token",
            "generate_password_reset_token",
            "get_password_hash",
            "password_fingerprint",
            "password_min_length",
            "verify_password",
        ),
    },
    kwik.testing._threads: {kwik.testing.fixtures: ("DEFAULT_ALLOWED_THREAD_PREFIXES",)},
}
# Names the shared security module itself imports from the password policy module.
POLICY_NAMES = frozenset({"configure_password_policy", "password_min_length"})


def test_moved_names_still_importable_from_old_paths() -> None:
    """Import the moved names from their former modules; the test only checks that the imports succeed."""
    from kwik.auth.service import ID_BYTES, _new_id, _pair, _refresh_expiry, _whole_seconds  # noqa: F401, PLC0415
    from kwik.auth.store import AuthSession  # noqa: F401, PLC0415
    from kwik.crud.autocrud import (  # noqa: F401, PLC0415
        _SENSITIVE_COLUMN_NAME_PARTS,
        NoDatabaseConnectionError,
        _coerce_filter_value,
        _is_sensitive_column,
        sort_query,
    )
    from kwik.security import configure_password_policy, create_token, decode_token, password_min_length  # noqa: F401, PLC0415
    from kwik.testing.fixtures import DEFAULT_ALLOWED_THREAD_PREFIXES, seed_admin_user  # noqa: F401, PLC0415


def test_former_modules_reexport_the_shared_objects() -> None:
    """Each former module holds the very object its shared module defines, not a copy."""
    for shared, former_modules in MOVED_NAMES.items():
        for former, names in former_modules.items():
            for name in names:
                moved = getattr(shared, name)
                assert getattr(former, name) is moved, f"{former.__name__}.{name}"
                if (inspect.isfunction(moved) or inspect.isclass(moved)) and name not in POLICY_NAMES:
                    assert moved.__module__ == shared.__name__, f"{shared.__name__}.{name}"
