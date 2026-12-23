---
title: Migrating to kwik 2.0
---

# Migrating to kwik 2.0

kwik 2.0 is asynchronous: every public API that touches the database or the auth session store is a coroutine under
its existing name, and the sessions kwik hands out are SQLAlchemy `AsyncSession` objects. This page lists what happens
to every public name. The table below is generated from the data that the `kwik-migrate` tool reads, so the page and
the tool agree.

## Settings of the tests

On 2.0 the tests and the fixtures of kwik are coroutines that share one event loop. The tests of an application need
these settings in its `pyproject.toml` for that; without them, kwik's testing plugin refuses to run:

```toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "session"
```

It also refuses `-p no:warnings` and `-p no:unraisableexception`, with which a test that forgets an `await` would pass.

## Removed names

These names are gone:

| Removed | Use instead |
|---|---|
| `kwik.crud.autocrud._sort_query` | `kwik.crud.sort_query` |
| The names of the module `kwik.testing.fixtures.worker_client` | The package `kwik.testing.fixtures`, which has the fixtures `auth_store`, `client`, `kwik_allowed_thread_prefixes` and `kwik_app`, and `DEFAULT_ALLOWED_THREAD_PREFIXES`. |
| `WorkerClient` and `WorkerClientRegistry` of that module, and its fixture `_kwik_worker_clients` | The fixture `client`, which starts the application once per worker and checks what each test leaves running. |
| `IdentityAwareTestClient._get_auth_token` | `IdentityAwareTestClient.token_for`, which is awaited. |

An import of one of them from its 1.x module, or from `kwik.testing.fixtures` where 1.x had it there too, raises an
`ImportError` that names the replacement, if there is one, and links to this section. `hasattr(module, name)` raises the
same error for these names instead of returning `False`. `_get_auth_token` is a method, so a call of it raises Python's
own `AttributeError`.

The module `worker_client` itself is still there, without names: `import kwik.testing.fixtures.worker_client` alone
raises nothing, and as an entry of `pytest_plugins` it gives no fixtures. Use `kwik.testing.fixtures` there.

`WorkerClient` was also the way to a client of another application than that of `kwik_app`. In 2.0, write a fixture that
starts that application with `LifespanTask(app)` of `kwik.testing.lifespan`, and gives a `KwikClient(app)` of
`kwik.testing` inside `async with bind_app_sessions(app, session):` of `kwik.testing.fixtures`.

## How to read the table

The **2.0** column gives the fate of a name:

| Fate | Meaning |
|---|---|
| coroutine | The call returns a coroutine and must be awaited. For a dependency, it is now an `async def` with the same identity. |
| unchanged | Same name, same use. A class stays unchanged when only its methods become coroutines; those methods have rows of their own. |
| renamed | Same function under a new name, given as the replacement. |
| retyped | Same name, but the type it takes or returns changed. |
| removed | Gone in 2.0. |
| new | Added in 2.0. |

A name is the dotted path in the module that defined it in kwik 1.x, or, for a name new in 2.0, in the public module
that exports it, with methods as `Class.method`. A name listed under *Also importable as* works at those paths too,
including the paths of the instances `crud_users`, `crud_roles` and `crud_permissions`.

<!-- api-table:start -->

### Names

