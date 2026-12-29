"""
Dotted names the conversion relies on, and what the API table says of them only in prose.

The classes of SQLAlchemy and FastAPI have no row in the table: each has one name here, whatever path imports it. The
factories and session context managers of kwik are rows of the table, but what they give is not.
"""

from __future__ import annotations

import builtins
from typing import Literal

SESSION = "sqlalchemy.orm.Session"
SESSIONMAKER = "sqlalchemy.orm.sessionmaker"
ENGINE = "sqlalchemy.Engine"
CONNECTION = "sqlalchemy.Connection"
SESSION_TRANSACTION = "sqlalchemy.orm.SessionTransaction"
TRANSACTION = "sqlalchemy.Transaction"
ASYNC_SESSION = "sqlalchemy.ext.asyncio.AsyncSession"
ASYNC_SESSIONMAKER = "sqlalchemy.ext.asyncio.async_sessionmaker"
ASYNC_ENGINE = "sqlalchemy.ext.asyncio.AsyncEngine"
ASYNC_CONNECTION = "sqlalchemy.ext.asyncio.AsyncConnection"
ASYNC_SESSION_TRANSACTION = "sqlalchemy.ext.asyncio.AsyncSessionTransaction"
ASYNC_TRANSACTION = "sqlalchemy.ext.asyncio.AsyncTransaction"
API_ROUTER = "fastapi.APIRouter"
FASTAPI = "fastapi.FastAPI"
STARLETTE = "starlette.applications.Starlette"
KWIK = "kwik.applications.kwik.Kwik"
ASYNC_RUNNER = "kwik.runner.AsyncRunner"
MAPPED = "sqlalchemy.orm.Mapped"
DECLARATIVE_BASE = "sqlalchemy.orm.declarative_base"
CONTEXT = "kwik.crud.context.Context"
AUTO_CRUD = "kwik.crud.autocrud.AutoCRUD"
KWIK_BASE = "kwik.models.base.Base"
SCENARIO = "kwik.testing.scenario.Scenario"
CONTEXT_SESSION = "session"
"""The attribute of a context that is its session."""
SESSION_FACTORY = "kwik.database.create_session_factory"

EXTERNAL_CLASSES = frozenset(
    {
        SESSION,
        SESSIONMAKER,
        ENGINE,
        CONNECTION,
        ASYNC_SESSION,
        ASYNC_SESSIONMAKER,
        ASYNC_ENGINE,
        ASYNC_CONNECTION,
        API_ROUTER,
        FASTAPI,
        ASYNC_RUNNER,
    }
)
"""Classes outside the project and the manifest whose call is known to give an instance."""

ASYNC_ONLY = frozenset(
    {
        *(ASYNC_SESSION, ASYNC_SESSIONMAKER, ASYNC_ENGINE, ASYNC_CONNECTION),
        *(f"sqlalchemy.ext.asyncio.{name}" for name in ("async_object_session", "create_async_engine")),
    }
)
"""What SQLAlchemy has for async code alone; for kwik, these are the names that the table calls new."""

DECLARING = frozenset({"attr", "attrs", "dataclasses", "pydantic", "sqlalchemy", "sqlmodel"})
"""The packages whose functions describe an attribute in the body of a class: the objects have another value there."""

SPELLINGS = {
    "sqlalchemy.orm.session.Session": SESSION,
    "sqlalchemy.orm.session.sessionmaker": SESSIONMAKER,
    "sqlalchemy.engine.Engine": ENGINE,
    "sqlalchemy.engine.base.Engine": ENGINE,
    "sqlalchemy.engine.Connection": CONNECTION,
    "sqlalchemy.engine.base.Connection": CONNECTION,
    "sqlalchemy.orm.session.SessionTransaction": SESSION_TRANSACTION,
    "sqlalchemy.engine.Transaction": TRANSACTION,
    "sqlalchemy.engine.base.Transaction": TRANSACTION,
    "sqlalchemy.ext.asyncio.session.AsyncSession": ASYNC_SESSION,
    "sqlalchemy.ext.asyncio.session.async_sessionmaker": ASYNC_SESSIONMAKER,
    "sqlalchemy.ext.asyncio.engine.AsyncEngine": ASYNC_ENGINE,
    "sqlalchemy.ext.asyncio.engine.AsyncConnection": ASYNC_CONNECTION,
    "sqlalchemy.ext.asyncio.session.AsyncSessionTransaction": ASYNC_SESSION_TRANSACTION,
    "sqlalchemy.ext.asyncio.engine.AsyncTransaction": ASYNC_TRANSACTION,
    "fastapi.routing.APIRouter": API_ROUTER,
    "fastapi.applications.FastAPI": FASTAPI,
    "sqlalchemy.orm.base.Mapped": MAPPED,
    "sqlalchemy.orm.decl_api.declarative_base": DECLARATIVE_BASE,
    "sqlalchemy.ext.declarative.declarative_base": DECLARATIVE_BASE,
    "sqlalchemy.engine.create_engine": "sqlalchemy.create_engine",
    "sqlalchemy.engine.create.create_engine": "sqlalchemy.create_engine",
    "sqlalchemy.ext.asyncio.engine.create_async_engine": "sqlalchemy.ext.asyncio.create_async_engine",
    "sqlalchemy.ext.asyncio.session.async_session": "sqlalchemy.ext.asyncio.async_session",
    "typing_extensions.cast": "typing.cast",
}
"""The other import paths of those names."""

FACTORY_RESULTS = {
    "kwik.database.create_engine": ENGINE,
    "kwik.database.create_async_engine": ASYNC_ENGINE,
    SESSION_FACTORY: SESSIONMAKER,
    "kwik.database.create_async_session_factory": ASYNC_SESSIONMAKER,
    "kwik.database.create_session": SESSION,
    "kwik.database.create_async_session": ASYNC_SESSION,
}
"""What a call of each factory of kwik gives."""

ASYNC_FACTORIES = {
    "kwik.database.create_engine": "kwik.database.create_async_engine",
    SESSION_FACTORY: "kwik.database.create_async_session_factory",
    "kwik.database.create_session": "kwik.database.create_async_session",
    "kwik.database.session_scope": "kwik.database.async_session_scope",
}
"""The async counterpart of each factory of kwik; ``rolled_back_session`` keeps its name."""

