"""
Tests of the names that public modules re-export from private ones.

The private ones and some constants are in no `__all__` and in no row of the API table. An application may import them
all the same, as it could before their code moved into a module of its own, so also those that kwik does not use stay.
"""

from __future__ import annotations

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

# The names by the private module that defines them and the public one that re-exports them.
REEXPORTED_NAMES = {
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


def test_public_modules_reexport_the_objects_of_the_private_ones() -> None:
    """Each name is importable from the public module, and is the object that kwik itself uses, not a copy."""
    for private, public_modules in REEXPORTED_NAMES.items():
        for public, names in public_modules.items():
            for name in names:
                assert getattr(public, name) is getattr(private, name), f"{public.__name__}.{name}"