| Name | Kind | 2.0 | Notes |
|---|---|---|---|
| `app.state.SessionLocal` | attribute | retyped | An async_sessionmaker of AsyncSession. |
| `app.state.auth_session_store` | attribute | unchanged |  |
| `app.state.auth_session_store_factory` | attribute | new | Builds the store when auth_session_store is None: called with the request or WebSocket (None outside both), its AsyncSession and the settings. |
| `app.state.settings` | attribute | unchanged |  |
| `kwik.api.api.api_router` | instance | unchanged | Instance of `fastapi.routing.APIRouter`. Also importable as `kwik.api.api_router`, `kwik.api_router`. |
| `kwik.api.api.build_api_router` | function | unchanged | Also importable as `kwik.api.build_api_router`. |
| `kwik.api.endpoints.login.impersonate` | function | coroutine |  |
| `kwik.api.endpoints.login.is_impersonating` | function | coroutine |  |
| `kwik.api.endpoints.login.login_access_token` | function | coroutine |  |
| `kwik.api.endpoints.login.login_router` | instance | unchanged | Instance of `fastapi.routing.APIRouter`. Also importable as `kwik.api.endpoints.login_router`. |
| `kwik.api.endpoints.login.logout` | function | coroutine |  |
| `kwik.api.endpoints.login.refresh` | function | coroutine |  |
| `kwik.api.endpoints.login.reset_password` | function | coroutine |  |
| `kwik.api.endpoints.login.stop_impersonating` | function | coroutine |  |
| `kwik.api.endpoints.login.test_token` | function | coroutine |  |
| `kwik.api.endpoints.permissions.create_permission` | function | coroutine |  |
| `kwik.api.endpoints.permissions.delete_permission` | function | coroutine |  |
| `kwik.api.endpoints.permissions.permissions_router` | instance | unchanged | Instance of `kwik.routers.AuthenticatedRouter`. Also importable as `kwik.api.endpoints.permissions_router`. |
| `kwik.api.endpoints.permissions.purge_all_roles` | function | coroutine |  |
| `kwik.api.endpoints.permissions.read_available_roles_for_permission` | function | coroutine |  |
| `kwik.api.endpoints.permissions.read_permission_by_id` | function | coroutine |  |
| `kwik.api.endpoints.permissions.read_permissions` | function | coroutine |  |
| `kwik.api.endpoints.permissions.read_roles_by_permission` | function | coroutine |  |
| `kwik.api.endpoints.permissions.update_permission` | function | coroutine |  |
| `kwik.api.endpoints.roles.assign_permission_to_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.assign_user_to_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.available_users_for_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.create_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.delete_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.read_available_permissions_for_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.read_permissions_by_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.read_role_by_id` | function | coroutine |  |
| `kwik.api.endpoints.roles.read_roles` | function | coroutine |  |
| `kwik.api.endpoints.roles.remove_all_permissions_from_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.remove_all_users_from_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.remove_permission_from_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.remove_user_from_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.roles_router` | instance | unchanged | Instance of `kwik.routers.AuthenticatedRouter`. Also importable as `kwik.api.endpoints.roles_router`. |
| `kwik.api.endpoints.roles.update_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.users_with_role` | function | coroutine |  |
| `kwik.api.endpoints.users.admin_reset_password` | function | coroutine |  |
| `kwik.api.endpoints.users.create_user` | function | coroutine |  |
| `kwik.api.endpoints.users.read_permissions_of_current_user` | function | coroutine | New parameters, passed by keyword: `context`. |
| `kwik.api.endpoints.users.read_roles_of_current_user` | function | coroutine | New parameters, passed by keyword: `context`. |
| `kwik.api.endpoints.users.read_user_by_id` | function | coroutine |  |
| `kwik.api.endpoints.users.read_user_me` | function | coroutine |  |
| `kwik.api.endpoints.users.read_user_permissions` | function | coroutine |  |
| `kwik.api.endpoints.users.read_user_roles` | function | coroutine |  |
| `kwik.api.endpoints.users.read_users` | function | coroutine |  |
| `kwik.api.endpoints.users.update_my_password` | function | coroutine |  |
| `kwik.api.endpoints.users.update_myself` | function | coroutine |  |
| `kwik.api.endpoints.users.update_password` | function | coroutine |  |
| `kwik.api.endpoints.users.update_user` | function | coroutine |  |
| `kwik.api.endpoints.users.users_router` | instance | unchanged | Instance of `kwik.routers.AuthenticatedRouter`. Also importable as `kwik.api.endpoints.users_router`. |
| `kwik.applications.gunicorn.KwikGunicornApplication` | class | unchanged | Bases: `gunicorn.app.base.BaseApplication`. |
| `kwik.applications.kwik.Kwik` | class | retyped | seed_db is a coroutine function taking an AsyncSession, and a plain function raises TypeError at construction; the lifespan creates an async engine and session factory. New parameters, passed by keyword: `auth_session_store_factory`. Also importable as `kwik.Kwik`, `kwik.applications.Kwik`. |
| `kwik.applications.run.run` | function | unchanged | Also importable as `kwik.applications.run`, `kwik.run`. |
| `kwik.applications.uvicorn.KwikUvicornWorker` | class | unchanged | Bases: `uvicorn_worker._workers.UvicornWorker`. |
| `kwik.auth.memory.InMemoryAuthSessionStore` | class | unchanged | Implements the async protocol; its methods are coroutines. Also importable as `kwik.auth.InMemoryAuthSessionStore`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.create` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.create`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.get` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.get`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.revoke` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.revoke`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.revoke_user` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.revoke_user`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.rotate` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.rotate`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.update` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.update`. |
| `kwik.auth.service.open_session` | function | coroutine | Awaited; the store is an async store. Also importable as `kwik.auth.open_session`. |
| `kwik.auth.service.refresh_session` | function | coroutine | Awaited; the store is an async store. Also importable as `kwik.auth.refresh_session`. |
| `kwik.auth.service.require_active_session` | function | coroutine | Awaited; the store is an async store. Also importable as `kwik.auth.require_active_session`. |
| `kwik.auth.service.revoke_session` | function | coroutine | Awaited; the store is an async store. Also importable as `kwik.auth.revoke_session`. |
| `kwik.auth.service.revoke_user_sessions` | function | coroutine | Awaited; the store is an async store. Also importable as `kwik.auth.revoke_user_sessions`. |
| `kwik.auth.store.AuthSession` | class | unchanged | Also importable as `kwik.auth.AuthSession`. |
| `kwik.auth.store.AuthSessionStore` | class | unchanged | Every method is a coroutine; the protocol table lists them. Also importable as `kwik.auth.AuthSessionStore`. |
| `kwik.auth.store.store_for` | function | new | The app's store instance, else one its auth_session_store_factory builds for a database session; None without either. Also importable as `kwik.auth.store_for`. |
| `kwik.bridge.call_sync` | function | new | Awaited; runs a sync function, such as a library that calls hooks, whose code can then use session and wait. |
| `kwik.bridge.session` | function | new | Not awaited; the sync view of the session given to call_sync. |
| `kwik.bridge.wait` | function | new | Not awaited; runs a coroutine to its end from the sync code that call_sync runs. |
| `kwik.concurrency.run_blocking` | function | new | Coroutine; runs a blocking callable in a worker thread and returns its result. |
| `kwik.core.BCRYPT_MAX_PASSWORD_BYTES` | attribute | unchanged |  |
| `kwik.core.enum.PermissionNamesBase` | class | unchanged | Bases: `enum.StrEnum`. |
| `kwik.core.enum.Permissions` | class | unchanged | Bases: `enum.StrEnum`. |
| `kwik.core.password_policy.DEFAULT_PASSWORD_MIN_LENGTH` | attribute | unchanged | Also importable as `kwik.core.DEFAULT_PASSWORD_MIN_LENGTH`. |
| `kwik.core.password_policy.configure_password_policy` | function | unchanged | Also importable as `kwik.security.configure_password_policy`. |
| `kwik.core.password_policy.password_min_length` | function | unchanged | Also importable as `kwik.security.password_min_length`. |
| `kwik.crud.autocrud.AutoCRUD` | class | unchanged | Also importable as `kwik.crud.AutoCRUD`. |
| `kwik.crud.autocrud.AutoCRUD.create` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.create`. |
| `kwik.crud.autocrud.AutoCRUD.create_if_not_exist` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.create_if_not_exist`. |
| `kwik.crud.autocrud.AutoCRUD.delete` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.delete`. |
| `kwik.crud.autocrud.AutoCRUD.get` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.get`. |
| `kwik.crud.autocrud.AutoCRUD.get_if_exist` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.get_if_exist`. |
| `kwik.crud.autocrud.AutoCRUD.get_multi` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.get_multi`. |
| `kwik.crud.autocrud.AutoCRUD.update` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.update`. |
| `kwik.crud.autocrud.NoDatabaseConnectionError` | class | unchanged | Bases: `builtins.Exception`. Also importable as `kwik.crud.NoDatabaseConnectionError`. |
| `kwik.crud.autocrud._sort_query` | function | removed | Deprecated alias of sort_query. Replaced by `kwik.crud.sort_query`. |
| `kwik.crud.autocrud.sort_query` | function | unchanged | Builds a statement; nothing to await. Also importable as `kwik.crud.sort_query`. |
| `kwik.crud.context.Context` | class | retyped | session is an AsyncSession; a sync Session raises TypeError. Also importable as `kwik.crud.Context`. |
| `kwik.crud.context.MaybeUserCtx` | attribute | unchanged | Context over an AsyncSession. Also importable as `kwik.crud.MaybeUserCtx`. |
| `kwik.crud.context.NoUserCtx` | attribute | unchanged | Context over an AsyncSession. Also importable as `kwik.crud.NoUserCtx`. |
| `kwik.crud.context.UserCtx` | attribute | unchanged | Context over an AsyncSession. Also importable as `kwik.crud.UserCtx`. |
| `kwik.crud.permissions.CRUDPermission` | class | unchanged | Bases: `kwik.crud.autocrud.AutoCRUD`. |
| `kwik.crud.permissions.CRUDPermission.delete` | method | coroutine | Also importable as `kwik.crud.crud_permissions.delete`, `kwik.crud.permissions.crud_permissions.delete`. |
| `kwik.crud.permissions.CRUDPermission.get_by_name` | method | coroutine | Also importable as `kwik.crud.crud_permissions.get_by_name`, `kwik.crud.permissions.crud_permissions.get_by_name`. |
| `kwik.crud.permissions.CRUDPermission.get_roles_assignable_to` | method | coroutine | Also importable as `kwik.crud.crud_permissions.get_roles_assignable_to`, `kwik.crud.permissions.crud_permissions.get_roles_assignable_to`. |
| `kwik.crud.permissions.CRUDPermission.get_roles_assigned_to` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_permissions.get_roles_assigned_to`, `kwik.crud.permissions.crud_permissions.get_roles_assigned_to`. |
| `kwik.crud.permissions.CRUDPermission.purge_all_roles` | method | coroutine | Also importable as `kwik.crud.crud_permissions.purge_all_roles`, `kwik.crud.permissions.crud_permissions.purge_all_roles`. |
| `kwik.crud.permissions.crud_permissions` | instance | unchanged | Instance of `kwik.crud.permissions.CRUDPermission`. Also importable as `kwik.crud.crud_permissions`. |
| `kwik.crud.roles.CRUDRole` | class | unchanged | Bases: `kwik.crud.autocrud.AutoCRUD`. |
| `kwik.crud.roles.CRUDRole.assign_permission` | method | coroutine | Also importable as `kwik.crud.crud_roles.assign_permission`, `kwik.crud.roles.crud_roles.assign_permission`. |
| `kwik.crud.roles.CRUDRole.assign_user` | method | coroutine | Also importable as `kwik.crud.crud_roles.assign_user`, `kwik.crud.roles.crud_roles.assign_user`. |
| `kwik.crud.roles.CRUDRole.get_by_name` | method | coroutine | Also importable as `kwik.crud.crud_roles.get_by_name`, `kwik.crud.roles.crud_roles.get_by_name`. |
| `kwik.crud.roles.CRUDRole.get_permissions_assignable_to` | method | coroutine | Also importable as `kwik.crud.crud_roles.get_permissions_assignable_to`, `kwik.crud.roles.crud_roles.get_permissions_assignable_to`. |
| `kwik.crud.roles.CRUDRole.get_permissions_assigned_to` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_roles.get_permissions_assigned_to`, `kwik.crud.roles.crud_roles.get_permissions_assigned_to`. |
| `kwik.crud.roles.CRUDRole.get_users_with` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_roles.get_users_with`, `kwik.crud.roles.crud_roles.get_users_with`. |
| `kwik.crud.roles.CRUDRole.get_users_without` | method | coroutine | Also importable as `kwik.crud.crud_roles.get_users_without`, `kwik.crud.roles.crud_roles.get_users_without`. |
| `kwik.crud.roles.CRUDRole.remove_all_permissions` | method | coroutine | Also importable as `kwik.crud.crud_roles.remove_all_permissions`, `kwik.crud.roles.crud_roles.remove_all_permissions`. |
| `kwik.crud.roles.CRUDRole.remove_all_users` | method | coroutine | Also importable as `kwik.crud.crud_roles.remove_all_users`, `kwik.crud.roles.crud_roles.remove_all_users`. |
| `kwik.crud.roles.CRUDRole.remove_permission` | method | coroutine | Also importable as `kwik.crud.crud_roles.remove_permission`, `kwik.crud.roles.crud_roles.remove_permission`. |
| `kwik.crud.roles.CRUDRole.remove_user` | method | coroutine | Also importable as `kwik.crud.crud_roles.remove_user`, `kwik.crud.roles.crud_roles.remove_user`. |
| `kwik.crud.roles.crud_roles` | instance | unchanged | Instance of `kwik.crud.roles.CRUDRole`. Also importable as `kwik.crud.crud_roles`. |
| `kwik.crud.users._CRUDUsers` | class | unchanged | Bases: `kwik.crud.autocrud.AutoCRUD`. |
| `kwik.crud.users._CRUDUsers.admin_reset_password` | method | coroutine | Also importable as `kwik.crud.crud_users.admin_reset_password`, `kwik.crud.users.crud_users.admin_reset_password`. |
| `kwik.crud.users._CRUDUsers.authenticate` | method | coroutine | Also importable as `kwik.crud.crud_users.authenticate`, `kwik.crud.users.crud_users.authenticate`. |
| `kwik.crud.users._CRUDUsers.change_password` | method | coroutine | Also importable as `kwik.crud.crud_users.change_password`, `kwik.crud.users.crud_users.change_password`. |
| `kwik.crud.users._CRUDUsers.create` | method | coroutine | Also importable as `kwik.crud.crud_users.create`, `kwik.crud.users.crud_users.create`. |
| `kwik.crud.users._CRUDUsers.create_if_not_exist` | method | coroutine | Also importable as `kwik.crud.crud_users.create_if_not_exist`, `kwik.crud.users.crud_users.create_if_not_exist`. |
| `kwik.crud.users._CRUDUsers.get_by_email` | method | coroutine | Also importable as `kwik.crud.crud_users.get_by_email`, `kwik.crud.users.crud_users.get_by_email`. |
| `kwik.crud.users._CRUDUsers.get_permissions` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_users.get_permissions`, `kwik.crud.users.crud_users.get_permissions`. |
| `kwik.crud.users._CRUDUsers.get_roles` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_users.get_roles`, `kwik.crud.users.crud_users.get_roles`. |
| `kwik.crud.users._CRUDUsers.has_permissions` | method | coroutine | Takes context and no longer falls back to a detached user. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_users.has_permissions`, `kwik.crud.users.crud_users.has_permissions`. |
| `kwik.crud.users._CRUDUsers.has_roles` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_users.has_roles`, `kwik.crud.users.crud_users.has_roles`. |
| `kwik.crud.users._CRUDUsers.is_active` | method | unchanged | Pure check; stays sync. Also importable as `kwik.crud.crud_users.is_active`, `kwik.crud.users.crud_users.is_active`. |
| `kwik.crud.users._CRUDUsers.reset_password` | method | coroutine | Also importable as `kwik.crud.crud_users.reset_password`, `kwik.crud.users.crud_users.reset_password`. |
| `kwik.crud.users.crud_users` | instance | unchanged | Instance of `kwik.crud.users._CRUDUsers`. Also importable as `kwik.crud.crud_users`. |
| `kwik.database.KwikAsyncSession` | class | new | AsyncSession whose commit runs the after-commit callbacks. Bases: `sqlalchemy.ext.asyncio.session.AsyncSession`. |
| `kwik.database.after_commit` | function | new | Runs a callback once the session's outermost transaction commits. |
| `kwik.database.async_session_scope` | function | new | Async context manager with the commit, rollback and close semantics of session_scope, but when the rollback fails it logs that and raises the original exception. Used with `async with`. |
| `kwik.database.create_async_engine` | function | new | Async engine over the same URL and pool settings. |
| `kwik.database.create_async_session` | function | new | Returns a KwikAsyncSession. |
| `kwik.database.create_async_session_factory` | function | new | Returns an async_sessionmaker of KwikAsyncSession. |
| `kwik.database.create_engine` | function | unchanged | Sync; for Alembic and offline tools. A script that uses CRUD classes takes its session from kwik.runner.AsyncRunner. |
| `kwik.database.create_session` | function | unchanged | Sync; for Alembic and offline tools. A script that uses CRUD classes takes its session from kwik.runner.AsyncRunner. |
| `kwik.database.create_session_factory` | function | unchanged | Sync; for Alembic and offline tools. A script that uses CRUD classes takes its session from kwik.runner.AsyncRunner. |
| `kwik.database.drain_after_commit` | function | new | Runs the callbacks queued by after_commit. |
| `kwik.database.on_engine_created` | function | new | Registers a callback kwik calls for every engine it creates. |
| `kwik.database.session_scope` | function | unchanged | Sync context manager; an AsyncSession raises TypeError, and async_session_scope is its counterpart. |
| `kwik.database.warn_if_pool_exceeds_connections` | function | unchanged |  |
| `kwik.dependencies.api_key.ApiKeyContext` | attribute | unchanged | Context over an AsyncSession. Also importable as `kwik.dependencies.ApiKeyContext`. |
| `kwik.dependencies.api_key._verify_api_key` | function | coroutine | Same identity; now an async def dependency. Also importable as `kwik.dependencies.api_key.verify_api_key`, `kwik.dependencies.verify_api_key`. |
| `kwik.dependencies.context.NoUserContext` | attribute | unchanged | Context over an AsyncSession. Also importable as `kwik.dependencies.NoUserContext`. |
| `kwik.dependencies.context.UserContext` | attribute | unchanged | Context over an AsyncSession. On a request an API key authenticated, a bearer token sent with it is now ignored: 401, where 1.x returned a context for the token's user; use resolved_user or ApiKeyContext there. This needs verify_api_key to run first, as a router or route dependency (ApiKeyRouter) does: a UserContext parameter declared before an ApiKeyContext parameter still uses the bearer token. Also importable as `kwik.dependencies.UserContext`. |
| `kwik.dependencies.context._get_no_user_context` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.context._get_user_context` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.filter_query.Filters` | attribute | unchanged | Also importable as `kwik.dependencies.Filters`. |
| `kwik.dependencies.filter_query._filters` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.list_query.ListQuery` | attribute | unchanged | Also importable as `kwik.dependencies.ListQuery`. |
| `kwik.dependencies.list_query._list_query` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.pagination.Pagination` | attribute | unchanged | Also importable as `kwik.dependencies.Pagination`. |
| `kwik.dependencies.pagination._parse_pagination_parameters` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.permissions.forbid_privilege_escalation` | function | coroutine | Awaited; takes the CRUD context. New parameters, passed by keyword: `context`. Also importable as `kwik.dependencies.forbid_privilege_escalation`. |
| `kwik.dependencies.permissions.has_permission` | function | unchanged | Sync factory; the dependency it returns is async. Also importable as `kwik.dependencies.has_permission`. |
| `kwik.dependencies.permissions.has_permission.<locals>.check_permissions` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.session.Session` | attribute | retyped | Annotated AsyncSession. Also importable as `kwik.dependencies.Session`. |
| `kwik.dependencies.session._commit_session` | function | retyped | Async generator dependency; not awaited. |
| `kwik.dependencies.session._get_session` | function | retyped | Async generator dependency that yields an AsyncSession; not awaited. |
| `kwik.dependencies.settings.Settings` | attribute | unchanged | Also importable as `kwik.dependencies.Settings`. |
| `kwik.dependencies.settings._get_settings` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.sorting_query.Sorting` | attribute | unchanged | Also importable as `kwik.dependencies.Sorting`. |
| `kwik.dependencies.sorting_query._parse_sorting_query` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.token.AuthSessions` | attribute | unchanged | The store is an async store; its methods are coroutines. Also importable as `kwik.dependencies.AuthSessions`. |
| `kwik.dependencies.token._bearer_payload` | function | new | Decodes the bearer token and checks its auth session once per request; never raises an authentication error. |
| `kwik.dependencies.token._bearer_token` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.token._get_auth_session_store` | function | coroutine | Same identity; now an async def dependency that also takes the request, the session and the settings. |
| `kwik.dependencies.token.bearer_scheme` | instance | unchanged | Instance of `fastapi.security.http.HTTPBearer`. |
| `kwik.dependencies.token.current_token` | attribute | unchanged | On a request an API key authenticated, a bearer token sent with it is now ignored: 401, where 1.x returned the token's payload; use resolved_user or ApiKeyContext there. This needs verify_api_key to run first, as a router or route dependency (ApiKeyRouter) does: a current_token parameter declared before an ApiKeyContext parameter still gets the bearer token. Also importable as `kwik.dependencies.current_token`. |
| `kwik.dependencies.token.get_token` | function | coroutine | Same identity; now an async def dependency. On a request an API key authenticated, a bearer token sent with it is now ignored: 401, where 1.x returned the token's payload; use resolved_user or ApiKeyContext there. This needs verify_api_key to run first, as a router or route dependency (ApiKeyRouter) does: a current_token parameter declared before an ApiKeyContext parameter still gets the bearer token. An entry for get_token in dependency_overrides no longer reaches current_user or UserContext: override _bearer_token, _get_auth_session_store or the user dependency itself. No longer takes raw_token, settings and store: it takes the payload of the bearer token, so a direct call with the 1.x arguments fails. |
| `kwik.dependencies.users._bearer_user` | function | new | Loads the user (and the impersonator) once per request; never raises an authentication error. |
| `kwik.dependencies.users._get_current_user` | function | coroutine | Same identity; now an async def dependency. On a request an API key authenticated, a bearer token sent with it is now ignored: 401, where 1.x returned the token's user; use resolved_user or ApiKeyContext there. This needs verify_api_key to run first, as a router or route dependency (ApiKeyRouter) does: a current_user parameter declared before an ApiKeyContext parameter still gets the bearer token's user. No longer takes token and session: it takes the user loaded from the bearer token, so a direct call with the 1.x arguments fails. |
| `kwik.dependencies.users._resolve_current_user` | function | coroutine | Same identity; now an async def dependency. No longer takes raw_token, settings, session and store: it takes the request and the user loaded from the bearer token, so a direct call with the 1.x arguments fails. |
| `kwik.dependencies.users.current_user` | attribute | unchanged | On a request an API key authenticated, a bearer token sent with it is now ignored: 401, where 1.x returned the token's user; use resolved_user or ApiKeyContext there. This needs verify_api_key to run first, as a router or route dependency (ApiKeyRouter) does: a current_user parameter declared before an ApiKeyContext parameter still gets the bearer token's user. Also importable as `kwik.dependencies.current_user`. |
| `kwik.dependencies.users.resolved_user` | attribute | unchanged | Also importable as `kwik.dependencies.resolved_user`. |
| `kwik.exceptions.auth.AuthSessionsNotConfiguredError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.AuthSessionsNotConfiguredError`. |
| `kwik.exceptions.auth.InvalidBearerTokenError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.InvalidBearerTokenError`. |
| `kwik.exceptions.auth.MissingBearerTokenError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.MissingBearerTokenError`. |
| `kwik.exceptions.auth.SessionRevokedError` | class | unchanged | Bases: `kwik.exceptions.auth.InvalidBearerTokenError`. Also importable as `kwik.exceptions.SessionRevokedError`. |
| `kwik.exceptions.base.AccessDeniedError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.AccessDeniedError`. |
| `kwik.exceptions.base.DuplicatedEntityError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.DuplicatedEntityError`. |
| `kwik.exceptions.base.EntityNotFoundError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.EntityNotFoundError`. |
| `kwik.exceptions.base.FileTooLargeError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.FileTooLargeError`. |
| `kwik.exceptions.base.KwikError` | class | unchanged | Bases: `builtins.Exception`. Also importable as `kwik.exceptions.KwikError`. |
| `kwik.exceptions.base.TokenValidationError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. |
| `kwik.exceptions.handler.kwik_exception_handler` | function | unchanged | Also importable as `kwik.exceptions.kwik_exception_handler`. |
| `kwik.exceptions.handler.value_error_handler` | function | unchanged | Also importable as `kwik.exceptions.value_error_handler`. |
| `kwik.exceptions.users.AuthenticationFailedError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.AuthenticationFailedError`. |
| `kwik.exceptions.users.InactiveUserError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.InactiveUserError`. |
| `kwik.exceptions.users.PasswordTooLongError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. |
| `kwik.exceptions.users.UserNotFoundError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.UserNotFoundError`. |
| `kwik.logging.configure_logging` | function | unchanged |  |
| `kwik.models.api_key.ApiKey` | class | unchanged | Bases: `kwik.models.base.Base`. Also importable as `kwik.models.ApiKey`. |
| `kwik.models.base.Base` | class | unchanged | Adds awaitable_attrs for async sessions. Bases: `sqlalchemy.ext.asyncio.session.AsyncAttrs`, `sqlalchemy.orm.decl_api.DeclarativeBase`. Also importable as `kwik.models.Base`. |
| `kwik.models.mixins.RecordInfoMixin` | class | unchanged | Bases: `kwik.models.mixins.TimeStampsMixin`, `kwik.models.mixins.UserMixin`. Also importable as `kwik.models.RecordInfoMixin`. |
| `kwik.models.mixins.TimeStampsMixin` | class | unchanged | last_modification_time is set by the application clock, in naive UTC. Also importable as `kwik.models.TimeStampsMixin`. |
| `kwik.models.mixins.UserMixin` | class | unchanged | Also importable as `kwik.models.UserMixin`. |
| `kwik.models.user.Permission` | class | unchanged | Relationships raise instead of loading lazily; load them with loader options. Bases: `kwik.models.base.Base`, `kwik.models.mixins.RecordInfoMixin`. Also importable as `kwik.models.Permission`. |
| `kwik.models.user.Role` | class | unchanged | Relationships raise instead of loading lazily; load them with loader options. Bases: `kwik.models.base.Base`, `kwik.models.mixins.RecordInfoMixin`. Also importable as `kwik.models.Role`. |
| `kwik.models.user.RolePermission` | class | unchanged | Bases: `kwik.models.base.Base`, `kwik.models.mixins.RecordInfoMixin`. Also importable as `kwik.models.RolePermission`. |
| `kwik.models.user.User` | class | unchanged | Relationships raise instead of loading lazily; load them with loader options. Bases: `kwik.models.base.Base`. Also importable as `kwik.models.User`. |
| `kwik.models.user.UserRole` | class | unchanged | Bases: `kwik.models.base.Base`, `kwik.models.mixins.RecordInfoMixin`. Also importable as `kwik.models.UserRole`. |
| `kwik.routers.ApiKeyRouter` | class | unchanged | Bases: `fastapi.routing.APIRouter`. |
| `kwik.routers.AuthenticatedRouter` | class | unchanged | Bases: `fastapi.routing.APIRouter`. |
| `kwik.runner.AsyncRunner` | class | new | Runs coroutine functions from code that is not async, such as tasks of a task queue and scripts; takes a callable that returns the settings. |
| `kwik.runner.AsyncRunner.run` | method | new | Sync; runs a coroutine function on a new event loop and returns its result; raises RuntimeError where an event loop is running. |
| `kwik.runner.AsyncRunner.script` | method | new | Sync; runs a coroutine function and exits the process with the status it returns. |
| `kwik.runner.AsyncRunner.transaction` | method | new | Gives the coroutine that run drives a KwikAsyncSession, committed when the block completes unless commit is false. Used with `async with`. |
| `kwik.schemas.auth.RefreshRequest` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.RefreshRequest`. |
| `kwik.schemas.mixins.AtLeastOneFieldMixin` | class | unchanged | Bases: `pydantic.main.BaseModel`. |
| `kwik.schemas.mixins.ORMMixin` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.ORMMixin`. |
| `kwik.schemas.mixins.RecordInfoMixin` | class | unchanged | Bases: `kwik.schemas.mixins.ORMMixin`. Also importable as `kwik.schemas.RecordInfoMixin`. |
| `kwik.schemas.pagination.Paginated` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.Paginated`. |
| `kwik.schemas.permission.PermissionDefinition` | class | unchanged | Bases: `kwik.schemas.permission._BaseSchema`. Also importable as `kwik.schemas.PermissionDefinition`. |
| `kwik.schemas.permission.PermissionProfile` | class | unchanged | Bases: `kwik.schemas.mixins.ORMMixin`, `kwik.schemas.permission._BaseSchema`. Also importable as `kwik.schemas.PermissionProfile`. |
| `kwik.schemas.permission.PermissionUpdate` | class | unchanged | Bases: `kwik.schemas.permission._BaseSchema`. Also importable as `kwik.schemas.PermissionUpdate`. |
| `kwik.schemas.role.RoleDefinition` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.RoleDefinition`. |
| `kwik.schemas.role.RolePermissionAssignment` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.RolePermissionAssignment`. |
| `kwik.schemas.role.RoleProfile` | class | unchanged | Bases: `kwik.schemas.mixins.ORMMixin`. Also importable as `kwik.schemas.RoleProfile`. |
| `kwik.schemas.role.RoleUpdate` | class | unchanged | Bases: `kwik.schemas.mixins.AtLeastOneFieldMixin`. Also importable as `kwik.schemas.RoleUpdate`. |
| `kwik.schemas.role.RoleUserAssignment` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.RoleUserAssignment`. |
| `kwik.schemas.token.Token` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.Token`. |
| `kwik.schemas.token.TokenPayload` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.TokenPayload`. |
| `kwik.schemas.user.AdminPasswordReset` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.AdminPasswordReset`. |
| `kwik.schemas.user.NewPassword` | attribute | unchanged | Also importable as `kwik.schemas.NewPassword`. |
| `kwik.schemas.user.UserPasswordChange` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.UserPasswordChange`. |
| `kwik.schemas.user.UserProfile` | class | unchanged | Bases: `kwik.schemas.mixins.ORMMixin`. Also importable as `kwik.schemas.UserProfile`. |
| `kwik.schemas.user.UserProfileUpdate` | class | unchanged | Bases: `kwik.schemas.mixins.AtLeastOneFieldMixin`. Also importable as `kwik.schemas.UserProfileUpdate`. |
| `kwik.schemas.user.UserRegistration` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.UserRegistration`. |
| `kwik.schemas.user.UserSelfUpdate` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.UserSelfUpdate`. |
| `kwik.security.ALGORITHM` | attribute | unchanged |  |
| `kwik.security.SECONDS_PER_MINUTE` | attribute | unchanged |  |
| `kwik.security._assert_acting_account_active` | function | coroutine | Awaited; takes an AsyncSession. |
| `kwik.security.authenticate_from_token` | function | coroutine | Awaited; takes an AsyncSession. |
| `kwik.security.burn_password_check` | function | unchanged | Sync and blocking; burn_password_check_async is the coroutine. Blocks the calling thread. |
| `kwik.security.burn_password_check_async` | function | new | Coroutine; burn_password_check in a worker thread. |
| `kwik.security.check_password` | function | new | Coroutine; verify_password in a worker thread. |
| `kwik.security.create_refresh_token` | function | unchanged |  |
| `kwik.security.create_token` | function | unchanged |  |
| `kwik.security.decode_token` | function | unchanged |  |
| `kwik.security.generate_password_reset_token` | function | unchanged |  |
| `kwik.security.get_password_hash` | function | unchanged | Sync and blocking; hash_password is the coroutine. Blocks the calling thread. |
| `kwik.security.hash_password` | function | new | Coroutine; get_password_hash in a worker thread. |
| `kwik.security.password_fingerprint` | function | unchanged |  |
| `kwik.security.verify_password` | function | unchanged | Sync and blocking; check_password is the coroutine. Blocks the calling thread. |
| `kwik.security.verify_password_reset_token` | function | coroutine | Awaited; takes an async context. |
| `kwik.settings.BaseKwikSettings` | class | unchanged | Bases: `kwik.settings.ServerSettings`, `kwik.settings.UploadSettings`. |
| `kwik.settings.ServerSettings` | class | unchanged | Bases: `pydantic_settings.main.BaseSettings`. |
| `kwik.settings.UploadSettings` | class | unchanged | Bases: `pydantic_settings.main.BaseSettings`. |
| `kwik.settings.redacted_settings_dump` | function | unchanged |  |
| `kwik.testing` | module | unchanged |  |
| `kwik.testing.KwikClient` | class | new | The async client that the client fixture yields, bound to the test's session. Bases: `httpx2.AsyncClient`. |
| `kwik.testing.client.IdentityAwareTestClient` | class | retyped | Wraps the async client the client fixture yields; the password-form login fallback is removed, tokens come from token_for. Also importable as `kwik.testing.IdentityAwareTestClient`. |
| `kwik.testing.client.IdentityAwareTestClient._get_auth_token` | method | removed | The private name that token_for had before 1.14. Replaced by `kwik.testing.client.IdentityAwareTestClient.token_for`. Also importable as `kwik.testing.IdentityAwareTestClient._get_auth_token`. |
| `kwik.testing.client.IdentityAwareTestClient.clear_token_cache` | method | unchanged | Also importable as `kwik.testing.IdentityAwareTestClient.clear_token_cache`. |
| `kwik.testing.client.IdentityAwareTestClient.delete_as` | method | coroutine | Also importable as `kwik.testing.IdentityAwareTestClient.delete_as`. |
| `kwik.testing.client.IdentityAwareTestClient.get_as` | method | coroutine | Also importable as `kwik.testing.IdentityAwareTestClient.get_as`. |
| `kwik.testing.client.IdentityAwareTestClient.patch_as` | method | coroutine | Also importable as `kwik.testing.IdentityAwareTestClient.patch_as`. |
| `kwik.testing.client.IdentityAwareTestClient.post_as` | method | coroutine | Also importable as `kwik.testing.IdentityAwareTestClient.post_as`. |
| `kwik.testing.client.IdentityAwareTestClient.put_as` | method | coroutine | Also importable as `kwik.testing.IdentityAwareTestClient.put_as`. |
| `kwik.testing.client.IdentityAwareTestClient.token_for` | method | coroutine | Also importable as `kwik.testing.IdentityAwareTestClient.token_for`. |
| `kwik.testing.fixtures.DEFAULT_ALLOWED_THREAD_PREFIXES` | attribute | unchanged | Thread-name prefixes the leak check allows. |
| `kwik.testing.fixtures._kwik_lifespans` | fixture | new | Internal; the running lifespan of each application the tests of a worker used. |
| `kwik.testing.fixtures._kwik_shared_users` | fixture | new | Internal, autouse; puts admin_user and regular_user back to what they were after each test. |
| `kwik.testing.fixtures.auth_store` | fixture | unchanged | The store kwik_app is configured with. |
| `kwik.testing.fixtures.bcrypt_memo._kwik_bcrypt_memo` | fixture | unchanged | Autouse; memoizes bcrypt for the session. Also importable as `kwik.testing.fixtures._kwik_bcrypt_memo`. |
| `kwik.testing.fixtures.bcrypt_memo._kwik_bcrypt_memo_scope` | fixture | unchanged | Autouse; scopes the memo to each test. Also importable as `kwik.testing.fixtures._kwik_bcrypt_memo_scope`. |
| `kwik.testing.fixtures.bind_app_sessions` | function | new | Points app.state.SessionLocal at sessions on the connection of a rolled_back_session session until the block exits. Used with `async with`. |
| `kwik.testing.fixtures.client` | fixture | retyped | An async client whose requests run on sessions bound to the test's connection. |
| `kwik.testing.fixtures.concurrent_client` | fixture | new | A client whose requests may run at the same time, with real commits, on a clone of the worker's database. |
| `kwik.testing.fixtures.core_fixtures.admin_context` | fixture | unchanged | Context over the test's AsyncSession with the admin user. Also importable as `kwik.testing.fixtures.admin_context`. |
| `kwik.testing.fixtures.core_fixtures.admin_user` | fixture | unchanged | Seeded once; detached, with its roles and permissions loaded, and put back to that after each test. Also importable as `kwik.testing.fixtures.admin_user`. |
| `kwik.testing.fixtures.core_fixtures.engine` | fixture | retyped | AsyncEngine; schema creation moved to kwik_schema. Also importable as `kwik.testing.fixtures.engine`. |
| `kwik.testing.fixtures.core_fixtures.no_user_context` | fixture | unchanged | Context over the test's AsyncSession. Also importable as `kwik.testing.fixtures.no_user_context`. |
| `kwik.testing.fixtures.core_fixtures.postgres` | fixture | unchanged | PostgreSQL container on its own database. Also importable as `kwik.testing.fixtures.postgres`. |
| `kwik.testing.fixtures.core_fixtures.regular_user` | fixture | unchanged | Seeded once; detached, with its roles and permissions loaded, and put back to that after each test. Also importable as `kwik.testing.fixtures.regular_user`. |
| `kwik.testing.fixtures.core_fixtures.seed_admin_user` | function | coroutine | Awaited; takes an AsyncSession. Also importable as `kwik.testing.fixtures.seed_admin_user`. |
| `kwik.testing.fixtures.core_fixtures.session` | fixture | retyped | Rolled back after the test; the application gets its own sessions on the same connection. Also importable as `kwik.testing.fixtures.session`. |
| `kwik.testing.fixtures.core_fixtures.settings` | fixture | unchanged | Settings for the test container. Also importable as `kwik.testing.fixtures.settings`. |
| `kwik.testing.fixtures.engine_registry` | fixture | new | Internal; the engines kwik creates on the worker, held weakly. |
| `kwik.testing.fixtures.factories.permission_factory` | fixture | retyped | The factory is an async callable. Also importable as `kwik.testing.fixtures.permission_factory`, `kwik.testing.permission_factory`. |
| `kwik.testing.fixtures.factories.role_factory` | fixture | retyped | The factory is an async callable. Also importable as `kwik.testing.fixtures.role_factory`, `kwik.testing.role_factory`. |
| `kwik.testing.fixtures.factories.user_factory` | fixture | retyped | The factory is an async callable. Also importable as `kwik.testing.fixtures.user_factory`, `kwik.testing.user_factory`. |
| `kwik.testing.fixtures.kwik_allowed_thread_prefixes` | fixture | unchanged | Thread-name prefixes the leak check allows; override to add your own. |
| `kwik.testing.fixtures.kwik_app` | fixture | unchanged | Builds the application; its lifespan starts the first time client uses it. |
| `kwik.testing.fixtures.kwik_schema` | fixture | new | Creates the tables on engine and drops them at the end; override to skip or change it. |
| `kwik.testing.fixtures.sibling_session` | fixture | new | A second session on the test's connection. |
| `kwik.testing.fixtures.sync_engine` | fixture | new | Sync engine for code that stays sync. |
| `kwik.testing.fixtures.sync_session` | fixture | new | Sync session on its own rolled-back connection. |
| `kwik.testing.fixtures.task_runner` | fixture | new | Puts the transactions of every AsyncRunner on the test's connection. |
| `kwik.testing.fixtures.transactions.rolled_back_session` | function | retyped | An async context manager over an AsyncConnection: async with rolled_back_session(engine) as session. Used with `async with`. Also importable as `kwik.testing.fixtures.rolled_back_session`. |
| `kwik.testing.fixtures.worker_client.DEFAULT_ALLOWED_THREAD_PREFIXES` | attribute | removed | The name stays in the fixtures package. Replaced by `kwik.testing.fixtures.DEFAULT_ALLOWED_THREAD_PREFIXES`. |
| `kwik.testing.fixtures.worker_client.WorkerClient` | class | removed | Replaced by the checks the client fixture runs. Also importable as `kwik.testing.fixtures.WorkerClient`. |
| `kwik.testing.fixtures.worker_client.WorkerClientRegistry` | class | removed | Replaced by the checks the client fixture runs. |
| `kwik.testing.fixtures.worker_client._kwik_worker_clients` | fixture | removed | Internal; removed with WorkerClient. Also importable as `kwik.testing.fixtures._kwik_worker_clients`. |
| `kwik.testing.fixtures.worker_client.auth_store` | fixture | removed | The fixture stays in the fixtures package. Replaced by `kwik.testing.fixtures.auth_store`. |
| `kwik.testing.fixtures.worker_client.client` | fixture | removed | The fixture stays in the fixtures package. Replaced by `kwik.testing.fixtures.client`. |
| `kwik.testing.fixtures.worker_client.kwik_allowed_thread_prefixes` | fixture | removed | The fixture stays in the fixtures package. Replaced by `kwik.testing.fixtures.kwik_allowed_thread_prefixes`. |
| `kwik.testing.fixtures.worker_client.kwik_app` | fixture | removed | The fixture stays in the fixtures package. Replaced by `kwik.testing.fixtures.kwik_app`. |
| `kwik.testing.is_refresh` | function | new | True for a statement with which the client reads the objects a test holds again; for a before_cursor_execute listener. |
| `kwik.testing.query_counting.assert_max_queries` | function | retyped | Takes an AsyncSession or an AsyncEngine as its first parameter, renamed from session to target. Also importable as `kwik.testing.assert_max_queries`. |
| `kwik.testing.scenario.Scenario` | class | unchanged | Also importable as `kwik.testing.Scenario`. |
| `kwik.testing.scenario.Scenario.build` | method | coroutine | Also importable as `kwik.testing.Scenario.build`. |
| `kwik.testing.scenario.ScenarioResult` | class | unchanged | Also importable as `kwik.testing.ScenarioResult`. |
| `kwik.utils.files.store_file` | function | unchanged | Also importable as `kwik.utils.store_file`. |

### Protocols

| Protocol | Methods that become coroutines |
|---|---|
| `kwik.auth.store.AuthSessionStore` | `create`, `get`, `update`, `rotate`, `revoke`, `revoke_user` |

### Fixtures

| Fixture | Scope | Async | Value | 2.0 | Notes |
|---|---|---|---|---|---|
| `_kwik_bcrypt_memo` | session | no | `kwik.testing.fixtures.bcrypt_memo.BcryptMemo` | unchanged | Autouse; memoizes bcrypt for the session |
| `_kwik_bcrypt_memo_scope` | function | no | `None` | unchanged | Autouse; scopes the memo to each test |
| `_kwik_lifespans` | session | yes | `kwik.testing.fixtures.app_client.LifespanRegistry` | new | Internal; the running lifespan of each application the tests of a worker used |
| `_kwik_shared_users` | function | no | `None` | new | Internal, autouse; puts admin_user and regular_user back to what they were after each test |
| `_kwik_worker_clients` | session | no | `kwik.testing.fixtures.worker_client.WorkerClientRegistry` | removed | Internal; removed with WorkerClient |
| `admin_context` | function | no | `kwik.crud.context.Context` | unchanged | Context over the test's AsyncSession with the admin user |
| `admin_user` | session | yes | `kwik.models.user.User` | unchanged | Seeded once; detached, with its roles and permissions loaded, and put back to that after each test |
| `auth_store` | session | no | `kwik.auth.memory.InMemoryAuthSessionStore` | unchanged | The store kwik_app is configured with |
| `client` | function | yes | `kwik.testing.KwikClient` | retyped | An async client whose requests run on sessions bound to the test's connection |
| `concurrent_client` | function | yes | `kwik.testing.KwikClient` | new | A client whose requests may run at the same time, with real commits, on a clone of the worker's database |
| `engine` | session | yes | `sqlalchemy.ext.asyncio.AsyncEngine` | retyped | AsyncEngine; schema creation moved to kwik_schema |
| `engine_registry` | session | no | `weakref.WeakSet[sqlalchemy.engine.Engine \| sqlalchemy.ext.asyncio.AsyncEngine]` | new | Internal; the engines kwik creates on the worker, held weakly |
| `kwik_allowed_thread_prefixes` | session | no | `tuple[str, ...]` | unchanged | Thread-name prefixes the leak check allows; override to add your own |
| `kwik_app` | session | no | `kwik.applications.kwik.Kwik` | unchanged | Builds the application; its lifespan starts the first time client uses it |
| `kwik_schema` | session | yes | `None` | new | Creates the tables on engine and drops them at the end; override to skip or change it |
| `no_user_context` | function | no | `kwik.crud.context.Context` | unchanged | Context over the test's AsyncSession |
| `permission_factory` | function | no | `collections.abc.Callable[..., collections.abc.Awaitable[kwik.models.user.Permission]]` | retyped | The factory is an async callable. No relationship is loaded |
| `postgres` | session | no | `testcontainers.postgres.PostgresContainer` | unchanged | PostgreSQL container on its own database |
| `regular_user` | session | yes | `kwik.models.user.User` | unchanged | Seeded once; detached, with its roles and permissions loaded, and put back to that after each test |
| `role_factory` | function | no | `collections.abc.Callable[..., collections.abc.Awaitable[kwik.models.user.Role]]` | retyped | The factory is an async callable. Relationships loaded with the object: `permissions` |
| `session` | function | yes | `kwik.database.KwikAsyncSession` | retyped | Rolled back after the test; the application gets its own sessions on the same connection |
| `settings` | session | no | `kwik.settings.BaseKwikSettings` | unchanged | Settings for the test container |
| `sibling_session` | function | no | `contextlib.AbstractAsyncContextManager[kwik.database.KwikAsyncSession]` | new | A second session on the test's connection |
| `sync_engine` | session | no | `sqlalchemy.engine.Engine` | new | Sync engine for code that stays sync |
| `sync_session` | function | no | `sqlalchemy.orm.Session` | new | Sync session on its own rolled-back connection |
| `task_runner` | function | no | `None` | new | Puts the transactions of every AsyncRunner on the test's connection |
| `user_factory` | function | no | `collections.abc.Callable[..., collections.abc.Awaitable[kwik.models.user.User]]` | retyped | The factory is an async callable. Relationships loaded with the object: `roles`, `roles.permissions` |

### Methods of `AsyncSession`, `AsyncEngine` and `AsyncConnection`

| Class | Method | Awaited | Used with `async with` |
|---|---|---|---|
| `AsyncConnection` | `aclose` | yes | no |
| `AsyncConnection` | `begin` | unless entered with `async with` | yes |
| `AsyncConnection` | `begin_nested` | unless entered with `async with` | yes |
| `AsyncConnection` | `begin_twophase` | unless entered with `async with` | yes |
| `AsyncConnection` | `close` | yes | no |
| `AsyncConnection` | `commit` | yes | no |
| `AsyncConnection` | `commit_prepared` | yes | no |
| `AsyncConnection` | `exec_driver_sql` | yes | no |
| `AsyncConnection` | `execute` | yes | no |
| `AsyncConnection` | `execution_options` | yes | no |
| `AsyncConnection` | `get_isolation_level` | yes | no |
| `AsyncConnection` | `get_nested_transaction` | no | no |
| `AsyncConnection` | `get_raw_connection` | yes | no |
| `AsyncConnection` | `get_transaction` | no | no |
| `AsyncConnection` | `in_nested_transaction` | no | no |
| `AsyncConnection` | `in_transaction` | no | no |
| `AsyncConnection` | `invalidate` | yes | no |
| `AsyncConnection` | `recover_twophase` | yes | no |
| `AsyncConnection` | `rollback` | yes | no |
| `AsyncConnection` | `rollback_prepared` | yes | no |
| `AsyncConnection` | `run_sync` | yes | no |
| `AsyncConnection` | `scalar` | yes | no |
| `AsyncConnection` | `scalars` | yes | no |
| `AsyncConnection` | `start` | yes | no |
| `AsyncConnection` | `stream` | unless entered with `async with` | yes |
| `AsyncConnection` | `stream_scalars` | unless entered with `async with` | yes |
| `AsyncEngine` | `begin` | no | yes |
| `AsyncEngine` | `clear_compiled_cache` | no | no |
| `AsyncEngine` | `connect` | unless entered with `async with` | yes |
| `AsyncEngine` | `dispose` | yes | no |
| `AsyncEngine` | `execution_options` | no | no |
| `AsyncEngine` | `get_execution_options` | no | no |
| `AsyncEngine` | `raw_connection` | yes | no |
| `AsyncEngine` | `update_execution_options` | no | no |
| `AsyncSession` | `aclose` | yes | no |
| `AsyncSession` | `add` | no | no |
| `AsyncSession` | `add_all` | no | no |
| `AsyncSession` | `begin` | unless entered with `async with` | yes |
| `AsyncSession` | `begin_nested` | unless entered with `async with` | yes |
| `AsyncSession` | `bind_mapper` | no | no |
| `AsyncSession` | `bind_table` | no | no |
| `AsyncSession` | `close` | yes | no |
| `AsyncSession` | `close_all` | yes | no |
| `AsyncSession` | `commit` | yes | no |
| `AsyncSession` | `connection` | yes | no |
| `AsyncSession` | `delete` | yes | no |
| `AsyncSession` | `delete_all` | yes | no |
| `AsyncSession` | `execute` | yes | no |
| `AsyncSession` | `expire` | no | no |
| `AsyncSession` | `expire_all` | no | no |
| `AsyncSession` | `expunge` | no | no |
| `AsyncSession` | `expunge_all` | no | no |
| `AsyncSession` | `flush` | yes | no |
| `AsyncSession` | `get` | yes | no |
| `AsyncSession` | `get_async_bind` | no | no |
| `AsyncSession` | `get_bind` | no | no |
| `AsyncSession` | `get_nested_transaction` | no | no |
| `AsyncSession` | `get_one` | yes | no |
| `AsyncSession` | `get_transaction` | no | no |
| `AsyncSession` | `identity_key` | no | no |
| `AsyncSession` | `in_nested_transaction` | no | no |
| `AsyncSession` | `in_transaction` | no | no |
| `AsyncSession` | `invalidate` | yes | no |
| `AsyncSession` | `is_modified` | no | no |
| `AsyncSession` | `merge` | yes | no |
| `AsyncSession` | `merge_all` | yes | no |
| `AsyncSession` | `object_session` | no | no |
| `AsyncSession` | `refresh` | yes | no |
| `AsyncSession` | `reset` | yes | no |
| `AsyncSession` | `rollback` | yes | no |
| `AsyncSession` | `run_sync` | yes | no |
| `AsyncSession` | `scalar` | yes | no |
| `AsyncSession` | `scalars` | yes | no |
| `AsyncSession` | `stream` | yes | no |
| `AsyncSession` | `stream_scalars` | yes | no |

<!-- api-table:end -->
