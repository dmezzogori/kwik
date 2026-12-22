"""
Testing utilities for kwik applications.

- `Scenario`: builds users, roles and permissions for a test.
- `KwikClient`: the client that the `client` fixture yields; the type to annotate it with.
- `IdentityAwareTestClient`: sends requests as different users.
- `assert_max_queries`: limits the statements a block may send.
- `is_refresh`: tells a statement that refreshes the objects a test holds from one of the application.
- `user_factory`, `role_factory`, `permission_factory`: factory fixtures; the others are in the plugin
  `kwik._next.testing.fixtures`, whose docstring states what an application may override.

Example usage:
    from kwik._next.testing import IdentityAwareTestClient, Scenario

    async def test_editing_a_post(client, session, admin_user):
        scenario = await (
            Scenario()
            .with_role("editor", permissions=["posts:read", "posts:write"])
            .with_user(name="john", email="john@test.com", roles=["editor"])
            .build(session=session, admin_user=admin_user)
        )

        response = await IdentityAwareTestClient(client).get_as(scenario.users["john"], "/api/protected")
"""

from __future__ import annotations

from .client import IdentityAwareTestClient, KwikClient
from .fixtures import permission_factory, role_factory, user_factory
from .query_counting import assert_max_queries
from .refresh import is_refresh
from .scenario import Scenario, ScenarioResult

__all__ = [
    "IdentityAwareTestClient",
    "KwikClient",
    "Scenario",
    "ScenarioResult",
    "assert_max_queries",
    "is_refresh",
    "permission_factory",
    "role_factory",
    "user_factory",
]
