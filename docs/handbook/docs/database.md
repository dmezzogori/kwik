---
title: Database
description: Async sessions, the connection pool, work after a commit, and database access outside a request
---

# Database

Kwik talks to PostgreSQL through SQLAlchemy’s asyncio extension and psycopg 3. Endpoints get their session through a [dependency](writing-endpoints.md#dependencies). This page is about what is behind it, and about code that runs outside a request.

## Engine and sessions {#engine-and-sessions}

At startup the application creates one `AsyncEngine` per worker process and puts a session factory into `app.state.SessionLocal`; at shutdown it closes both. The sessions are `KwikAsyncSession` objects, SQLAlchemy’s `AsyncSession` with [callbacks after a commit](#after-commit).

What reaches the database is awaited, what only changes the session is not:

```python
from sqlalchemy import select

projects = (await session.scalars(select(Project).where(Project.name == "alpha"))).all()
project = await session.get(Project, 42)

session.add(Project(name="beta", creator_user_id=user.id))
await session.flush()
await session.refresh(project, ["creator"])  # loads a relationship
await session.commit()
```

- **Nothing is loaded on access.** Reading a relationship or a deferred column that is not loaded raises; the error usually names `MissingGreenlet`. Load it with the query, see [Relationships in responses](writing-endpoints.md#relationships), or with `refresh` as above. `await project.awaitable_attrs.creator` also works for your own models, not for `User.roles`, `Role.permissions`, `Role.users` and `Permission.roles`, which are mapped with `lazy="raise"`.
- **Objects keep what is loaded after a commit** (`expire_on_commit=False`). A rollback expires them.
- **A session serves one task at a time.** Statements of one session cannot run at once, so do not use a session in `asyncio.gather`; give each task its own. Such code fails only sometimes: it seems to work where the session has its connection already, as on a route that has loaded the user, and raises `InvalidRequestError` where it has none yet.

Code that runs in the application but not in a request, such as a task that the lifespan starts, opens a session with `async_session_scope`:

```python
from kwik.database import async_session_scope

async with async_session_scope(session=app.state.SessionLocal(), commit=True) as session:
    ...
```

With `commit=True` it commits when the block completes; without it nothing is committed. An exception or a cancellation rolls back, and the session is always closed.

`Kwik(..., seed_db=seed)` calls the coroutine function `seed(session, settings)` at every start of a worker process and commits when it returns. Write it so that it can run again, and in several processes at the same time. `kwik.seed.seed_admin_user` is one that creates the [first administrator](authentication.md#first-administrator).

## Database connection pool {#database-connection-pool}

Kwik creates one SQLAlchemy engine per worker process, and each engine keeps its own
connection pool. Three settings size it. Like every setting, they take the `KWIK_` prefix
in the environment.

| Setting | Env variable | Default | Meaning |
|---------|--------------|---------|---------|
| `POSTGRES_POOL_SIZE` | `KWIK_POSTGRES_POOL_SIZE` | `10` | Connections the pool keeps open. |
| `POSTGRES_MAX_OVERFLOW` | `KWIK_POSTGRES_MAX_OVERFLOW` | `20` | Extra connections opened under load and closed when returned. |
| `POSTGRES_POOL_TIMEOUT` | `KWIK_POSTGRES_POOL_TIMEOUT` | `10.0` | Seconds a checkout waits for a free connection before raising `sqlalchemy.exc.TimeoutError`. A request then answers 503, if its answer has not begun. |

### What the size limits {#pool-size}

A request takes a connection with its first statement and gives it back with the commit,
before the response is sent. It needs no thread while it waits, so the number of requests
in progress has no limit of its own: the pool is what limits how many of them use the
database at the same time. The others wait in line.

- With short statements a few connections are enough. The process runs its Python code on
  one processor, and that is busy long before the pool is. More worker processes help then,
  not more connections.
- With slow statements the pool sets the pace: 30 connections and statements of 0.2 seconds
  give at most 150 requests per second.
- A request keeps its connection while it awaits something else, such as an external service
  or `run_blocking`. On every route of an `AuthenticatedRouter`, and on any other that needs
  the user of a bearer token, it has one before the endpoint begins, because Kwik loads the
  user first. Do slow work [after the commit](#after-commit), or call
  `await context.session.commit()` before it: that saves what was written so far and gives the
  connection back, and the objects stay loaded.
- The login and `POST /login/reset-password` hold no connection while they check or hash the
  password, which takes about 0.2 seconds of a processor. These have worker threads of their
  own, one for each processor. A [login limit](authentication.md#login-limit) keeps one client
  from having many passwords checked for an account. How many requests a client may send at all,
  Kwik does not limit: do that in front of the application.
- The methods of `crud_users` that check or hash a password do the same, if the session is in
  no transaction when you call them: they commit the transaction in which they read the user. A
  transaction that has begun stays open, with its connection, because it may hold work of
  yours, or settings such as those of `SET LOCAL`. So the routes that need the user of a bearer
  token keep their connection while they hash. In a route of your own you can call
  `await context.session.commit()` first, if nothing that was written so far has to be lost
  when the route fails, and if no setting such as those of `SET LOCAL` has to hold for what
  follows.
- A [WebSocket](writing-endpoints.md#websockets) or a [stream](writing-endpoints.md#streaming)
  keeps its connection until it commits.

## Why the checkout timeout is 10 seconds

When all `POSTGRES_POOL_SIZE + POSTGRES_MAX_OVERFLOW` connections are checked out, the
next request waits for one to come back. SQLAlchemy's default wait is 30 seconds. During
those 30 seconds more requests join the line, and then the request fails anyway. Most
reverse proxies time out sooner, so the client sees a gateway timeout rather than the real
cause.

At 10 seconds a starved request fails quickly. The client gets a 503 with a `Retry-After`
header, and one line in the log names the request and the size of the pool.
10 seconds is also shorter than the renewal interval of periodic work such as a
streaming connection that renews a lease every 15 seconds, so a starved renewal fails
before the next one is due, instead of overlapping it.

Raise it only if your requests legitimately queue for connections under normal load. In
that case, a larger pool is usually the better fix.

## Sizing the pool against the worker count

Every worker process (`BACKEND_WORKERS`) has its own pool. Together the workers can open:

```
BACKEND_WORKERS × (POSTGRES_POOL_SIZE + POSTGRES_MAX_OVERFLOW)
```

connections. That number must stay below the database server's `max_connections`, minus
the connections taken by other clients of the same database (background workers,
migrations, administration tools). Set `POSTGRES_MAX_CONNECTIONS` to the server's limit:
at startup Kwik logs a warning that names the three numbers when the product exceeds it.

`BACKEND_WORKERS` takes effect when Kwik starts the server: with `KWIK_APP_ENV=production`,
which requires `KWIK_SECRET_KEY`, `kwik.run(kwik_app)` starts gunicorn with that many workers.
`kwik_app` is the `Kwik` object, not its `.app`. If you start the server another way, set
`BACKEND_WORKERS` to the same number of workers, or Kwik cannot warn you.

Example: with 4 workers and the defaults, the workers can open 4 × 30 = 120 connections.
That is more than PostgreSQL's default `max_connections` of 100, so lower the overflow
(for example `POSTGRES_MAX_OVERFLOW=10`, giving 80) or raise the server's limit.

## When PostgreSQL gives no connection {#no-connection}

The pool opens a connection when a request needs one and none is free. PostgreSQL may refuse it, because it has as many as it takes (`sorry, too many clients already`) or because it starts or stops, or it cannot be reached at all. Nothing of the request was sent on that connection, so the client gets a 503 with a `Retry-After` header here too, and one line in the log has the method, the path and what PostgreSQL said. An endpoint that commits by itself, and then needs a connection again, can get a 503 after its first writes are stored; a client that tries again repeats them.

A wrong password or the name of a database that does not exist gives the same answer: the error of a connection has no code, only that text. Read the line before you raise a limit.

A connection that is lost later, during a statement or the commit, is a 500 with its traceback in the log. Nobody knows then whether the server has carried out the write.

## What a database error says {#error-values}

The errors of kwik’s engines name the statement, the constraint and the column, but not the values. An error that nobody catches goes to the log, and with it would go e-mail addresses and password hashes. Hidden are:

- the parameters of the statement;
- the detail of PostgreSQL, such as `Key (email)=(...) already exists`. It stays where it names only objects, types or processes: what depends on a table, a missing permission, two types that do not match, a deadlock (the SQLSTATE classes 0A, 25, 2B, 40, 42 without 42601, 53, 54, 55 and 57);
- the context, except for the lines that say where the error was raised: `PL/pgSQL function check_order() line 3 at RAISE`, or the table and the place of the row that a statement waited for.

`POSTGRES_HIDE_PARAMETERS=False` (`KWIK_POSTGRES_HIDE_PARAMETERS`) shows all of it, for example in local development; the `settings` fixture of the testing plugin does so too. Code that needs the hidden text finds it in the error: `error.params`, `error.orig.diag.message_detail` and `error.orig.diag.context`. PostgreSQL also writes the detail and the context to its own log, unless it is configured otherwise.

A value can still be in the message itself, as in `invalid input syntax for type integer: "abc"`; in the text, the hint or the detail that a function of your database gives to `RAISE`; and in the lines `LINE` and `QUERY`, which show a statement as it was sent. An error of psycopg that does not pass through SQLAlchemy, such as one of `cursor.copy`, is not changed.

## Work after a commit {#after-commit}

A mail or a task that is sent before the commit may speak of a row that never comes to exist. `after_commit` runs a callback once the transaction has committed:

```python
from kwik.database import after_commit


@projects_router.post("/", response_model=ProjectProfile)
async def create_project(project_in: ProjectDefinition, context: UserContext) -> Project:
    project = await crud_projects.create(obj_in=project_in, context=context)
    after_commit(context.session, announce, project.name)  # `announce` is your function
    return project
```

- The callbacks run in the order of their registration, after the commit and before the response is sent. A rollback of the whole transaction drops them.
- The release of a savepoint does not run them. The rollback of a savepoint (`begin_nested()`) drops the callbacks registered in it, with those of the savepoints inside it, and keeps the others. So a function that writes a row and registers a callback can be called inside a `begin_nested()` block.
- A coroutine function is awaited. Any other function runs in a worker thread, so it may block.
- An exception in a callback is logged; the other callbacks still run, and the client gets its normal response.
- Pass plain values, not ORM objects or the session.

A SQLAlchemy listener for `after_commit` on `Session` also fires, but it runs on the event loop, where a blocking call stops every request.

!!! note "A commit that is a rollback"
    When a statement has failed and your code catches the error and goes on, PostgreSQL answers the commit at the end with a rollback. That raises no error, and everything that the request has written is lost. Put a savepoint around a statement that may fail, or raise the error again. If callbacks wait for such a commit, they do not run, and the log has a warning.

## What a rollback does not undo {#after-rollback}

A file that a request has written, or a number that it has taken from another system, stays when the transaction is rolled back. `after_rollback` runs a callback when the transaction ends without a commit:

```python
from kwik.database import after_rollback


@projects_router.post("/{project_id}/number", response_model=ProjectProfile)
async def number_project(project_id: int, context: UserContext) -> Project:
    number = await registry.reserve()  # `registry` is a system of yours
    after_rollback(context.session, registry.release, number)
    return await crud_projects.update_from_values(entity_id=project_id, values={"number": number}, context=context)
```

It is the counterpart of `after_commit`, and the callbacks follow the same rules. For an upload there is nothing to register: [`store_file`](files.md#transaction) does it.

- A rollback of the transaction runs them: an error in the endpoint, a commit that PostgreSQL refuses, `rollback()`, and `close()` before any commit. A commit forgets them.
- When a savepoint is rolled back, the callbacks registered in it run at the end of the whole transaction, also if that commits.
- A commit that is cancelled, or that loses its connection, may have taken effect or not. Nobody can know, so neither these callbacks nor those of `after_commit` run, and the log has a warning.
- A task that is cancelled while callbacks run ends them. The log says how many have not run to their end.
- A process that is killed runs nothing. For what has to be right in the end, look from time to time for what nobody refers to.

A session with two engines commits on one connection after the other. If the second refuses, the first has committed, and the callbacks run all the same. If a statement has failed on one of the two and nobody has rolled back, PostgreSQL keeps what is on the other: then neither kind of callback runs, and the log has a warning. A session that has joined a transaction of its connection, as with `join_transaction_mode`, commits as far as SQLAlchemy says, and what the transaction around it does later does not count.

## Who created and changed a row {#audit-user}

A model with `RecordInfoMixin` has the columns `creator_user_id` and `last_modifier_user_id`. [AutoCRUD](autocrud.md#context-audit) sets them from its context, and so does `crud_api_keys` for a [class for API keys](authentication.md#api-key-columns) that has them. A row that your code adds to the session itself has nobody, unless Kwik knows who is at work:

```shell
KWIK_RECORD_AUDIT_USER=on
```

With this setting each row that a request writes gets the user who is signed in, by a bearer token, an API key, or `authenticate_from_token` in a WebSocket. During an [impersonation](authentication.md#impersonation) that is the user whose account it is, as for AutoCRUD. If a request signs in with a token and with a key, the one that is checked last counts. A [cookie session](cookie-sessions.md) is of somebody who is no user of Kwik, so its requests have none.

```python
@projects_router.post("/{project_id}/copy", response_model=ProjectProfile)
async def copy_project(project_id: int, context: UserContext) -> Project:
    project = await crud_projects.get_if_exist(entity_id=project_id, context=context)
    copy = Project(name=f"{project.name} (copy)")  # its creator_user_id is that of the request
    context.session.add(copy)
    await context.session.flush()
    return copy
```

A task has no request. It says who has started it, if it knows:

```python
from kwik.database import set_audit_user


async def _close_year(year: int, user_id: int) -> None:
    async with runner.transaction() as session:
        set_audit_user(session, user_id)
        ...
```

`set_audit_user` works in a request too, with the setting or without it. `None` takes the user away.

- What you set yourself stays: a value, also the one that the row has already, or a user in a relationship, as `Project(creator=user)`.
- A new row gets the creator, and a changed one the modifier. A row whose lists or relationships alone have changed is left as it is; the row at the other end, whose foreign key changes, gets the modifier.
- An `insert()` or `update()` statement writes what it says, and nobody else. So does an import with `session.execute(insert(Project), rows)`.
- A row that comes in with `session.merge()` keeps the modifier that it brings.
- The columns count, not the mixin: a model on Kwik’s `Base` with a column of one of the two names is treated the same.

## Timestamps and the time zone {#time-zone}

Every timestamp column of Kwik’s mixins holds UTC without a time zone. The database sets `creation_time` with `now()`, so Kwik assumes that the time zone of the database is UTC, and logs a warning at startup when it is not:

```sql
ALTER DATABASE my_database SET timezone TO 'UTC';
```

The application sets `last_modification_time` from its own clock on every update. A connection pooler that refuses startup options, or a database that does not answer in a few seconds, makes the check skip without a warning.

## Tasks and scripts {#tasks-and-scripts}

The tasks of most task queues and the code of a script are not async. An `AsyncRunner` runs coroutine functions for them:

```python
from kwik.crud import Context
from kwik.models.plain import Permission, Role, User  # noqa: F401 - Kwik's tables, or your own
from kwik.runner import AsyncRunner
from kwik.settings import BaseKwikSettings

runner = AsyncRunner(BaseKwikSettings)  # one per application, at module level


async def _rename_project(project_id: int, name: str, user_id: int) -> None:
    async with runner.transaction() as session:
        context = Context(session=session, user=await session.get_one(User, user_id))
        await crud_projects.update(entity_id=project_id, obj_in=ProjectUpdate(name=name), context=context)


def rename_project(project_id: int, name: str, user_id: int) -> None:  # register this one with the task queue
    runner.run(_rename_project, project_id, name, user_id)
```

- The argument of `AsyncRunner` is a function that returns the settings, such as the settings class. It is called at the first transaction and its result is kept. Without an argument the runner has the settings that you gave to [`use_settings`](writing-endpoints.md#use-settings).
- `runner.transaction()` commits when its block completes, unless you pass `commit=False`, and rolls back on an exception. It runs callbacks of `after_commit` too.
- Each `run` has an event loop, an engine and connections of its own, and closes them at its end. It can be called from several threads at once, but not where an event loop already runs, such as in an endpoint.
- `runner.transaction()` works only inside `run`, and in tests with `task_runner`. So code that an endpoint needs too takes the session or the context as a parameter.
- `run` returns what the coroutine returns. A context variable that the coroutine sets is not visible after it.

For a script, `runner.script(main)` runs `main` and exits with the status it returns:

```python
async def main() -> int:
    async with runner.transaction() as session:
        return 0 if await session.scalar(select(Project).limit(1)) else 1


if __name__ == "__main__":
    runner.script(main)
```

**Time limits.** When a signal handler raises, as the soft time limit of Celery does, the coroutine is cancelled at its next `await`, its transaction is rolled back, and `run` raises the exception of the handler. The coroutine itself sees a cancellation, so catch the exception around `run`, not inside. Synchronous code is not interrupted before the next `await`: a task with long computations needs a hard limit too. A commit that was already on its way may still take effect, so a retried task can do its work twice.

**Statements of a task that is gone.** The database can miss that a task was interrupted, or that its process was killed, while it works on a statement. PostgreSQL would then go on and hold the locks of the transaction until the statement ends. The connections of an `AsyncRunner` therefore set `client_connection_check_interval` to ten seconds: the server looks that often whether the client is still there, and ends the statement if not. This costs one round trip for each `transaction()` block.

- A value other than 0 that is set for the role, the database or the server stays. So does every value that your application sets in a `connect` listener on the engine (see [Watching the engines](#on-engine-created)): one that sets 0, and commits, turns this off.
- PostgreSQL before version 14, or on Windows, cannot do this. Tasks work there as before, and such a statement goes on.
- Behind PgBouncer in the mode `transaction` the setting stays on one of the connections that PgBouncer has to the server. Other clients use that connection later, and a task may get another one, without the setting. Set it for the role there: `ALTER ROLE my_role SET client_connection_check_interval TO '10s'`.

The engine of the application does not set it.

To test such code, see the [`task_runner` fixture](testing-fixtures.md#task_runner).

## Libraries that call back synchronously {#bridge}

Some libraries take functions from the application and call them synchronously, also from async code. Such a function cannot `await`. Call the library through `kwik.bridge.call_sync`, and its callbacks can use `wait`:

```python
from kwik.bridge import call_sync, wait
from kwik.crud import NoUserCtx, crud_users


class Hooks:
    def __init__(self, context: NoUserCtx) -> None:
        self.context = context

    def is_known(self, email: str) -> bool:  # called by the library
        return wait(crud_users.get_by_email(email=email, context=self.context)) is not None


async def sign_in(email: str, context: NoUserCtx) -> bool:
    return await call_sync(context.session, library.sign_in, Hooks(context), email)
```

`kwik.bridge.session()` gives a callback the synchronous view of the same session. The code still runs on the event loop: a blocking call goes to a thread with `wait(run_blocking(fn, ...))`.

## Synchronous sessions {#sync-factories}

`create_engine`, `create_session_factory`, `create_session` and `session_scope` in `kwik.database` make a synchronous engine and its sessions from the same settings. They are for programs that are synchronous themselves, such as Alembic’s `env.py`, or a library that asks for an `Engine`:

```python
from kwik.database import create_engine, create_session, session_scope
from kwik.settings import BaseKwikSettings
from sqlalchemy import func, select

engine = create_engine(BaseKwikSettings())
with session_scope(session=create_session(engine), commit=True) as session:
    print(session.scalar(select(func.count(Project.id))))
```

An `env.py` that takes its engine from `create_engine` needs no URI. One that gives the URI to Alembic’s `config.set_main_option` has to double each `%` in it, since Alembic reads a single one as the beginning of a variable: `settings.SQLALCHEMY_DATABASE_URI.replace("%", "%%")`. There is a `%` in the URI when the password contains an `@`, for example, which Kwik writes percent-encoded.

Do not use them in a coroutine, where they block the event loop. The CRUD classes need an async session, and `Context` refuses a synchronous one. The async counterparts are `create_async_engine`, `create_async_session_factory`, `create_async_session` and `async_session_scope`.

## Watching the engines {#on-engine-created}

`on_engine_created` registers a function that Kwik calls with every engine it creates: that of the application, one per `run` of an `AsyncRunner`, and the synchronous ones. Register it when the application is imported. It is the place for listeners and instrumentation:

```python
from kwik.database import on_engine_created
from sqlalchemy import Engine, event
from sqlalchemy.ext.asyncio import AsyncEngine


def watch(engine: Engine | AsyncEngine) -> None:
    sync_engine = engine.sync_engine if isinstance(engine, AsyncEngine) else engine
    event.listen(sync_engine, "before_cursor_execute", record_statement)  # your listener


on_engine_created(watch)
```

An instrumentation that takes one engine misses those that come later. OpenTelemetry’s `SQLAlchemyInstrumentor().instrument(engine=...)` is such a one, also when each engine is passed to it: it traces the statements of the first and of no other. `EngineTracer` of `opentelemetry.instrumentation.sqlalchemy.engine`, made for each engine in the callback, traces them all; that package does not document the class, so pin its version.