ASYNC_CLASSES = {
    SESSION: ASYNC_SESSION,
    SESSIONMAKER: ASYNC_SESSIONMAKER,
    ENGINE: ASYNC_ENGINE,
    CONNECTION: ASYNC_CONNECTION,
}
"""The class that annotations name in the place of each sync one."""

ASYNC_ITERATORS = {
    f"{module}.{name}": f"{module}.Async{name}"
    for module in ("typing", "collections.abc")
    for name in ("Iterator", "Generator", "Iterable")
}
"""What an async generator is annotated to give, for each annotation of a sync one."""

LIBRARY_FACTORIES = {
    "sqlalchemy.create_engine": ENGINE,
    "sqlalchemy.ext.asyncio.create_async_engine": ASYNC_ENGINE,
    "sqlalchemy.ext.asyncio.async_session": ASYNC_SESSION,
    "kwik.bridge.session": SESSION,
}
"""What a call gives of each factory that stays as it is: those of SQLAlchemy, and the sync view of the bridge."""

ANY_OBJECT = frozenset({None, "builtins.object", "typing.Any"})
"""The types that say nothing of an object."""
CAST = "typing.cast"
CONTEXT_MANAGER_TYPES = frozenset({"contextlib.AbstractContextManager", "typing.ContextManager"})
"""The annotations that say of an object only that ``with`` enters it."""
CALLABLES = frozenset({"collections.abc.Callable", "typing.Callable"})
MAKERS = {SESSION: SESSIONMAKER, ASYNC_SESSION: ASYNC_SESSIONMAKER}
"""The class of the factories of each class of sessions: also of a function or lambda that gives one."""

BEGINS = frozenset({"begin", "begin_nested", "begin_twophase"})
"""The methods that begin a transaction; a session has no ``begin_twophase``."""
TRANSACTIONS_OF = {
    SESSION: SESSION_TRANSACTION,
    CONNECTION: TRANSACTION,
    ASYNC_SESSION: ASYNC_SESSION_TRANSACTION,
    ASYNC_CONNECTION: ASYNC_TRANSACTION,
}
"""The class of the transactions of each of these."""
TRANSACTIONS = {(cls, method): made for cls, made in TRANSACTIONS_OF.items() for method in BEGINS}
"""The transactions that a call of a method, an ``await`` of it, and ``with`` all give."""
CURRENT_TRANSACTIONS = {
    (cls, method): made
    for cls, made in TRANSACTIONS_OF.items()
    for method in ("get_transaction", "get_nested_transaction")
}
"""Those that are begun already, which a plain method gives."""
TRANSACTION_METHODS = {
    "AsyncSessionTransaction": frozenset({"commit", "rollback"}),
    "AsyncTransaction": frozenset({"close", "commit", "prepare", "rollback"}),
}
"""The coroutines of the async transactions, which have no row in the table."""

OPTIONS = "execution_options"
"""The method that gives an engine or connection with other options: for an async connection, once it is open."""

METHOD_RESULTS = {
    (ENGINE, "connect"): CONNECTION,
    (ENGINE, OPTIONS): ENGINE,
    (SESSION, "connection"): CONNECTION,
    (CONNECTION, OPTIONS): CONNECTION,
    (ASYNC_ENGINE, "connect"): ASYNC_CONNECTION,
    (ASYNC_ENGINE, OPTIONS): ASYNC_ENGINE,
    **TRANSACTIONS,
    **CURRENT_TRANSACTIONS,
    **{(SCENARIO, method): SCENARIO for method in ("with_admin_user", "with_role", "with_user")},
}
"""What a call of a method gives, by the class that defines it."""

AWAITED_RESULTS = {
    (ASYNC_ENGINE, "connect"): ASYNC_CONNECTION,
    (ASYNC_SESSION, "connection"): ASYNC_CONNECTION,
    (ASYNC_CONNECTION, OPTIONS): ASYNC_CONNECTION,
    **TRANSACTIONS,
}
"""What awaiting the call of a method gives."""

ENTERED_RESULTS = {
    (ENGINE, "connect"): CONNECTION,
    (ENGINE, "begin"): CONNECTION,
    (CONNECTION, OPTIONS): CONNECTION,
    (ASYNC_ENGINE, "connect"): ASYNC_CONNECTION,
    (ASYNC_ENGINE, "begin"): ASYNC_CONNECTION,
    (SESSIONMAKER, "begin"): SESSION,
    (ASYNC_SESSIONMAKER, "begin"): ASYNC_SESSION,
    (ASYNC_RUNNER, "transaction"): ASYNC_SESSION,
    **TRANSACTIONS,
}
"""What ``with <instance>.<method>(...) as target`` binds."""

STARTED_CONNECTIONS = frozenset({("AsyncSession", "connection"), ("AsyncConnection", OPTIONS)})
"""
The coroutines that give a connection which is started already.

Only one that is not can be entered with ``async with``, and none can be with ``with``.
"""

OPENS = "AsyncEngine.connect"
GIVE_CONNECTIONS = frozenset({OPENS, "AsyncSession.connection", f"AsyncConnection.{OPTIONS}"})
"""The coroutines that give a connection, whose own methods are coroutines then."""

CLASS_ALIASES = {
    "kwik.crud.context.UserCtx": CONTEXT,
    "kwik.crud.context.MaybeUserCtx": CONTEXT,
    "kwik.crud.context.NoUserCtx": CONTEXT,
    "kwik.dependencies.context.UserContext": CONTEXT,
    "kwik.dependencies.context.NoUserContext": CONTEXT,
    "kwik.dependencies.api_key.ApiKeyContext": CONTEXT,
    "kwik.dependencies.session.Session": ASYNC_SESSION,
    "kwik.dependencies.token.AuthSessions": "kwik.auth.store.AuthSessionStore",
    "kwik.dependencies.users.current_user": "kwik.models.user.User",
    "kwik.dependencies.users.resolved_user": "kwik.models.user.User",
}
"""Rows of the table that are a class under another name in 2.0: they are taken as subclasses of it."""

