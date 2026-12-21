"""
Wire the 2.0 suite into the run while it is built next to the 1.x suite; the swap drops this file.

The 1.x plugin, loaded by the 1.x root conftest, provides sync fixtures under the names the 2.0 plugin will provide.
Each name the 2.0 plugin does not provide yet is guarded here, so a 2.0 test cannot run against its 1.x fixture.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NoReturn

import pytest

from kwik._next.testing.fixtures import *  # noqa: F403
from tests._next.support import *  # noqa: F403

if TYPE_CHECKING:
    from _pytest.fixtures import FixtureFunctionDefinition


def _not_ported(name: str) -> FixtureFunctionDefinition:
    """Return a fixture named `name` that fails the test requesting it."""

    @pytest.fixture(name=name)
    def guard() -> NoReturn:
        pytest.fail(f"{name} is not ported to kwik._next yet")

    return guard


postgres = _not_ported("postgres")
settings = _not_ported("settings")
engine = _not_ported("engine")
session = _not_ported("session")
admin_user = _not_ported("admin_user")
regular_user = _not_ported("regular_user")
no_user_context = _not_ported("no_user_context")
admin_context = _not_ported("admin_context")
user_factory = _not_ported("user_factory")
role_factory = _not_ported("role_factory")
permission_factory = _not_ported("permission_factory")
kwik_app = _not_ported("kwik_app")
auth_store = _not_ported("auth_store")
client = _not_ported("client")
