---
title: Writing Endpoints
description: How to build a new REST endpoint in Kwik
---

This guide shows how to create a new API endpoint in Kwik. We’ll build a complete “Projects” feature end‑to‑end so you can follow along and reuse the pattern for your own modules.

What you’ll learn:

- The `AuthenticatedRouter` pattern used across Kwik
- How to declare routes with request/response schemas
- How to require permissions on endpoints
- How to use Kwik dependencies (session, context, settings, auth, queries)
- What `async def` asks of an endpoint, and how to load the relationships of a response
- How to annotate endpoints and raise framework exceptions cleanly

The examples belong to an application `myapp`. Its models, schemas and CRUD classes are in the [walkthrough](#example-projects); among the models are the classes for [the tables of Kwik](own-models.md).

## Quick Mental Model {#quick-mental-model}

- Router: Group endpoints by feature and enforce authentication globally.
- Dependencies: Small, composable helpers that parse queries, provide the DB session, the current user, the CRUD context, and the app settings.
- Permissions: Declarative access rules enforced via a lightweight dependency.
- Exceptions: Raise simple Kwik exceptions; they map to HTTP responses automatically.
- Coroutines: Endpoints are `async def`, and every call that reaches the database is awaited.


## The Router: AuthenticatedRouter {#router}

Kwik exposes an `AuthenticatedRouter` which adds bearer-token authentication to every route registered under it. You just pick a `prefix` and all endpoints defined in that router will require a valid access token.

Example (Projects):

```python
from kwik.routers import AuthenticatedRouter

projects_router = AuthenticatedRouter(prefix="/projects")
```

What every route of the router needs besides, such as a permission, goes into `dependencies`. They run after the authentication, in the order given:

```python
projects_router = AuthenticatedRouter(
    prefix="/projects", dependencies=[has_permission(ProjectPermissions.project_read)], tags=["Projects"]
)
```

Do not append to `projects_router.dependencies` for that: FastAPI copies the list when a route is declared, so a dependency that is added below a route does not run for it. Without `tags` the prefix is the tag in the OpenAPI document. `responses` says there which [errors](errors.md#responses) the routes answer. `ApiKeyRouter` takes the same arguments.

Under the hood, this attaches dependencies to all routes that check the token and its account. If the token is missing or invalid, or the account inactive, requests are rejected before hitting your handler.

The router is for HTTP routes, as `ApiKeyRouter` is: a WebSocket route belongs on a plain `APIRouter` and authenticates with `authenticate_from_token`, see [WebSocket Routes](#websockets).

Declare the routes with `get`, `post` and the other decorators, or with `add_api_route`. `route`, `add_route`, `websocket_route` and `add_websocket_route`, which every router has from Starlette, are not for these two: no dependency runs for what they declare, so anybody can call it, and it does not get the prefix of the router. Such a route logs a warning that names it, when it is declared or when a router that has it is included. An application that you `mount` on the router is not authenticated either, and gives no warning: FastAPI treats it as one that stands for itself.


## Defining Routes with Schemas {#defining-routes}

Endpoints in Kwik use Pydantic v2 schemas for validation and FastAPI’s `response_model` for responses. Keep handlers small and delegate data access to CRUD modules.

Minimal example – a read‑list pattern:

```python
from kwik.dependencies import ListQuery, UserContext
from kwik.schemas import Page, Paginated

from myapp.crud import crud_projects
from myapp.models import Project
from myapp.schemas import ProjectProfile


@projects_router.get("/", response_model=Paginated[ProjectProfile])
async def read_projects(q: ListQuery, context: UserContext) -> Page[Project]:
    total, data = await crud_projects.get_multi(context=context, **q)
    return {"total": total, "data": data}
```

Notes:

- `ListQuery` merges pagination, sorting, and filters into a single dict.
- `UserContext` carries both the DB session and (when available) the current user.
- Return simple dicts that match the response schema; FastAPI validates/serializes. `Page` is the type of the dict, with the rows as they come from the database, and `Paginated` the schema of the response.


## Async Endpoints {#async}

All requests of a worker process share one event loop. An endpoint that awaits the database lets the loop serve other requests meanwhile. This asks two things of your code.

**Await every call that reaches the database.** A coroutine that is not awaited does nothing, and as a condition it is always true. This guard lets everyone in:

```python
from kwik.crud import crud_users
from kwik.dependencies import UserContext, current_user
from kwik.exceptions import AccessDeniedError
from kwik.models import UserColumns


async def is_member(user: UserColumns, context: UserContext) -> bool:
    return await crud_users.has_roles(user=user, roles=["member"], context=context)


async def require_member(user: current_user, context: UserContext) -> None:
    if not is_member(user, context):  # wrong: a coroutine is true; write `not await is_member(...)`
        raise AccessDeniedError
```

`UserColumns` is what a type checker knows of the user; [with a class of your own](own-models.md#types) it is that class.

These find a missing `await`:

- mypy, with `enable_error_code = ["truthy-bool"]` and `check_untyped_defs = true`: it reports a dropped coroutine as `unused-coroutine` and one in a condition as `truthy-bool`. Kwik ships its types. mypy cannot tell for a value without a type, nor when the coroutine is assigned first and compared with `None` later. Give a list endpoint the return type `Page[Project]`, as [below](#example-projects), and not `Paginated[ProjectProfile]`, which is the schema of the response: mypy would report each of them as `return-value`, a code to keep on, because it also finds a coroutine that is returned without `await`.
- ty, which can do it as a check of its own that reports nothing else, for a project whose types are not all right yet. With this file, `ty check --config-file ty-await.toml src` fails on a coroutine that is dropped, tested in a condition or returned as the result:

  ```toml
  # ty-await.toml, for ty 1.5
  [rules]
  all = "ignore"
  unused-coroutine = "error"
  redundant-condition = "error"
  invalid-explicit-return = "error"  # also reports other results of a wrong type
  ```

  mypy has no such switch. `mypy src | grep -E "\[(unused-coroutine|truthy-bool|return-value)\]$"` shows the same three.
- The [testing plugin](testing.md#missing-awaits), which fails a test that leaves a coroutine without an `await`.
- The application at startup: it does not start with an endpoint or a dependency that gets a session, a context or the auth session store from Kwik directly and is not `async def`, not even one that only passes on what it gets. The `TypeError` names each of them, but not one that gets one of them through a dependency of your own.
- Python, with the warning `coroutine '...' was never awaited` on stderr, in production too, once per line of code.

**Do not block the loop.** While `time.sleep()`, a synchronous HTTP client, a large file or a long computation runs inside an `async def`, no request of the process moves on. Use an async library, or give the call to a worker thread with `run_blocking`:

```python
from fastapi import Response
from kwik.concurrency import run_blocking


@projects_router.get("/{project_id}/summary")
async def read_project_summary(project_id: int, context: UserContext) -> Response:
    project = await crud_projects.get_if_exist(entity_id=project_id, context=context)
    await context.session.commit()  # gives the database connection back meanwhile
    summary = await run_blocking(render_summary, project.name)  # `render_summary` is a plain, slow function
    return Response(summary, media_type="text/plain")
```

Give the function plain values. The session and its objects belong to the event loop and must not be used in the thread. Kwik hashes and checks passwords this way.

With `KWIK_EVENT_LOOP_STALL_SECONDS=1` the log says [which line blocks the loop](operations.md#blocked-loop) for longer than that.

A thread helps with calls that wait, and with those that free Python's interpreter lock while they work, as bcrypt does. A long computation in Python holds the lock: its thread takes turns with the event loop, and when several run at once, every other request of the worker waits for its turn. Give such work to a task queue ([`AsyncRunner`](database.md#tasks-and-scripts) is for Celery tasks that use the database) or to another process: `await asyncio.get_running_loop().run_in_executor(processes, compute, values)`, where `processes` is one `ProcessPoolExecutor(mp_context=multiprocessing.get_context("spawn"))` of `concurrent.futures` for the whole application. More workers help too. The first test that uses the pool fails for the threads that it leaves running: add `"QueueFeederThread"` and `"Thread-"` to [`kwik_allowed_thread_prefixes`](testing-fixtures.md#kwik_allowed_thread_prefixes-session).

A plain `def` endpoint still works for what needs no database: FastAPI runs it in a worker thread.


## Relationships in Responses {#relationships}

Kwik’s sessions load nothing on their own when an attribute is read. A relationship that a response contains has to be loaded by the query. Name it in the `select_options` of the CRUD class, and the methods of `AutoCRUD` load it:

```python
from sqlalchemy.orm import joinedload


class ProjectCRUD(AutoCRUD[UserCtx, Project, ProjectDefinition, ProjectUpdate, int]):
    list_allowed_fields = {"id", "name"}
    select_options = (joinedload(Project.creator),)
```

Use `joinedload` for a single object and `selectinload` for a collection. A query of your own adds the options itself: in a method of the class with `.options(*self.select_options)`, as `get_by_name` in the [walkthrough](#example-projects) does. [Other options for lists, for updates and for one call](autocrud.md#options) are possible too. `delete()` does not read with them: where the answer shows a relationship of the deleted row, give it `options=crud_projects.select_options`.

Without the option, FastAPI cannot build the response: the request fails with a `ResponseValidationError` that names the field, and the client gets a 500. It can go unnoticed at first: a `creator` that the session already holds, such as the current user, is found without a query. If the endpoint itself calls `ProjectProfile.model_validate(project)`, the client gets a 400 “Invalid request”, because Kwik maps `ValueError` to that and pydantic’s error is one. So an unexpected 400 can mean a relationship that was not loaded.

The relationships of Kwik’s own models (`User.roles`, `Role.permissions`, `Role.users`, `Permission.roles`) raise in the same way until they are loaded. They are for reading only: assigning to them saves nothing, `crud_roles` has the methods for that. Read them through `crud_users.get_roles` and `crud_users.get_permissions`, which go by the active roles only, and `crud_roles.get_users_with` and `crud_roles.get_permissions_assigned_to`, or load them with an option, for example `selectinload(User.roles).selectinload(Role.permissions)`.


## Requiring Permissions {#permissions}

Kwik adds a tiny permission checker you can attach to any route. You pass one or more permission names; if the current user doesn’t have them, the request is denied.

```python
from kwik.dependencies import has_permission

from myapp.permissions import ProjectPermissions


@projects_router.get(
    "/",
    response_model=Paginated[ProjectProfile],
    dependencies=(has_permission(ProjectPermissions.project_read),),
)
async def read_projects(q: ListQuery, context: UserContext) -> Page[Project]: ...
```

Multiple permissions can be checked at once:

```python
@projects_router.post(
    "/{project_id}/archive",
    dependencies=(has_permission(ProjectPermissions.project_update, ProjectPermissions.project_read),),
)
async def archive_project(project_id: int, context: UserContext) -> None: ...
```

The user needs all of them. Where one of several is enough, use `has_any_permission`:

```python
from kwik.dependencies import has_any_permission


@projects_router.get(
    "/{project_id}/history",
    dependencies=(has_any_permission(ProjectPermissions.project_read, ProjectPermissions.project_update),),
)
async def read_history(project_id: int, context: UserContext) -> list[str]: ...
```

Both raise `ValueError` where they are declared if they get no name, since such a check would let every signed-in user pass. A route that any signed-in user may call needs neither: the `AuthenticatedRouter` asks for the user already.

### Routes that say who may call them {#declared-access}

A route whose permission was forgotten looks like one that is meant for every signed-in user. So say it where you mean it, with `signed_in_only()`, and where a check of your own decides, with `declares_access(...)`:

```python
from kwik.dependencies import declares_access, signed_in_only


@projects_router.get("/mine", dependencies=(signed_in_only(),))
async def read_my_projects(context: UserContext) -> list[Project]: ...


@projects_router.post("/orders", dependencies=(declares_access(within_budget),))  # a dependency of yours
async def order(context: UserContext) -> None: ...
```

`declares_access` runs the check as `Depends` does; Kwik does not look at what it decides. Then have Kwik refuse the rest:

```python
kwik_app = Kwik(settings=BaseKwikSettings(), api_router=api_router, require_declared_access=True)
```

The application does not start while a route asks who is calling and says nothing more, and the `TypeError` names the method and the path of each such route. A gate counts wherever it is: on the route, on its router, where you include the router, or below another dependency. On the router it speaks for the routes that you add later too. Kwik’s own routes all say who may call them.

`route_access` gives the same as a list, for a test or for a page that shows who may do what:

```python
from kwik.routers import route_access


def test_only_these_routes_are_public() -> None:
    public = {(row.method, row.path) for row in route_access(app) if row.requires == "public"}
    assert public == PUBLIC_ROUTES
```

| `requires` | The caller |
|---|---|
| `"public"` | is not asked by Kwik |
| `"undeclared"` | is any signed-in user, and the route does not say so |
| `"signed_in"` | is any signed-in user |
| `"all"`, `"any"` | needs all, or one, of `permissions` |
| `"own"` | has to pass a check of yours |

A route with gates of several kinds has a row for each, and the caller has to pass them all. A route with the `current` of a [cookie session](cookie-sessions.md) has a check of yours. Kwik sees only dependencies, and only its own credentials: a route with a credential of yours, and a WebSocket that calls `authenticate_from_token`, are listed as public, unless they have a `declares_access`. Static files, a `frontend` of FastAPI, and an application that is mounted inside a middleware are not listed. A function that wraps a gate is no gate, also with `functools.wraps`: give it to `declares_access`.

## Defining New Permissions {#defining-new-permissions}

The names of Kwik’s own permissions are in `kwik.core.enum.Permissions`. A permission is a name, so an application defines its own in an enum of its own:

```python
# myapp/permissions.py
from kwik.core.enum import PermissionNamesBase


class ProjectPermissions(PermissionNamesBase):
    project_create = "project_create"
    project_read = "project_read"
    project_update = "project_update"
    project_delete = "project_delete"
```

The database needs a row for each of them, so that roles can grant them: `await seed_permissions(ProjectPermissions, context=context)`, of `kwik.seed`, creates those that are missing, see [the first administrator](authentication.md#first-administrator). A script for the first ones is described in [Wire It Into the API](#wiring).


## Kwik Dependencies (what to inject and when) {#dependencies}

All reusable route dependencies live in `kwik.dependencies`. Use these building blocks to keep handlers small and consistent.

### Settings {#use-settings}

Derive a class from `BaseKwikSettings` for the settings of your application, and give it to Kwik once:

```python
# myapp/settings.py
from kwik.settings import BaseKwikSettings, use_settings


class Settings(BaseKwikSettings):
    COMPANY: str = "Example"  # from KWIK_COMPANY


settings = use_settings(Settings)
```

`settings` reads as an instance of `Settings`, and a type checker knows its fields. Import it wherever you need a value, in an endpoint, a function or a task. `Kwik(api_router=api_router)`, `AsyncRunner()`, [`SmtpSender()`](mail.md#settings) and the [functions for files](files.md) then take the settings from there.

- **`use_settings` takes the class, or a function that returns the settings**, and no instance. They are made once, at the first read, so an import needs no environment variable. If one is missing, the first read raises the error, and the next read tries again.
- **Each read has the settings of the application that serves the request.** That matters when a process has several, as in tests: with `Kwik(settings=other)` the object has the values of `other` in every request of that application, also in a sync endpoint, a background task, a WebSocket, the `seed_db` and the lifespan. In a run of an `AsyncRunner` with a factory of its own it has the settings of that factory. Everywhere else it has those of the process, also in a thread that you start yourself. `run_blocking` and `asyncio.to_thread` keep those of the request.
- **Read a value where you need it.** `LIMIT = settings.LIMIT` at the top of a module makes the settings at the import, and keeps the value of the process for every application.
- **Call it once, in a module that the others import.** A second call is a `RuntimeError`. So is one after a function for files has read the environment, and the error has the file and the line of that.
- **An argument wins**: `Kwik(settings=...)`, `AsyncRunner(Settings)` and the others work as they do without `use_settings`. `Kwik` and `AsyncRunner` need the one or the other, and raise a `TypeError` without both. `Kwik` keeps its settings for its life. The object that `use_settings` has returned counts as no argument, so `Kwik(settings=settings, ...)` is the same as `Kwik(...)`. A copy of it, as `copy.deepcopy(settings)` makes one, is an instance of `Settings` of its own, and is an argument.
- **What comes out of a pickle is such an instance too**, with the values that were in use when it was made. So a process pool or a queue takes `settings` as an argument. A pickle has the secrets of the settings as they are, so keep it where you would keep these.

The dependency `Settings` gives an endpoint the same settings, those of the application that serves it:

```python
from kwik.dependencies import Settings


async def handler(settings: Settings) -> None: ...
```

In a test, `using` replaces what the object reads for the length of a block, also in a request:

```python
from kwik.testing import using

from myapp.settings import Settings


def test_the_letterhead():
    with using(settings=Settings(COMPANY="Bakery")):
        assert letterhead() == "Bakery"  # yours, which reads settings.COMPANY
```

An application that was made before the block keeps its settings for what Kwik itself does, such as the tokens, and the dependency `Settings` gives those too. Make the `Kwik` inside of the block, or give it the same settings, if these have to change as well.

Inside of the block, patch the instance that you gave to `using`, and not `settings`. `monkeypatch` takes a patch back when the test is over. By then the block has ended, and `monkeypatch.setattr(settings, "COMPANY", ...)` would write the value from the block into the settings of the process, where the next test finds it. A test without `using` can patch `settings` itself.

For a settings class of your own, give the type checker that class in the dependency, with the function behind `Settings`:

```python
from typing import Annotated

from fastapi import Depends
from kwik.dependencies import get_settings

AppSettings = Annotated[MySettings, Depends(get_settings)]
```

### Session

Provides a per‑request SQLAlchemy `AsyncSession` with automatic commit/close (`src/kwik/dependencies/session.py`). The commit happens after the endpoint returns and before the response is sent, so a client that acts on the response at once reads the committed write; if the endpoint raises, nothing is committed. Writes made later, while a streaming body is generated or in a background task, are committed when the session closes. Prefer using `UserContext`/`NoUserContext` instead of `Session` directly in handlers.

A statement that may fail goes into a savepoint. PostgreSQL refuses everything after an error until the transaction is rolled back, and a commit after an error that was only caught loses the writes without a word:

```python
from sqlalchemy.exc import IntegrityError


async def link_unless_gone(link: ProjectLink, context: UserContext) -> bool:
    try:
        async with context.session.begin_nested():
            context.session.add(link)
    except IntegrityError:
        return False
    return True
```

For a value that has to be unique, `refuse_duplicate` opens the savepoint, and tells a duplicate from every other violation, see [Duplicates](autocrud.md#duplicates).

`await context.session.rollback()` is the other way, but it undoes the whole request so far and expires what the session has loaded, `context.user` included: reading it afterwards raises `MissingGreenlet`, until `await context.session.refresh(context.user)` loads it again.

### Context (UserContext / NoUserContext)

Bundles the DB session and (for `UserContext`) the authenticated user (`src/kwik/dependencies/context.py`). Pass this to CRUD functions to keep data access uniform.

Example:

```python
from kwik.dependencies import UserContext


async def handler(context: UserContext) -> None: ...
```

### Authentication (current_user / current_token)

`current_user` gives you the authenticated user, an object of [your application's class](own-models.md#types); `current_token` exposes the decoded token payload (`src/kwik/dependencies/users.py`, `src/kwik/dependencies/token.py`). Clients send `Authorization: Bearer <token>`; see [Authentication and sessions](authentication.md) for refresh tokens and revocation.

Use `user: current_user` when you need ownership/auditing in the handler body.

### Permission guard

`has_permission(...)` is a decorator‑style dependency to enforce permissions at the route level (`src/kwik/dependencies/permissions.py`).

Example:

```python
from kwik.dependencies import has_permission

from myapp.permissions import ProjectPermissions

dependencies = (has_permission(ProjectPermissions.project_read),)
```

Write the names as Kwik stores them, in lower case and without spaces around them. `has_permission("Project:Read")` asks for the permission with exactly this name, if the database has one, and otherwise for `project:read`, with one query more. While both exist, neither stands for the other. When somebody deletes `Project:Read`, though, the holders of `project:read` pass, so rename such a permission, or the route, rather than keep both. A class that [replaces `has_permissions`](autocrud.md#overriding) gets the name as the route has written it.

### ListQuery (pagination, sorting, filters)

`ListQuery` combines pagination, sorting, and filters into a single input dict (`src/kwik/dependencies/list_query.py`).

- Pagination: `skip`, `limit`
- Sorting: `?sorting=id:desc,created_at` → `[('id', 'desc'), ('created_at', 'asc')]`. Anything else, such as `-id` or `id:DESC`, answers 400.
- Filters: key/value pair, e.g. `?filter_key=name&value=alpha`. One of the two without the other answers 422, so do not give a route with `ListQuery` a parameter `value` or `filter_key` of its own. The names of the parameters of a list, such as `limit` or `search`, are no names of a filter and answer 400.

A search is a dependency of its own, `Search`, which reads `?search=lamp`: see [Search](autocrud.md#search).


## Why `context` matters (CRUD boundary) {#context}

The `context` dependency is the bridge between your route and the data layer. It centralizes:

- The active SQLAlchemy session
- The current user (for auditing/ownership checks)

By always calling CRUD functions with `context=...`, your endpoints stay small and consistent, and all DB/session/user concerns remain in one place.


## Why `settings` matters (security/config) {#settings}

Many security utilities depend on application configuration (e.g., `SECRET_KEY`, token expiration). Inject `settings: Settings` whenever you need to:

- Create or validate tokens
- Access environment‑driven configuration (ports, DB, debug flags, etc.)

You should not instantiate settings manually inside handlers. Inject them with the dependency, or read the object of [`use_settings`](#use-settings), so that the same instance is used across the app.


## Annotating Endpoints Cleanly {#annotations}

Follow these conventions to keep handlers clear and type‑safe:

- Use explicit input schemas (e.g., `ProjectDefinition`, `ProjectUpdate`) and annotate return types with your response model types.
- Always pass `context: UserContext` (or `NoUserContext`) to CRUD functions.
- Use `current_user` when you need the user model (e.g., for ownership).

Example – update a project:

```python
from kwik.dependencies import UserContext

from myapp.crud import crud_projects
from myapp.models import Project
from myapp.schemas import ProjectProfile, ProjectUpdate


@projects_router.put("/{project_id}", response_model=ProjectProfile)
async def update_project(project_id: int, project_in: ProjectUpdate, context: UserContext) -> Project:
    return await crud_projects.update(entity_id=project_id, obj_in=project_in, context=context)
```


## Raising Exceptions the Kwik Way {#exceptions}

Raise the lightweight Kwik exceptions instead of FastAPI’s `HTTPException`. They’re converted into proper JSON responses by the global exception handler.

Common ones:

- `BadRequestError` → 400 Bad Request
- `DuplicatedEntityError` → 409 Conflict
- `NoAdministratorLeftError` → 409 Conflict, from [Kwik’s own routes](authentication.md#last-administrator)
- `AccessDeniedError` → 403 Forbidden
- `EntityNotFoundError` → 404 Not Found
- `AuthenticationFailedError` → 401 Unauthorized
- `InactiveUserError` → 400 Bad Request
- `TokenValidationError` → 400 Bad Request (invalid token)

Errors of your own, a code that a client can go by, and the errors of a route in the OpenAPI document are on a [page of their own](errors.md).

Example – conflict on creation:

```python
from kwik.exceptions import DuplicatedEntityError


@projects_router.post("/", response_model=ProjectProfile)
async def create_project(project_in: ProjectDefinition, context: UserContext) -> Project:
    existing = await crud_projects.get_by_name(name=project_in.name, context=context)
    if existing is not None:
        raise DuplicatedEntityError
    return await crud_projects.create(obj_in=project_in, context=context)
```

`BadRequestError("Name a year after 1900")` is for a request that is wrong in a way that its schema cannot tell. The client gets the text. Do not raise a `ValueError` for that. Kwik still answers one with 400, but `int()` and many libraries raise `ValueError` too, for mistakes of the server. So each one logs a warning with its class, the method and the path, and kwik 3 will answer it with 500. `BadRequestError` is a `ValueError` as well, so an `except ValueError` catches it.

### Errors of the database {#database-errors}

Some errors of the database are no mistake in your code. When nobody catches them, Kwik answers them, and the log gets one line without a traceback:

| Error | Answer |
|---|---|
| The pool has no free connection in time (`sqlalchemy.exc.TimeoutError`) | 503 Service Unavailable with `Retry-After` |
| PostgreSQL [refuses the connection](database.md#no-connection) or cannot be reached (`OperationalError`) | 503 Service Unavailable with `Retry-After` |
| A foreign key is violated, as by the deletion of a row that others refer to (`IntegrityError`) | 409 Conflict |
| Another request has deleted the row between the read and the update of this one (`sqlalchemy.orm.exc.StaleDataError`) | 409 Conflict |

Every other error of these classes stays a 500 with its traceback. An error of these classes that comes after the response has begun, in a background task or a streamed body, leaves the application as Starlette’s `RuntimeError: Caught handled exception, but response already started.`, with the original error as its cause. On a WebSocket only the timeout of the pool has an answer, before `accept()`; the others go on to the server, with their traceback in the log.

What your code catches does not get this far. An exception handler that you register for one of these classes, or for a wider one such as `SQLAlchemyError`, answers in the place of Kwik’s. Only the timeout of the pool needs one for `sqlalchemy.exc.TimeoutError` itself. A handler for `Exception` or for the status 500 gets only what no other handler answers. Yours can leave a part to Kwik with `return await integrity_error_handler(request, exc)`, from `kwik.exceptions`, or with `operational_error_handler` or `stale_data_error_handler`: these answer as in the table, or raise the error again.

For the foreign key the client reads `The request conflicts with other data`, and for the deleted row `The data has changed meanwhile, read it again`. The names of the constraint and of the table are only in the log. To say more to the client, catch the error where you know what it means. `delete()` sends its statement at once, so an `except` around it gets the error:

```python
from fastapi import status
from sqlalchemy.exc import IntegrityError

from kwik.exceptions import KwikError


@projects_router.delete("/{project_id}", response_model=ProjectProfile)
async def delete_project(project_id: int, context: UserContext) -> Project:
    try:
        return await crud_projects.delete(entity_id=project_id, context=context, options=crud_projects.select_options)
    except IntegrityError:
        raise KwikError(status.HTTP_409_CONFLICT, "The project still has tasks") from None
```

If the model has a `relationship()` to the rows that refer to it, SQLAlchemy first sets their foreign key to NULL. Where that column is `NOT NULL`, the error is another one, and a 500. With `passive_deletes="all"` in the relationship SQLAlchemy leaves these rows alone, and PostgreSQL refuses the deletion, which is the 409.


## Logging {#logging}

`kwik.logging.logger` is the logger of [loguru](https://loguru.readthedocs.io/). Its placeholders are braces:

```python
from kwik.logging import logger

logger.info("Project {} archived by user {}", project.id, context.user.id)
logger.exception("The export of project {} failed", project.id)  # with the traceback, in an `except` block
```

!!! warning "No `%s`"
    `logger.info("Project %s archived", project.id)`, as with `logging` of the standard library, writes `%s` and drops the value, without an error. A brace in such a message raises one. Never put text of a client into the message itself: give it as an argument.

`KWIK_LOG_LEVEL` sets the level, `INFO` unless given, and `configure_logging` the level, the format and the rest of the handler of Kwik; handlers of your own stay. The output has colours where loguru finds that they can be shown, as on a terminal; `configure_logging(colorize=True)` gives them everywhere. Started with `kwik.run`, the server logs at `LOG_LEVEL` of the settings too, which that variable sets as well.

With `KWIK_REQUEST_ID_HEADER` each request has [an id](operations.md#request-id), which is in all its lines and in the answer. With `capture_stdlib()` the lines of the server and of libraries are in [the same log](operations.md#one-log).

## Complete Walkthrough: Projects {#example-projects}

Below is a complete “Projects” walkthrough you can adapt in your app. It shows permissions, schemas, the CRUD class, and the router.

```python
# myapp/projects.py
from kwik.dependencies import ListQuery, UserContext, has_permission
from kwik.exceptions import DuplicatedEntityError
from kwik.routers import AuthenticatedRouter
from kwik.schemas import Page, Paginated

from myapp.crud import crud_projects
from myapp.models import Project
from myapp.permissions import ProjectPermissions
from myapp.schemas import ProjectDefinition, ProjectProfile, ProjectUpdate

projects_router = AuthenticatedRouter(prefix="/projects")


@projects_router.get(
    "/",
    response_model=Paginated[ProjectProfile],
    dependencies=(has_permission(ProjectPermissions.project_read),),
)
async def read_projects(q: ListQuery, context: UserContext) -> Page[Project]:
    total, data = await crud_projects.get_multi(context=context, **q)
    return {"total": total, "data": data}


@projects_router.post(
    "/",
    response_model=ProjectProfile,
    dependencies=(has_permission(ProjectPermissions.project_create),),
)
async def create_project(project_in: ProjectDefinition, context: UserContext) -> Project:
    existing = await crud_projects.get_by_name(name=project_in.name, context=context)
    if existing is not None:
        raise DuplicatedEntityError
    return await crud_projects.create(obj_in=project_in, context=context)


@projects_router.get(
    "/{project_id}",
    response_model=ProjectProfile,
    dependencies=(has_permission(ProjectPermissions.project_read),),
)
async def read_project(project_id: int, context: UserContext) -> Project:
    return await crud_projects.get_if_exist(entity_id=project_id, context=context)


@projects_router.put(
    "/{project_id}",
    response_model=ProjectProfile,
    dependencies=(has_permission(ProjectPermissions.project_update),),
)
async def update_project(project_id: int, project_in: ProjectUpdate, context: UserContext) -> Project:
    return await crud_projects.update(entity_id=project_id, obj_in=project_in, context=context)


@projects_router.delete(
    "/{project_id}",
    response_model=ProjectProfile,
    dependencies=(has_permission(ProjectPermissions.project_delete),),
)
async def delete_project(project_id: int, context: UserContext) -> Project:
    # `ProjectProfile` contains the creator.
    return await crud_projects.delete(entity_id=project_id, context=context, options=crud_projects.select_options)
```

What you’d have around it, besides the [permissions](#defining-new-permissions):

- The model (in `myapp/models.py`), with a relationship to the user who created the project:

  ```python
  from kwik.models import Base, RecordInfoMixin
  from kwik.models.plain import Permission, Role, User  # the tables of Kwik, or your own
  from sqlalchemy.orm import Mapped, mapped_column, relationship

  __all__ = ["Permission", "Project", "Role", "User"]


  class Project(Base, RecordInfoMixin):
      __tablename__ = "projects"

      id: Mapped[int] = mapped_column(primary_key=True)
      name: Mapped[str] = mapped_column(unique=True)
      description: Mapped[str | None]

      creator: Mapped[User] = relationship(foreign_keys="Project.creator_user_id")
  ```

- Schemas (in `myapp/schemas.py`):

  ```python
  from kwik.schemas import ORMMixin, UserProfile
  from pydantic import BaseModel


  class ProjectDefinition(BaseModel):
      name: str
      description: str | None = None


  class ProjectUpdate(BaseModel):
      name: str | None = None
      description: str | None = None


  class ProjectProfile(ORMMixin):  # with `id`
      name: str
      description: str | None = None
      creator: UserProfile
  ```

- The CRUD class (in `myapp/crud.py`); see [AutoCRUD](autocrud.md):

  ```python
  from kwik.crud import AutoCRUD, UserCtx
  from sqlalchemy import select
  from sqlalchemy.orm import joinedload

  from myapp.models import Project
  from myapp.schemas import ProjectDefinition, ProjectUpdate


  class ProjectCRUD(AutoCRUD[UserCtx, Project, ProjectDefinition, ProjectUpdate, int]):
      list_allowed_fields = {"id", "name"}  # what clients may sort and filter by
      select_options = (joinedload(Project.creator),)  # `ProjectProfile` contains it

      async def get_by_name(self, *, name: str, context: UserCtx) -> Project | None:
          statement = select(Project).options(*self.select_options).where(Project.name == name)
          return await context.session.scalar(statement)


  crud_projects = ProjectCRUD()
  ```

!!! tip "Use dependencies consistently"
    - Always pass `context` to CRUD functions.
    - Use `ListQuery` for collections, so pagination/sorting/filters stay uniform.
    - Inject `Settings` when you need application configuration.


## Wire It Into the API {#wiring}

After defining your router (e.g., `projects_router`), include it in the main API router and build the application:

```python
# myapp/main.py
from kwik import Kwik, api_router
from kwik.settings import BaseKwikSettings

from myapp.projects import projects_router

api_router.include_router(projects_router)

kwik_app = Kwik(settings=BaseKwikSettings(), api_router=api_router)
app = kwik_app.app
```

That’s it — you now have a fully authenticated, permission‑aware, typed endpoint that plays nicely with Kwik’s patterns. `uvicorn myapp.main:app --reload` starts it, and so does `kwik myapp.main:kwik_app`.

With [`use_settings`](#use-settings) in a module that `myapp/main.py` imports, it is `Kwik(api_router=api_router)`.

The tables, the permissions and a first user come from a script like `first_run.py` on the [home page](index.md). It imports `myapp.main`, so that the models are known, and creates the names in `ProjectPermissions`.


### What starts and stops with the application {#lifespan}

What each worker process needs besides, such as a client or a task of its own, goes into the lifespan of a router. It runs inside that of Kwik: it starts when the database is ready and the `seed_db` has run, and it stops before Kwik gives the database connections back.

```python
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI


@asynccontextmanager
async def rates_client(app: FastAPI) -> AsyncGenerator[None, None]:
    async with RatesClient() as client:  # yours
        app.state.rates = client
        yield


rates_router = APIRouter(lifespan=rates_client)
api_router.include_router(rates_router)
```

An error at the start ends the start of the application. For listeners and instrumentation of the database engine there is [`on_engine_created`](database.md#on-engine-created).

### Behind a proxy {#proxy}

Behind a proxy every connection comes from the proxy, which says in `X-Forwarded-For` and `X-Forwarded-Proto` who the client is. Kwik believes these headers only from a proxy that it trusts, since any client can send them. [Behind a proxy](proxy.md) says which setting to take, and has a complete configuration for nginx, Caddy and Traefik.

| Setting | Default | Meaning |
|---------|---------|---------|
| `KWIK_FORWARDED_ALLOW_IPS` | not set | The proxies that are believed: addresses or networks, separated by commas, as `10.0.0.1,10.1.0.0/16`. `*` believes everybody, so only where nobody but the proxy can connect. |
| `KWIK_PROXY_COUNT` | not set | How many proxies stand in front, where their addresses are not known, as in Docker. The client is then the entry that the outermost one has added. Believed are private addresses and a unix socket, or only `KWIK_FORWARDED_ALLOW_IPS` where that is set too. |
| `KWIK_PROXY_HEADERS` | true | Off, nobody is believed: `request.client` is whoever has opened the connection. |
| `KWIK_RESPONSE_COMPRESSION` | true | Off, Kwik does not compress the responses, and leaves it to the proxy. |

Without the first two it is as before these settings: the server that `kwik` starts goes by the variable `FORWARDED_ALLOW_IPS` of uvicorn and gunicorn, whose default is the host itself, and the application believes the host itself. If you start uvicorn yourself, it does not know these settings: give it `--forwarded-allow-ips`, or `--no-proxy-headers`, too.

### Pages of another origin {#cors}

A page that is served from another origin can call the application when `KWIK_BACKEND_CORS_ORIGINS` names the origin. Each of these settings is a list, separated by commas or in JSON:

| Setting | Default | Meaning |
|---------|---------|---------|
| `KWIK_BACKEND_CORS_ORIGINS` | none | The origins, as `https://app.example.com`. |
| `KWIK_BACKEND_CORS_ALLOW_METHODS` | `*` | The methods that a page may use. |
| `KWIK_BACKEND_CORS_ALLOW_HEADERS` | `*` | The headers that a page may send. |
| `KWIK_BACKEND_CORS_EXPOSE_HEADERS` | `content-disposition,retry-after,www-authenticate` | The headers of a response that a page can read, besides those that every page can. A list of yours takes the place of these three. The header with the [request id](operations.md#request-id) is always exposed. |


## Streaming Responses {#streaming}

An async generator can read from the request’s session while it produces the body:

```python
from collections.abc import AsyncGenerator

from fastapi.responses import StreamingResponse
from sqlalchemy import select


@projects_router.get("/export")  # declared before "/{project_id}", which would take the path
async def export_projects(context: UserContext) -> StreamingResponse:
    async def lines() -> AsyncGenerator[str, None]:
        projects = await context.session.stream_scalars(select(Project).order_by(Project.id))
        async for project in projects:
            yield f"{project.id};{project.name}\n"

    return StreamingResponse(lines(), media_type="text/csv")
```

The commit of the request happens before the first line is sent. A body that writes calls `await context.session.commit()` itself for what it has to keep: a client that leaves ends the generator at any point. The session keeps its database connection from the first statement of the body until the stream ends or the body commits.

With an event stream (`text/event-stream`) and with JSON lines (`application/jsonl` or `application/x-ndjson`) Kwik sends `X-Accel-Buffering: no`, so that nginx passes each line on at once. Other streams, such as the one above, nginx may take faster than the client reads, and the request gives its connection back sooner. A header that the route has set stays.


## WebSocket Routes {#websockets}

A WebSocket route can use `Session`, `Settings` and `AuthSessions`. The bearer dependencies, `UserContext` and the routers that require authentication need an HTTP request, so the route is declared on a plain `APIRouter` and authenticates with a token that the client sends:

```python
from fastapi import APIRouter, WebSocket, status
from kwik.crud import Context
from kwik.dependencies import AuthSessions, Session, Settings
from kwik.exceptions import KwikError
from kwik.security import authenticate_from_token

sockets_router = APIRouter()


@sockets_router.websocket("/projects/count")
async def count_projects(websocket: WebSocket, session: Session, settings: Settings, store: AuthSessions) -> None:
    await websocket.accept()
    token = await websocket.receive_text()
    try:
        user = await authenticate_from_token(token=token, settings=settings, session=session, store=store)
    except KwikError as error:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=error.detail)
        return
    context = Context(session=session, user=user)
    await session.commit()  # gives the database connection back while the socket waits
    async for _message in websocket.iter_text():
        total, _ = await crud_projects.get_multi(limit=1, context=context)
        await session.commit()
        await websocket.send_json({"total": total})
```

On an `AuthenticatedRouter` or an `ApiKeyRouter`, or on a router that one of them includes, such a route logs a warning when it is declared or included, and each connection fails with a `TypeError` that says the same. It works there only where `app.dependency_overrides` replaces the authentication, as in a test. One that is declared there with `websocket_route` or `add_websocket_route`, which come from Starlette, does connect, but without any authentication and without the prefix of the router. It logs a warning too; declare it as above.

The socket has one session for as long as it is open. Commit or roll back before you wait for the client, or each open socket holds a connection of the pool.

Kwik’s exception handler answers with an HTTP response, which a socket can take only before `accept()`. So catch a `KwikError` after it and close the socket yourself, as above; otherwise the client loses the connection without a reason. [`answer_for`](errors.md#answer-for) says what Kwik would answer any other error with.


## Overriding built-in routes {#overriding-built-in-routes}

Kwik ships routes for login, users, roles and permissions. An application that needs
different rules for one of them, for example a guard on `PUT /users/{user_id}/reset-password`,
re-declares the route on its own router and builds kwik's routes without it:

```python
from fastapi import APIRouter
from kwik.api import build_api_router

import myapp.models  # noqa: F401 - with the classes for the tables of Kwik, too
from myapp.user_overrides import user_overrides_router

api_router = APIRouter()
api_router.include_router(user_overrides_router)  # declares PUT /users/{user_id}/reset-password
api_router.include_router(
    build_api_router(
        exclude={
            ("PUT", "/users/{user_id}/reset-password"),  # overridden above
            ("DELETE", "/roles/{role_id}/users"),  # withdrawn, no replacement
        },
    ),
)
```

Each pair is a method and the route's full path. Excluding is what makes an override
complete. Registering your route first is enough for dispatch, but kwik's handler would
still be in the application, and OpenAPI would document it instead of yours. A route can
also be withdrawn by excluding it without declaring a replacement.

`build_api_router` raises `ValueError` when a pair matches no route, so a kwik upgrade
that renames or moves a route fails at import time instead of silently bringing back the
unguarded original. It also raises when a pair would drop a route that serves other
methods too.

An application that needs only a few of kwik's routes names those, with `only` in place of
`exclude`:

```python
build_api_router(only={("GET", "/users/me"), ("POST", "/login/test-token")})
```

Then a route that a later kwik adds is not served until you name it, where a list of
exclusions would let it through.

The override can add its rule and leave the rest to kwik's endpoint function, which is a
coroutine function like your own:

```python
# myapp/user_overrides.py
from kwik.api.endpoints.users import admin_reset_password
from kwik.core.enum import Permissions
from kwik.dependencies import AuthSessions, Settings, UserContext, current_token, has_permission
from kwik.exceptions import AccessDeniedError
from kwik.models import UserColumns
from kwik.routers import AuthenticatedRouter
from kwik.schemas import AdminPasswordReset, UserProfile

user_overrides_router = AuthenticatedRouter(prefix="/users")


@user_overrides_router.put(
    "/{user_id}/reset-password",
    response_model=UserProfile,
    dependencies=(has_permission(Permissions.password_reset),),
)
async def reset_password_of_another_user(
    user_id: int,
    obj_in: AdminPasswordReset,
    context: UserContext,
    settings: Settings,
    token: current_token,
    store: AuthSessions,
) -> UserColumns:
    if user_id == context.user.id:
        raise AccessDeniedError(detail="Change your own password with PUT /users/me/password")
    return await admin_reset_password(
        user_id=user_id, obj_in=obj_in, context=context, settings=settings, token=token, store=store
    )
```

### Your schemas in the routes of Kwik {#own-schemas}

Kwik's routes take and show the columns of Kwik. For the columns that your application has added to [its classes](own-models.md), give `build_api_router` schemas of yours:

```python
from kwik.api import RoleSchemas, UserSchemas, build_api_router

build_api_router(
    user_schemas=UserSchemas(
        registration=AppRegistration, update=AppUpdate, self_update=AppSelfUpdate, profile=AppProfile
    ),
    role_schemas=RoleSchemas(definition=AppRole, update=AppRoleUpdate, profile=AppRoleProfile),
)
```

Each is a class derived from the one of Kwik for its place, and what you leave out stays Kwik's. [Models of your own](own-models.md#schemas) has a whole example.

| Argument | Place | Derived from | Where |
|---|---|---|---|
| `user_schemas=UserSchemas(...)` | `registration` | `UserRegistration` | `POST /users/` |
| | `update` | `UserProfileUpdate` | `PUT /users/{user_id}` |
| | `self_update` | `UserSelfUpdate` | `PUT /users/me` |
| | `profile` | `UserProfile` | each answer with users, also those of `/login/test-token` and `/roles/{role_id}/users` |
| `role_schemas=RoleSchemas(...)` | `definition` | `RoleDefinition` | `POST /roles/` |
| | `update` | `RoleUpdate` | `PUT /roles/{role_id}` |
| | `profile` | `RoleProfile` | each answer with roles |
| `permission_schemas=PermissionSchemas(...)` | `definition` | `PermissionDefinition` | `POST /permissions/` |
| | `update` | `PermissionUpdate` | `PUT /permissions/{permission_id}` |
| | `profile` | `PermissionProfile` | each answer with permissions |

- **Call it after your models and after `use_crud_users`**, `use_crud_roles` and `use_crud_permissions`, since it looks at your classes and at the object for which you give schemas. A `use_crud_users` that comes after `user_schemas` is an error that names the line with `build_api_router`, and the other two are the same. Without schemas the order does not matter.
- **`self_update` is what an account may change about itself.** Leave out what an administrator should decide, such as a column that says what somebody may do or which rows they see. For the first there is a [guard](authentication.md#rights-by-column), for the second none. Each of its fields has to be in `update` too, because `crud_users.update` gets an object of that class from both routes, with only the sent fields set.
- **A new email still needs the current password** in `PUT /users/me`. The email that would be written counts, whatever its field is called in the request.
- **A column of yours on a role or a permission** needs `role_update` and `permission_update` together, when it is created and when it is changed: without both, a request that does so is a `403`. In a creation every column that the client sends counts, and a default that the schema fills in does not. In an update a column that comes back with the value that is stored is no change: a form can send back all that it was shown. For somebody without both permissions it is left out of the write, so a change that somebody else makes meanwhile stays. So somebody with the permission of the route alone can find out by trying what such a column holds, also where the profile leaves it out.
- **A relationship in a profile** has to be loaded by the `select_options` of `crud_users`, `crud_roles` or `crud_permissions`, see [Relationships in Responses](#relationships). Every route with that profile loads them. A class with [`list_options`](autocrud.md#options) has to name it there too, for the lists.
- **`exclude` and `only`** work as above.

A schema that could write anything but the columns that it declares is an error when the router is built, and so is a profile that shows the hash of a password. The text names the schema, each field and what to write. All but the last line of the table are about the schemas that write:

| Refused | Write |
|---|---|
| a field that is no column of your class, other than the `password` of a registration and the `current_password` of a self update | add the column, or leave the field out |
| `id`, `hashed_password`, `creation_time`, `last_modification_time`, `creator_user_id`, `last_modifier_user_id`, and any other primary key | nothing: the server decides these |
| a relationship, a synonym, a hybrid property, or a second attribute for a column of Kwik | the column, by the name of its attribute |
| `is_active` in `self_update` | nothing: no account switches itself on or off |
| a field of `self_update` that `update` does not have | the field in both |
| a computed field | the computed field in the profile |
| a `model_serializer` | a `field_serializer` |
| a serialization alias, also one from `alias=` or an `alias_generator` | `validation_alias=`, or `AliasGenerator(validation_alias=...)` |
| `extra="allow"` | `extra="ignore"` or `extra="forbid"` |
| a column of yours in a schema of users, while your `crud_users` replaces `has_permissions` and not `permission_names` | an override of [`permission_names`](autocrud.md#permission-source) |
| `hashed_password` in a profile, also under another name that your class has for the column, or as an alias | nothing: leave it out, and also what reads it, such as a hybrid property, an expression or a nested schema, which Kwik does not see. `id` and the audit columns may be in a profile |

A schema that is not derived from the one of Kwik is a `TypeError`, and everything in the table is a `ValueError`. A `field_serializer` for `is_active` has to give `True`, `False`, a number that is equal to 1 or 0, or `None`, which switches off and which your column and your profile both have to take. A `None` that the column refuses is an error of the database, and any other value a `TypeError` at the request.

A route of your own that calls `update_myself` with a schema of yours gives it the schema for an update as well: `update_schema=AppUpdate`. Without it that is `UserProfileUpdate`, and a field that this does not have is a `TypeError`.

With a schema of yours that has `extra="allow"`, which Kwik's routes do not take, an update writes nothing for a field with an alias of which the client sends both the alias and the name.