ATTRIBUTE_TYPES = {
    (CONTEXT, CONTEXT_SESSION): ASYNC_SESSION,
    (CONTEXT, "user"): "kwik.models.user.User",
    (CONNECTION, "engine"): ENGINE,
    (ASYNC_CONNECTION, "engine"): ASYNC_ENGINE,
    (KWIK, "app"): FASTAPI,
    (FASTAPI, "router"): API_ROUTER,
}
"""The types of attributes of the classes of kwik, in 2.0, of SQLAlchemy and of FastAPI."""

CRUD_MODELS = {
    "kwik.crud.users._CRUDUsers": "kwik.models.user.User",
    "kwik.crud.roles.CRUDRole": "kwik.models.user.Role",
    "kwik.crud.permissions.CRUDPermission": "kwik.models.user.Permission",
}
"""The model of each CRUD class of kwik."""

CRUD_READS = {
    **dict.fromkeys(("get_by_email", "get_by_name", "authenticate", "purge_all_roles")),
    **dict.fromkeys(("change_password", "reset_password", "admin_reset_password")),
    **dict.fromkeys(("get_users_with", "get_users_without"), "kwik.models.user.User"),
    **dict.fromkeys(("get_roles", "get_roles_assigned_to", "get_roles_assignable_to"), "kwik.models.user.Role"),
    **dict.fromkeys(
        ("get_permissions", "get_permissions_assigned_to", "get_permissions_assignable_to"),
        "kwik.models.user.Permission",
    ),
}
"""
The methods of these classes, besides those of ``AutoCRUD``, that load objects and return them.

Without a class they give one object of the model, else a list of objects of that class. Not all of them apply the
``select_options`` of the class.
"""

CRUD_GIVES_BACK = {
    **dict.fromkeys(("assign_user", "assign_permission", "remove_user", "remove_permission"), "role"),
    **dict.fromkeys(("remove_all_users", "remove_all_permissions"), "role"),
    "is_active": "user",
}
"""Those that return an object that they are given, with the relationships that it had loaded, by its parameter."""

KWIK_RELATIONSHIPS = {
    ("kwik.models.user.User", "roles"): ("kwik.models.user.Role", True),
    ("kwik.models.user.Role", "permissions"): ("kwik.models.user.Permission", True),
    ("kwik.models.user.Role", "users"): ("kwik.models.user.User", True),
    ("kwik.models.user.Permission", "roles"): ("kwik.models.user.Role", True),
    ("kwik.models.api_key.ApiKey", "user"): ("kwik.models.user.User", False),
}
"""
What each relationship of the models of kwik gives, and whether it gives many.

Those that give many are ``lazy="raise"`` in 2.0; the user of a key is loaded with it.
"""

KWIK_PROPERTIES = {("kwik.models.user.User", "permissions"): ("roles", "permissions")}
"""The properties of these models that read relationships, with those that lead to what they give."""

KWIK_DEFERRED = {("kwik.models.user.Role", "user_count"): "deferred"}
"""The columns of these models that no query loads by itself; the CRUD classes of kwik load this one with a role."""

SESSION_CONTEXTS = {
    "kwik.database.session_scope": SESSION,
    "kwik.database.async_session_scope": ASYNC_SESSION,
    "kwik.testing.fixtures.transactions.rolled_back_session": SESSION,
}
"""
What ``with <call> as target`` binds, for each session context manager of kwik.

``rolled_back_session`` is a sync context manager in 1.x and an async one in 2.0: under ``async with`` it gives an
``AsyncSession``.
"""

DEPENDENCY_MARKERS = frozenset(
    f"{module}.{name}"
    for module in ("fastapi", "fastapi.params", "fastapi.param_functions")
    for name in ("Depends", "Security")
)
"""What says, in a default or in ``Annotated``, that FastAPI fills a parameter with the result of a function."""

SESSION_SCOPES = frozenset({"kwik.database.session_scope", "kwik.database.async_session_scope"})
"""The context managers that give the session they are given."""

LINKS = frozenset({"bind", "get_bind", "engine", "sync_session", "sync_engine", "sync_connection"})
"""Members of a session, engine or connection that lead to another one; what the others give is data."""
MEMBERS = {(SESSION, "bind"): "", (CONNECTION, "engine"): ENGINE}
"""Those that are async in an async object, with the sync class; ``bind`` is an engine or a connection."""

CONTEXT_NAMES = frozenset({"ctx", "context"})
"""Names that hold a kwik context by convention, when nothing says what they are."""

SYNC_MEMBERS = {"AsyncSession": "sync_session", "AsyncEngine": "sync_engine", "AsyncConnection": "sync_connection"}
"""The member of each async class that is the sync object inside it, which has the events."""
SYNC_LINKS = frozenset(SYNC_MEMBERS.values())
"""All of them."""

