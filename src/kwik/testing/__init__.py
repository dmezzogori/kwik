"""
Testing utilities for kwik applications, for which kwik is installed as `kwik[testing]`.

- `Scenario`: builds users, roles and permissions for a test.
- `KwikClient`: the client that the `client` fixture yields; the type to annotate it with.
- `IdentityAwareTestClient`: sends requests as different users.
- `assert_max_queries`: limits the statements a block may send, and `captured_statements` lists them.
- `refresh_held_objects`: reads the objects of a session again, after a write that it does not know of.
- `using`: replaces a part of kwik, as `crud_users`, for the length of a block.
- `is_in_application`: tells code that a request runs from the code of a test.
- `is_refresh`: tells a statement that refreshes the objects a test holds from one of the application.
- `user_factory`, `role_factory`, `permission_factory`: factory fixtures; the others are in the plugin
  `kwik.testing.fixtures`, whose docstring states what an application may override.

Example usage:
    from kwik.testing import IdentityAwareTestClient, Scenario

    async def test_editing_a_post(client, session, admin_user):
        scenario = await (
            Scenario()
            .with_role("editor", permissions=["posts:read", "posts:write"])
            .with_user(name="john", email="john@test.com", roles=["editor"])
            .build(session=session, admin_user=admin_user)
        )

        response = await IdentityAwareTestClient(client).get_as(scenario.users["john"], "/api/protected")
"""

try:
    from .client import IdentityAwareTestClient, KwikClient
    from .connection_guard import is_in_application
    from .fixtures import permission_factory, role_factory, user_factory
    from .parts import using
    from .query_counting import assert_max_queries, captured_statements
    from .refresh import is_refresh, refresh_held_objects
    from .scenario import Scenario, ScenarioResult
except ModuleNotFoundError as error:
    # Python imports this package before any module in it, the plugin `kwik.testing.fixtures` too.
    if (error.name or "kwik").partition(".")[0] == "kwik":
        raise
    msg = f'kwik.testing cannot import {error.name!r}, which the extra of kwik installs: pip install "kwik[testing]"'
    raise ImportError(msg, name=error.name) from error

__all__ = [
    "IdentityAwareTestClient",
    "KwikClient",
    "Scenario",
    "ScenarioResult",
    "assert_max_queries",
    "captured_statements",
    "is_in_application",
    "is_refresh",
    "permission_factory",
    "refresh_held_objects",
    "role_factory",
    "user_factory",
    "using",
]