WITH_ATTRIBUTES = frozenset(
    {
        "types.SimpleNamespace",
        *(f"unittest.mock.{name}" for name in ("MagicMock", "Mock", "NonCallableMagicMock", "NonCallableMock")),
    }
)
"""What gets its attributes as keywords, and takes the place of other objects in tests."""
MOCKS = "unittest.mock."
"""What makes objects in the place of others, whatever they are given."""
TEST_CLIENTS = frozenset({"fastapi.testclient.TestClient", "starlette.testclient.TestClient"})
"""The clients that a test may make by hand, where kwik gives one."""
CLIENT = "client"
"""The fixture of kwik that gives its client."""
KWIK_APP = "kwik_app"
"""The fixture of kwik with the application that this client sends its requests to."""
KWIK_CLIENT = "kwik.testing.KwikClient"
"""The class of that client."""
CLIENTS = TEST_CLIENTS | {KWIK_CLIENT}
"""The clients that ``with`` or ``async with`` gives as they are."""
IDENTITY_CLIENT = "kwik.testing.client.IdentityAwareTestClient"
COUNTS_QUERIES = "kwik.testing.query_counting.assert_max_queries"
MOCK_MODULES = ("unittest.mock", "mock")
CLIENT_COROUTINES = frozenset(
    {"delete", "get", "head", "options", "patch", "post", "put", "query", "request", "send"},
)
"""The methods of ``TestClient`` that are coroutines of kwik's client."""
CLIENT_WITHOUT = frozenset(
    {
        *("app_state", "async_backend", "backend", "lifespan", "portal", "wait_shutdown", "wait_startup"),
        *("close", "stream", "websocket_connect"),
    }
)
"""The members of ``TestClient`` that kwik's client does not have, or that ``with`` cannot enter there."""
CLIENT_RESPONSES = frozenset({"httpx.Response", "requests.Response"})
"""What the responses of the client are annotated with in 1.x."""
RESPONSE = "httpx2.Response"
"""What they are in 2.0."""
KWIK_LOGGING = "kwik.logging"
"""The module of kwik's logger, which is the same in 2.0 and has no row in the table."""
GET_SESSION = "kwik.dependencies.session._get_session"
"""The dependency that gives a request its session."""
SESSION_GENERATORS = frozenset({GET_SESSION, "kwik.dependencies.session._commit_session"})
"""The dependencies of kwik that are generators: async ones in 2.0."""
MARKED_BY_KWIK = {
    "kwik.dependencies.api_key.ApiKeyContext": "kwik.dependencies.api_key._verify_api_key",
    "kwik.dependencies.context.NoUserContext": "kwik.dependencies.context._get_no_user_context",
    "kwik.dependencies.context.UserContext": "kwik.dependencies.context._get_user_context",
    "kwik.dependencies.filter_query.Filters": "kwik.dependencies.filter_query._filters",
    "kwik.dependencies.list_query.ListQuery": "kwik.dependencies.list_query._list_query",
    "kwik.dependencies.pagination.Pagination": "kwik.dependencies.pagination._parse_pagination_parameters",
    "kwik.dependencies.session.Session": GET_SESSION,
    "kwik.dependencies.settings.Settings": "kwik.dependencies.settings._get_settings",
    "kwik.dependencies.sorting_query.Sorting": "kwik.dependencies.sorting_query._parse_sorting_query",
    "kwik.dependencies.token.AuthSessions": "kwik.dependencies.token._get_auth_session_store",
    "kwik.dependencies.token.current_token": "kwik.dependencies.token.get_token",
    "kwik.dependencies.users.current_user": "kwik.dependencies.users._get_current_user",
    "kwik.dependencies.users.resolved_user": "kwik.dependencies.users._resolve_current_user",
}
"""The ``Annotated`` names of kwik, each with the function that its ``Depends`` has."""
GIVE_MARKERS = {
    "kwik.dependencies.permissions.has_permission": (
        "kwik.dependencies.permissions.has_permission.<locals>.check_permissions"
    )
}
"""The functions of kwik that give a ``Depends``, each with the function that this has."""
OF_ROUTERS = frozenset({"kwik.dependencies.api_key._verify_api_key", "kwik.dependencies.token.get_token"})
"""The functions in the ``dependencies`` of kwik's routers."""
OTHER_PARAMETERS = {
    GIVE_MARKERS["kwik.dependencies.permissions.has_permission"]: ("user, session", "pass the session after the user"),
    "kwik.dependencies.token._get_auth_session_store": (
        "request, session, settings",
        "pass the session and the settings after the request",
    ),
    "kwik.dependencies.token.get_token": (
        "payload",
        (
            "take the payload as a parameter of the route or dependency, `token: current_token` of "
            "`kwik.dependencies`; elsewhere, `decode_token` of `kwik.security` reads a token"
        ),
    ),
    "kwik.dependencies.users._get_current_user": (
        "user",
        (
            "take the user as a parameter of the route or dependency, `user: current_user` of `kwik.dependencies`; "
            "elsewhere, await `authenticate_from_token` of `kwik.security`"
        ),
    ),
    "kwik.dependencies.users._resolve_current_user": (
        "request, user",
        (
            "take the user as a parameter of the route or dependency, `user: resolved_user` of `kwik.dependencies`; "
            "elsewhere, await `authenticate_from_token` of `kwik.security`"
        ),
    ),
}
"""Those of these functions that take other arguments in 2.0: their parameters now, and what to do about a call."""

SYNC_FIXTURES = frozenset({"sync_session", "sync_engine"})
"""The fixtures of kwik that stay sync in 2.0."""
SYNC_COUNTERPARTS = {"session": "sync_session", "engine": "sync_engine"}
"""Those that a test of sync code asks for in the place of others."""
REQUEST = "request"
"""The fixture of pytest that leads to every other one, by its name."""
TASK_RUNNER = "task_runner"
"""The fixture of kwik that puts the transactions of an ``AsyncRunner`` on the connection of the test."""
KWIK_REQUESTS = {
    "admin_context": ("session", "admin_user"),
    "admin_user": ("settings", "engine", "kwik_schema"),
    "client": ("kwik_app", "session", "kwik_allowed_thread_prefixes"),
    "concurrent_client": (
        *("kwik_app", "settings", "engine", "kwik_schema", "admin_user", "regular_user"),
        *("engine_registry", "kwik_allowed_thread_prefixes"),
    ),
    "engine": ("settings", "engine_registry"),
    "identity_aware_client": ("client",),
    "kwik_app": ("settings", "auth_store"),
    "kwik_schema": ("engine",),
    "no_user_context": ("session",),
    "permission_factory": ("admin_context",),
    "regular_user": ("engine", "kwik_schema"),
    "role_factory": ("admin_context",),
    "session": ("engine", "kwik_schema", "admin_user", "regular_user"),
    "settings": ("postgres",),
    "sibling_session": ("session",),
    "sync_engine": ("settings", "kwik_schema", "engine_registry"),
    "sync_session": ("sync_engine", "admin_user", "regular_user"),
    TASK_RUNNER: ("session",),
    "user_factory": ("admin_context",),
}
"""
What the public fixtures of kwik request of each other in 2.0, which the API table does not say.

That of the table, the type, does not show that ``task_runner`` or ``admin_context`` are set up with the session.
"""

RUN_SYNC = "run_sync"
"""The method of ``AsyncSession`` and ``AsyncConnection`` that calls a function with their sync counterpart."""

THREAD_RUN_SYNC = "anyio.to_thread.run_sync"
"""A function of the same name that runs another one in a thread."""

THREAD_OFFLOADS = frozenset(
    {
        THREAD_RUN_SYNC,
        "asyncio.to_thread",
        "starlette.concurrency.run_in_threadpool",
        "fastapi.concurrency.run_in_threadpool",
    }
)
"""The functions that run their first argument in a thread."""
ANYIO_THREADS = THREAD_OFFLOADS - {"asyncio.to_thread"}
"""Those that do it in a thread of AnyIO, where a runner of kwik refuses to start an event loop."""

PARTIAL = "functools.partial"

APP_SESSION_FACTORY = ("state", "SessionLocal")
"""The attributes that lead from the FastAPI application to the session factory ``Kwik`` creates."""

ASYNCIO_RUN = "asyncio.run"
"""Starts an event loop for a coroutine, which fails where one runs already."""
RUNNING_LOOP = "asyncio.get_running_loop"
"""Gives the event loop that runs, and raises a ``RuntimeError`` where none does."""
LOOP_STARTERS = frozenset({ASYNCIO_RUN, "asyncio.Runner", "anyio.run", "asgiref.sync.async_to_sync"})
"""What starts an event loop, for a coroutine or for several."""
RUN_UNTIL_COMPLETE = "run_until_complete"
"""The method of an event loop that starts it."""
RUNNER_CALLS = frozenset({f"{ASYNC_RUNNER}.run", f"{ASYNC_RUNNER}.script"})
"""The methods of the runner that do so."""
COROUTINE_CONSUMERS = frozenset(
    {
        *(
            f"asyncio.{name}"
            for name in (
                *("run", "gather", "wait", "wait_for", "shield", "create_task", "ensure_future", "as_completed"),
                *("run_coroutine_threadsafe", "Task"),
            )
        ),
        "kwik.bridge.wait",
    }
)
"""The functions that take a coroutine and run it: what is given to them is not awaited in its place."""
CREATE_TASK = "asyncio.create_task"
GATHER = "asyncio.gather"
"""The one that runs all its arguments; of the others, it is the first one, or one of these names."""
CALL_COROUTINE_FUNCTIONS = DEPENDENCY_MARKERS | {
    *("kwik.database.after_commit", "kwik.runner.AsyncRunner.run", "kwik.runner.AsyncRunner.script"),
    *("anyio.run", "anyio.from_thread.run", "asgiref.sync.async_to_sync", "starlette.background.BackgroundTask"),
}
"""The functions that call a coroutine function they are given, and await it."""
START = "start"
CALL_COROUTINE_METHODS = frozenset(
    {
        *("add_task", START, "start_soon", "add_event_handler", "add_exception_handler"),
        *("add_api_route", "add_route", "push_async_callback", "push_async_exit"),
    }
)
"""The methods of applications, routers, background tasks, task groups and ``AsyncExitStack`` that do the same."""
COROUTINE_ARGUMENTS = frozenset({"arg", "awaitable", "coro", "coro_or_future", "fs", "fut", "future", "main"})
CONSUMERS_OF_MANY = frozenset({"asyncio.wait", "asyncio.as_completed"})
"""Those of them that take a list of coroutines, or another container of them, as one argument."""
COROUTINE_CONSUMER_METHODS = frozenset({"create_task", "ensure_future", RUN_UNTIL_COMPLETE, "start_soon"})
"""The methods of event loops and task groups that do the same."""
WAIT_FOR_ONE = frozenset({"asyncio.wait_for", "asyncio.shield"})
"""Those that do nothing else at the same time, when they are awaited at once."""
TAKE_COROUTINES = frozenset({"kwik.bridge.wait", "kwik.runner.AsyncRunner.run"})
"""The functions of kwik that run a coroutine; to any other one, it is a value like others."""
TAKE_COROUTINE_FUNCTIONS = ("anyio.", "asgiref.sync.async_to_sync", "fastapi.", "kwik.", "starlette.", "trio.")
"""The libraries that await what a function gives which they are given, where that is a coroutine function."""
STARTING_METHODS = frozenset({"start_soon", "start_task_soon"})
"""The methods of the task groups and portals of these that do, by their names alone."""
ASKS_FOR_AWAITABLE = frozenset({"inspect.isawaitable", "inspect.iscoroutine", "asyncio.iscoroutine"})
"""What code asks of a value that may be a coroutine, before it awaits it."""
COROUTINE_MEMBERS = frozenset(
    {"close", "send", "throw", "__await__", *(f"cr_{part}" for part in ("await", "code", "frame", "running"))}
)
"""The attributes that a coroutine has itself."""
ONLY_NEED_VALUES = frozenset(
    f"builtins.{name}"
    for name in (
        *("abs", "all", "any", "bool", "bytes", "callable", "divmod", "float", "format", "hasattr", "hash", "id"),
        *("int", "isinstance", "issubclass", "len", "max", "min", "pow", "print", "range", "repr", "round", "str"),
        *("sum", "type"),
    )
)
"""The functions of Python that neither run what they are given nor pass it on."""

SYNC_CONSUMERS = frozenset(
    {
        *(f"builtins.{name}" for name in ("map", "filter", "sorted", "min", "max", "iter")),
        *(f"functools.{name}" for name in ("reduce", "cmp_to_key")),
        *(
            f"itertools.{name}"
            for name in ("accumulate", "dropwhile", "filterfalse", "groupby", "starmap", "takewhile")
        ),
        *("atexit.register", "signal.signal", "threading.Thread", "threading.Timer", "weakref.finalize"),
        *("re.sub", "re.subn", "json.dump", "json.dumps", "json.load", "json.loads"),
        *("collections.defaultdict", "dataclasses.field"),
    }
)
"""The functions that call, without awaiting, a function they are given."""
GIVE_IT_ON = frozenset({"builtins.map", "itertools.starmap", "collections.defaultdict"})
"""Those of them that give on what the function gives them, and not what they were given themselves."""
SYNC_CONSUMER_PACKAGES = ("sqlalchemy.", "pydantic.")
"""The libraries that do so in every place that takes a function."""
FINALIZER = "addfinalizer"
"""The method of the ``request`` of pytest that does so when a test is over."""
SYNC_CONSUMER_METHODS = frozenset(
    {
        *("sort", "submit", "run_in_executor", "add_done_callback"),
        *("call_soon", "call_soon_threadsafe", "call_later", "call_at"),
    }
)
"""The methods of lists, executors, event loops and futures that do so."""
THREAD_CLASS = "threading.Thread"
"""The class whose objects run their ``run`` in a thread, once they are started."""
THREAD_CONSUMERS = frozenset({THREAD_CLASS, "threading.Timer"})
"""Those of these functions that call it in another thread."""
THREAD_CONSUMER_METHODS = frozenset({"submit", "run_in_executor"})
"""The methods that do."""

PASSED_ARGUMENTS = {
    "submit": 0,
    "run_in_executor": 1,
    "call_soon": 0,
    "call_soon_threadsafe": 0,
    "call_later": 1,
    "call_at": 1,
    "add_task": 0,
}
"""The methods that call a function with the arguments after it, with its position."""
PASSED_ITEMS = {
    **dict.fromkeys(("builtins.map", "builtins.filter", "functools.reduce"), 0),
    **dict.fromkeys((f"itertools.{name}" for name in ("dropwhile", "filterfalse", "takewhile")), 0),
    **dict.fromkeys((f"itertools.{name}" for name in ("accumulate", "groupby")), 1),
}
"""The functions that call one with the items of their other arguments, with its position."""
PASSED_UNPACKED = "itertools.starmap"
"""The one that calls it with the items of each item."""
KEY_CALLERS = frozenset(f"builtins.{name}" for name in ("sorted", "min", "max"))
"""The functions that call their argument ``key`` with the items of the others."""
STARTED_THREADS = {"threading.Thread": 1, "threading.Timer": 1}
"""The classes that call a function with the arguments in ``args`` and ``kwargs``, with its position."""

THREAD_ONLY_KEYWORDS = {THREAD_RUN_SYNC: frozenset({"abandon_on_cancel", "cancellable", "limiter"})}
"""The arguments of these functions that are for the thread; all the others go to the function that runs in it."""

SYNC_OBJECT_FUNCTIONS = frozenset(
    {
        "sqlalchemy.inspect",
        "alembic.migration.MigrationContext.configure",
        "alembic.runtime.migration.MigrationContext.configure",
    }
)
"""The functions that need a sync engine, connection or session, whatever they do with other objects."""
ALEMBIC_CONFIG, ALEMBIC_ATTRIBUTES = "alembic.config.Config", "attributes"
"""What a command of Alembic gets, and what has in it the objects for ``env.py``."""
SYNC_OBJECT_METHODS = frozenset({"create_all", "drop_all", "reflect"})
"""The methods of the metadata of SQLAlchemy that do."""
BIND = "bind"
"""The argument of these that is the engine or connection."""
CONNECTING = frozenset({"begin", "connect"})
"""The methods of an engine that do, when the engine is the sync one of an async session."""
TABLES = frozenset({"sqlalchemy.Table", "sqlalchemy.schema.Table", "sqlalchemy.sql.schema.Table"})
MODEL_TABLE = "__table__"
"""The attribute of a model with its table."""
TABLE_METHODS = frozenset({"create", "drop"})
"""The methods of a table that do."""
ONLY_OF_ENGINES = frozenset({"dispose"})
"""The methods of an engine that an object of another kind, such as a cache, does not have."""
SYNC_OBJECT_KEYWORD = "autoload_with"
"""The argument of ``Table``, and of what reads tables from a database, that does."""
SYNC_MAKERS = (SESSION, SESSIONMAKER)
"""The classes of SQLAlchemy, with those that derive from them, that make a sync session of whatever engine."""

TAKE_RESULTS = frozenset(
    {
        *("pydantic.BaseModel", "pydantic.main.BaseModel", KWIK_BASE),
        *("sqlalchemy.orm.DeclarativeBase", "sqlalchemy.orm.decl_api.DeclarativeBase"),
        *("fastapi.HTTPException", "fastapi.exceptions.HTTPException", "starlette.exceptions.HTTPException"),
        *(
            f"builtins.{name}"
            for name, cls in vars(builtins).items()
            if isinstance(cls, type)
            if issubclass(cls, BaseException)
        ),
    }
)
"""The classes that make data or an exception of what they are given: a coroutine is never right there."""
MODELS = ("pydantic.BaseModel", "pydantic.main.BaseModel")
"""The classes whose objects check what their attributes are given."""
DATACLASS = "dataclasses.dataclass"
DATACLASS_FIELD = "dataclasses.field"
HARMLESS_OPTIONS = frozenset({"eq", "frozen", "match_args", "order", "repr", "slots", "unsafe_hash", "weakref_slot"})
"""The options of a dataclass that change nothing of what its constructor takes."""
NAMED_TUPLE = "typing.NamedTuple"
PYTEST_PARAM = "pytest.param"
"""What stands for the values of a parametrized test, with other things that are said of them."""
NO_FIELDS = frozenset({"typing.ClassVar", "typing_extensions.ClassVar", "dataclasses.InitVar", "dataclasses.KW_ONLY"})
"""The annotations in the body of a dataclass that change what its constructor takes."""

CONFIGURE = "configure"
"""The method of a session factory that gives it an engine later."""
ASYNC_MAKERS = frozenset(
    {
        *(ASYNC_SESSION, ASYNC_SESSIONMAKER, ASYNC_ENGINE, ASYNC_CONNECTION),
        *(name for name, made in {**FACTORY_RESULTS, **LIBRARY_FACTORIES}.items() if ".asyncio." in made),
        *(name for name, made in SESSION_CONTEXTS.items() if made == ASYNC_SESSION),
    }
)
"""What makes an object of one of the async classes in 1.x too."""
NEED_ASYNC = frozenset({ASYNC_SESSION, ASYNC_SESSIONMAKER, *ASYNC_FACTORIES.values()})
"""What makes an async object of another one, and fails with a sync one."""

EVENT_DECORATOR = "sqlalchemy.event.listens_for"
EVENT_LISTEN = "sqlalchemy.event.listen"
EVENT_QUERIES = frozenset({"sqlalchemy.event.contains", "sqlalchemy.event.remove"})
"""The functions that only look a handler up, and never call it."""
LISTENER_FUNCTIONS = EVENT_QUERIES | {EVENT_DECORATOR, EVENT_LISTEN}
"""The functions whose first argument is the object that has the events: an async one has none."""
AFTER_COMMIT_EVENTS = frozenset({"after_commit", "after_transaction_end"})
"""The events of a session that ``kwik.database.after_commit`` is for."""
CONTEXT_MANAGER = "contextlib.contextmanager"
ASYNC_CONTEXT_MANAGER = "contextlib.asynccontextmanager"
CLOSING = "contextlib.closing"
NULL_CONTEXT = "contextlib.nullcontext"
"""A context manager for ``with`` and for ``async with``."""
GIVE_THEIR_ARGUMENT = frozenset({CLOSING, NULL_CONTEXT})
"""The context managers that give what they get."""
ENTERS: dict[str, Literal["run", "entered"]] = {"enter_async_context": "run", "enter_context": "entered"}
"""
The methods of ``contextlib.AsyncExitStack`` and ``ExitStack`` that do what ``async with`` and ``with`` do.

The one ``run``s what it is given, as ``held`` says it, and by the other one it is ``entered``.
"""
PLAIN_ENTER = "__enter__"
PLAIN_WITH = (f".{PLAIN_ENTER}", ".__exit__")
"""How the names of the methods end that a plain ``with`` calls."""
STARTS = frozenset({START, "__aenter__"})
"""The methods of a transaction or connection that do what ``await`` does."""
ABSTRACT = "abc.abstractmethod"

GETATTR, GLOBALS = "builtins.getattr", "builtins.globals"
NAMES_OF_CLASSES = ("cls", "class", "klass", "model", "type")
"""How the names of parameters and variables end that are given a class: a call of one makes an object."""
LIST_ATTRIBUTES = frozenset({"builtins.dir", "inspect.getmembers", "inspect.getmembers_static"})
"""The functions that give the names of all that an object has, its methods too, or all of it."""
DISPATCHERS = frozenset({"functools.singledispatch", "functools.singledispatchmethod"})
REGISTER = "register"
"""The method of a function under ``functools.singledispatch`` that adds one for another type."""
CACHES = frozenset({"functools.lru_cache", "functools.cache", "cachetools.cached"})
"""The decorators that keep what a function gives: a coroutine can only be awaited once."""
COROUTINE_DECORATORS = frozenset(
    {
        *("tenacity.retry", "stamina.retry", "backoff.on_exception", "backoff.on_predicate"),
        *("pydantic.validate_call", "typing_extensions.deprecated", "warnings.deprecated"),
    }
)
"""The decorators of libraries whose source asks whether the function is a coroutine function, and gives one then."""
ONLY_WARN = frozenset({"typing_extensions.deprecated", "warnings.deprecated"})
"""Those of them that do nothing around the call: they are right around a plain function that gives a coroutine too."""
AWAITABLES = frozenset(
    {
        *(f"{module}.{name}" for module in ("typing", "collections.abc") for name in ("Awaitable", "Coroutine")),
        *("asyncio.Future", "asyncio.Task"),
    }
)
"""The types that say that a function gives something to await."""
ASKS_FOR_COROUTINE = frozenset(
    {"inspect.iscoroutinefunction", "asyncio.iscoroutinefunction", "asgiref.sync.iscoroutinefunction"}
)
TASK_RUNNERS = frozenset(
    f"asyncio.{name}" for name in ("Runner", "TaskGroup", "get_event_loop", "get_running_loop", "new_event_loop")
)
"""What gives an object whose methods run the coroutines that they get."""
UNWRAP = "inspect.unwrap"
WRAPPER_ARGUMENTS = {"functools.update_wrapper": 0, UNWRAP: 0, CAST: 1}
"""The functions that give back one of their arguments, with its position."""

SAME_ITEMS = {
    **dict.fromkeys(
        (f"builtins.{name}" for name in ("list", "tuple", "set", "frozenset", "sorted", "reversed", "iter")), 0
    ),
    "copy.copy": 0,
    "collections.deque": 0,
    "builtins.filter": 1,
}
"""The functions that give the items of one of their arguments, with its position."""
ENUMERATE = "builtins.enumerate"
MAKES_TABLE = frozenset(
    {
        *(f"builtins.{name}" for name in ("dict", "list", "tuple", "set", "frozenset")),
        *(f"collections.{name}" for name in ("OrderedDict", "defaultdict", "deque")),
        "types.MappingProxyType",
    }
)
"""What makes a table with the items of a container, and with its named arguments."""
MAKES_DICTIONARY = frozenset({"builtins.dict", "collections.OrderedDict", "collections.defaultdict"})
"""Those of them that make a dictionary: a loop over one gives its keys."""
MAKES_NO_OBJECT = MAKES_TABLE | {"builtins.open", "builtins.str", "json.load", "json.loads"}
"""The functions whose results are no objects of the project, and have none of its functions as an attribute."""
JOINED_ITEMS = frozenset({ENUMERATE, "builtins.zip", "itertools.zip_longest"})
"""Those whose items are tuples of the items of their arguments."""
CHAINED_ITEMS = "itertools.chain"
FLATTENED_ITEMS = "itertools.chain.from_iterable"
BATCHED_ITEMS = "itertools.batched"
MAPPED_ITEMS = "builtins.map"
ITEM_METHODS = frozenset({"get", "pop", "popleft", "setdefault"})
"""The methods of a container that give one of its items."""
WITH_DEFAULT = frozenset({"get", "pop"})
"""Those that give their second argument when there is no such item."""
HARMLESS_METHODS = frozenset({"clear", "count", "discard", "index", "keys", "remove", "reverse", "sort"})
"""The methods of a container that give none of its items."""
SAME_ITEMS_METHODS = frozenset({"copy", "values"})
PAIR_METHOD = "items"
"""The method of a dictionary whose items are tuples with an item of it."""
PAIR_ITEM_METHOD = "popitem"
"""The one that gives such a tuple."""

SET_ITEM_METHODS = frozenset({"setitem", "delitem"})
"""The methods of ``monkeypatch`` that change an item, whose key is the second argument."""
REPLACING_METHODS = frozenset({"setattr", "object", "patch"})
"""The methods that put a value in the place of an attribute: those of ``monkeypatch``, and of ``mocker.patch``."""
REPLACING_FUNCTIONS = frozenset(
    f"{module}.patch{part}" for module in ("unittest.mock", "mock") for part in ("", ".object")
)
SIDE_EFFECT = "side_effect"
"""The argument of a mock with the function that it calls."""
CALLED_BY_MOCKS = frozenset({SIDE_EFFECT, "wraps"})
"""Those of the arguments of a mock: an ``AsyncMock`` awaits what a coroutine function there gives."""
ONLY_READ = frozenset(
    {
        *(
            f"builtins.{name}"
            for name in ("callable", "getattr", "hasattr", "hash", "id", "isinstance", "print", "repr")
        ),
        *("builtins.str", "functools.update_wrapper", "functools.wraps", "typing.get_type_hints"),
        *(
            f"inspect.{name}"
            for name in (
                *("getcomments", "getdoc", "getfile", "getfullargspec", "getmodule", "getsource", "getsourcefile"),
                *("getsourcelines", "isfunction", "ismethod", "isroutine", "signature"),
            )
        ),
    }
)
"""The functions that read something of a function they are given, and do not call it."""

LOG_METHODS = frozenset(
    {"critical", "debug", "error", "exception", "info", "log", "success", "trace", "warn", "warning"}
)
"""The methods of a logger, which put the arguments after a text into it."""

ASKS_WHAT_IT_IS = frozenset({"builtins.hasattr", "builtins.isinstance", "builtins.type"})
"""What code asks of an object before it does one thing or another."""

ONLY_LOOKED_AT = (ONLY_READ | ASKS_FOR_COROUTINE | {f"builtins.{name}" for name in ("bool", "len", "type")}) - {
    "builtins.getattr",
    "functools.update_wrapper",
}
"""Those that say something of a function or a table, or nothing, and give no part of it to anything."""

CONTAINERS = frozenset(f"builtins.{name}" for name in ("dict", "list", "set", "tuple"))
CONTAINER_METHODS = frozenset(
    {
        *("append", "copy", "discard", "extend", "get", "insert", "items", "keys", "pop", "remove", "setdefault"),
        *("update", "values"),
    }
)
PURE_CALLS = CONTAINERS | {
    *(f"builtins.{name}" for name in ("abs", "bool", "callable", "enumerate", "float", "frozenset", "hasattr", "int")),
    *(f"builtins.{name}" for name in ("isinstance", "issubclass", "len", "max", "min", "range", "repr", "reversed")),
    *(f"builtins.{name}" for name in ("sorted", "str", "sum", "type", "zip")),
    *(PARTIAL, CAST),
}
"""The functions that prepare arguments: calling them touches nothing but what they are given."""

GENERATOR_CONSUMERS = frozenset(
    f"builtins.{name}" for name in ("any", "all", "sum", "sorted", "list", "set", "tuple", "min", "max", "dict")
)
"""The functions that read an iterable to its end, and cannot read an async one; ``str.join`` is another."""
ITERATORS = GENERATOR_CONSUMERS | {
    *(f"builtins.{name}" for name in ("enumerate", "filter", "frozenset", "iter", "len", "map", "next", "zip")),
    *("collections.Counter", "collections.deque", "contextlib.closing", "functools.reduce"),
}
"""Those, and the others that take one for a sync iterator or a container, besides all of ``itertools``."""
ITERATING_METHODS = frozenset({"extend", "extendleft", "join", "update", "writelines", "writerows"})
"""The methods of containers, texts and files that do so."""
SYNC_GENERATOR_METHODS = frozenset({"__iter__", "__next__", "close", "send", "throw"})
"""The methods of a generator that an async one lacks."""

SEED_OPTION = "kwik.Kwik(seed_db=...)"
"""The argument that is awaited at the start of an application: a ``TypeError`` for what is no coroutine function."""
STORE_PROTOCOL = "kwik.auth.store.AuthSessionStore"
GET_STORE = "kwik.dependencies.token._get_auth_session_store"
STORE_OPTION = "auth_session_store"
STORE_FACTORY_OPTION = "auth_session_store_factory"
"""The argument of an application, and the name in its state, for a function that makes a store with a session."""
ON_ENGINE = "kwik.database.on_engine_created"
STORE_ARGUMENT = "store"
STORE_SESSION = "session"
"""The parameter of the constructor of a store that is a session, whatever its annotation says."""

CELERY = "celery."
TASK = "task"
SHARED_TASK = "shared_task"
EAGER_CALLS = frozenset({"run", "apply"})
"""The methods of a task that run it in their place, as a call of it does; the others send it to a worker."""
APPLY = "apply"
"""The one that a signature has as well, and what is made of several: a chain, a group, a chord."""
SIGNATURES = frozenset({"s", "si", "signature", "subtask"})
"""The methods of a task that give a signature of it; a call of one runs the task in its place."""
EAGER = "always_eager"
ALWAYS_EAGER = frozenset(f"{start}{EAGER}" for start in ("task_", "celery_task_", "celery_"))
"""The names, in small letters, of the setting that makes tasks run where they are sent."""
SOFT_TIME_LIMITS = frozenset(
    f"{module}.SoftTimeLimitExceeded" for module in ("celery.exceptions", "billiard", "billiard.exceptions")
)
"""What a worker raises in a task that takes too long: the runner cancels the coroutine then, and raises it itself."""

RUN_BLOCKING = "kwik.concurrency.run_blocking"
AFTER_COMMIT = "kwik.database.after_commit"
BRIDGE_WAIT = "kwik.bridge.wait"
BRIDGE_CALL = "kwik.bridge.call_sync"
THREADS = (
    THREAD_OFFLOADS
    | THREAD_CONSUMERS
    | {RUN_BLOCKING, AFTER_COMMIT, "asgiref.sync.sync_to_async", "starlette.background.BackgroundTask"}
)
"""What calls a plain function it is given in another thread, those of kwik 2.0 included."""
READ_IN_THREAD = (
    *(f"{package}.responses.StreamingResponse" for package in ("starlette", "fastapi")),
    *(f"{package}.concurrency.iterate_in_threadpool" for package in ("starlette", "fastapi")),
)
"""What reads a plain generator it is given in another thread."""
THREAD_METHODS = THREAD_CONSUMER_METHODS | {"add_task"}
"""The methods that do; ``add_task`` is that of background tasks."""
