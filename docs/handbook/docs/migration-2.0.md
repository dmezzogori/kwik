---
title: Migrating to kwik 2.0
---

# Migrating to kwik 2.0

kwik 2.0 is asynchronous: every public API that touches the database or the auth session store is a coroutine under
its existing name, and the sessions kwik hands out are SQLAlchemy `AsyncSession` objects. An application changes its
endpoints, dependencies, CRUD classes, tasks and tests. The routes that kwik ships stay the same, and
[its tables](#tables) need one migration.

Plan the work with these sections:

1. [The order of work](#order): what to do while the application is still on 1.18, and what comes after the upgrade.
2. [The conversion](#convert): what the tool `kwik-migrate` changes, and what it needs to know.
3. [What changes in the application](#application) and [in its tests](#tests), one subject at a time, with examples.
4. [How a missed `await` is found](#missed-await), and what nothing finds.
5. [When something fails](#errors): the errors that you will meet, with cause and remedy.
6. [The table of all names](#how-to-read-the-table), with what happens to each, and the [removed names](#removed-names).

## The order of work {#order}

Start from kwik 1.18. An application on an earlier version goes there first: the [changelog][changelog] has the steps.
Work on a branch. The tool changes files in place, so commit before each command.

`kwik-migrate` does most of the mechanical work. Its [README][tool] describes each step, option and limit in detail;
this page tells you what to plan for. The tool is not on PyPI, so do not install a package of this name from there.
`uvx` builds it from the repository of kwik, at the tag of 2.1. This alias for bash and zsh gives the command that the
rest of this page uses:

```bash
alias kwik-migrate='uvx --from "git+https://github.com/dmezzogori/kwik@v2.9.0#subdirectory=tools/kwik-migrate" kwik-migrate'
```

### Before the upgrade, on 1.18 {#prepare}

Two habits of 1.x code have no counterpart in an async session: relationships that load when they are read, and
`session.query(...)`. Both can go while the application is still on 1.18, where its own tests prove each change. What
you correct now, the tool converts later together with everything that depends on it. After the conversion the same
correction is work by hand.

**Relationships.** This command changes nothing. It lists the relationships and the deferred columns that load on
first access, and the methods of the models that read them:

```bash
kwik-migrate prepare lazy-loads src tests
```

Load each of them with its object, in the model or in the queries that need it:

```python
# Loads when it is read
books: Mapped[list[Book]] = relationship(back_populates="shelf")

# Loads with the shelf
books: Mapped[list[Book]] = relationship(back_populates="shelf", lazy="selectin")
```

`lazy="selectin"` can change what 1.x code gets, without an error. `create` and `session.refresh(shelf)` then load
`shelf.books` too, while it is still empty, and a book that is added afterwards with `shelf_id=shelf.id` is missing in
it. Load it again there: `session.refresh(shelf, ["books"])`. With the relationship in the `select_options` of the CRUD
class, 1.18 does not have this effect on `create`, but [2.0 does](#crud).

The list comes from the source alone. The recorder adds the loads that happen while your tests run, also those of
relationships that the list does not have (`LZ011`):

```bash
uv add --dev "kwik-migrate[recorder] @ git+https://github.com/dmezzogori/kwik@v2.9.0#subdirectory=tools/kwik-migrate"
uv run pytest -p kwik_migrate.recorder --kwik-recorder-identity-map
uv run kwik-migrate prepare lazy-loads src --recorded ".kwik-migrate/lazy-loads.json*"
```

In 1.x a test can hide such a load. The request works on the session of the test, so an endpoint finds loaded what the
test has loaded. In 2.0 the application has a session of its own, also in tests, and the same endpoint fails there.
With `--kwik-recorder-identity-map` the report says how many objects the tests hold during a request (`LZ013`). The
more they hold, the less a green test on 1.18 says about the loads of an endpoint.

The list does not have the relationships of kwik's own models. In 1.x each user comes with its `roles` and each role
with its `permissions`, and in 2.0 they [no longer do](#relationships). No report names a response model that reads one.
Search your schemas for the fields `roles`, `permissions` and `users`, and note the routes that return them: each needs
a loader option or a `refresh` in 2.0.

**Queries.** This command rewrites `session.query(...)` into `select(...)` where it can prove that both do the same,
and lists the rest:

```bash
kwik-migrate prepare query src tests --diff-out query.diff > query.txt
```

```python
# Before
books = session.query(Book).filter(Book.shelf_id == shelf.id).all()

# After
books = session.execute(select(Book).filter(Book.shelf_id == shelf.id)).scalars().unique().all()
```

Correct what the lists name, run the tests after each step, and commit. The two reports do not print a severity: the
[table of codes][tool-codes] says what is an `edit`. `LZ001` stays in the list when you load a relationship in the
queries and not in the model.

**Duplicates.** In 2.0 the names of roles and of permissions are unique, and a user has a role only once, as a role has
a permission. The [migration of the tables](#tables) fails where there are duplicates. 1.18 could write them in three
ways:

- `create` and `update` of `crud_roles` and `crud_permissions`, and so `PUT /roles/{id}` and `PUT /permissions/{id}`,
  took a name that existed.
- `create_if_not_exist` wrote a new row at each call when the name in `filters` had capitals or spaces around it, as in a
  seed with `filters={"name": "Editor"}`: the row has the name `editor`, and the filter did not find it. In 2.0 it does.
- Two requests at the same time could each write the same name or assignment.

This lists the duplicates:

```sql
SELECT 'permission' AS what, name, array_agg(id ORDER BY id) AS ids FROM permissions GROUP BY name HAVING count(*) > 1
UNION ALL
SELECT 'role', name, array_agg(id ORDER BY id) FROM roles GROUP BY name HAVING count(*) > 1
UNION ALL
SELECT 'user of a role', user_id || ', ' || role_id, array_agg(id ORDER BY id)
FROM users_roles GROUP BY user_id, role_id HAVING count(*) > 1
UNION ALL
SELECT 'permission of a role', role_id || ', ' || permission_id, array_agg(id ORDER BY id)
FROM roles_permissions GROUP BY role_id, permission_id HAVING count(*) > 1;
```

If there are any, look for tables of your own that refer to these rows. The SQL that removes the duplicates deletes
rows, and what that does to yours depends on the foreign key:

```sql
SELECT conrelid::regclass AS your_table, conname AS foreign_key, confrelid::regclass AS refers_to, CASE confdeltype
    WHEN 'c' THEN 'CASCADE: your row is deleted too, without an error'
    WHEN 'n' THEN 'SET NULL: your row loses the reference, without an error'
    WHEN 'd' THEN 'SET DEFAULT: your row gets the default as its reference, without an error if there is such a row'
    ELSE 'the DELETE fails, and nothing is changed'
END AS on_delete
FROM pg_constraint
WHERE contype = 'f'
AND confrelid IN ('permissions'::regclass, 'roles'::regclass, 'roles_permissions'::regclass, 'users_roles'::regclass)
AND conrelid NOT IN ('roles_permissions'::regclass, 'users_roles'::regclass);
```

Move the rows of each table that it lists to the row that stays. For a table that refers to `permissions`, copy the
first `UPDATE` of the SQL below, for one that refers to `roles` the `UPDATE` of `users_roles`. Put the name of your table
and of its column into the copy, and place it right after the original. If the column is part of something unique, such
as `(project, role_id)`, two of your rows can become equal, and the copy fails without changing anything: put a `DELETE`
before it that removes the row that would become a double. A reference to a row of `roles_permissions` or `users_roles`
itself needs an `UPDATE` of your own before the `DELETE` on that table.

Then run this in one transaction, best in the revision that adds [the constraints](#tables), before them, with
`op.execute("""...""")`. Nobody gains or loses a permission by it:

```sql
LOCK TABLE permissions, roles, roles_permissions, users_roles IN SHARE ROW EXCLUSIVE MODE;

-- Permissions: the row with the lowest id stays, and the roles that had another one get it.
UPDATE roles_permissions AS link SET permission_id = kept.id
FROM permissions AS other JOIN (SELECT name, min(id) AS id FROM permissions GROUP BY name) AS kept USING (name)
WHERE link.permission_id = other.id AND other.id <> kept.id;
DELETE FROM permissions AS other USING permissions AS kept WHERE other.name = kept.name AND other.id > kept.id;
DELETE FROM roles_permissions AS other USING roles_permissions AS kept
WHERE (other.role_id, other.permission_id) = (kept.role_id, kept.permission_id) AND other.id > kept.id;

-- Roles: of those with the same name, state and permissions the one with the lowest id stays, and gets their users.
CREATE TEMPORARY TABLE merged_roles ON COMMIT DROP AS
WITH described AS (
    SELECT id, name, is_active, ARRAY(
        SELECT permission_id FROM roles_permissions WHERE role_id = roles.id ORDER BY permission_id
    ) AS permissions
    FROM roles
)
SELECT other.id, min(kept.id) AS kept_id
FROM described AS other JOIN described AS kept USING (name, is_active, permissions)
GROUP BY other.id HAVING min(kept.id) < other.id;
UPDATE users_roles AS link SET role_id = merged_roles.kept_id FROM merged_roles WHERE link.role_id = merged_roles.id;
DELETE FROM users_roles AS other USING users_roles AS kept
WHERE (other.user_id, other.role_id) = (kept.user_id, kept.role_id) AND other.id > kept.id;
DELETE FROM roles_permissions AS link USING merged_roles WHERE link.role_id = merged_roles.id;
DELETE FROM roles USING merged_roles WHERE roles.id = merged_roles.id;
```

Roles that the first query still lists have the same name, but not the same permissions or `is_active`: as one role they
would give the users of one what only the other has. Give each a name of its own, or the same permissions, and run the
last one again. `has_roles` and `get_by_name` find a role only under its new name then.

**A look ahead.** The conversion can be tried without changing a file, as often as you like:

```bash
kwik-migrate convert . --dry-run --diff-out dry.diff > dry.txt
```

Its report shows what is worth correcting on 1.18. The most useful correction is an annotation: with `db: Session` on a
helper, the tool converts the helper and all that calls it; without it, the helper is in the list of what you do by
hand.

### The upgrade {#upgrade}

1. **Write the [settings](#convert-settings)**. Celery tasks need `runner`, and the module that it names, with an
   [`AsyncRunner`](#tasks) in it. Then **convert**, and commit the report and the diff with the code:

    ```bash
    kwik-migrate convert . --diff-out convert.diff > convert.txt
    ```

2. **Raise the dependency** to kwik 2.0 and add `kwik[testing]` to the development dependencies, since pytest and
   Testcontainers [no longer come with kwik alone](#settings-of-the-tests). Remove the recorder with
   `uv remove --dev kwik-migrate`, run your import sorter and formatter, and set the two
   [asyncio settings](#settings-of-the-tests) of pytest.
3. **Go through the list** in `convert.txt`, first what is an `edit`. Begin with a `CV026` for a
   [replaced method of `crud_users`](#override-contract), and go on with the functions that others call.
4. **Convert again**, into other files (`second.txt`, `second.diff`): the second report does not repeat everything that
   the first one asks you to look at. The second run finds the calls of the functions that you made `async def` by hand.
   Repeat this until each entry that is left is right as it is.
5. **[Migrate the tables](#tables)** of kwik in each database, before 2.0 starts on it. Tests that run your migrations
   need it too.
6. **Set `SESSION_ACCESS_TOKEN_EXPIRE_MINUTES`** if the application has an auth session store and sets
   `ACCESS_TOKEN_EXPIRE_MINUTES`, which [no longer counts](#application-settings) for the tokens of a session.
7. **Run the tests and a type checker**, which [finds calls without `await`](#missed-await). Look up what fails under
   [When something fails](#errors), and in the `review` entries of the first report.
8. **Start the application.** It does not start while a [`def` endpoint or dependency](#endpoints) still gets the
   session, a context or the auth session store from kwik, and the error names each of them. It logs a warning when
   the tables are not migrated. Run each task and each script once.

A report without an `edit` is where the tests begin. It does not say that the application works. Few edits together
with few conversions mean that the tool found little of the application: see the settings `async_roots` and `stores`.

## The conversion {#convert}

`convert` makes each function that reaches kwik or a session `async def`, awaits its calls, and changes sessions,
fixtures, tests and Celery tasks to match. It rewrites only what it can prove right and lists everything else.

### Settings {#convert-settings}

They are optional, and live in the `pyproject.toml` of the application:

```toml
[tool.kwik-migrate]
tests_path = "tests"
keep_sync = ["app.tools", "app.export:main"]
async_roots = ["app.handlers"]
stores = ["app.auth.Store"]
runner = "app.jobs.runner:runner"
blocking_modules = ["app_sdk.client"]
```

| Setting | What it is for |
|---|---|
| `tests_path` | The directory of the tests, relative to the project. |
| `keep_sync` | Modules and functions that stay synchronous, such as an offline tool or a script for Alembic. |
| `async_roots` | Functions that the event loop runs where the tool cannot see it, such as those in a dispatch table or a registry. They are converted, and so is what they call. |
| `stores` | Classes that hold a session, such as an auth session store. |
| `runner` | The [`AsyncRunner`](#tasks) that the Celery tasks go through. |
| `blocking_modules` | Libraries whose calls block, such as the client of a file storage. The report then names each call that would stop the event loop. |
| `exclude` | Paths to leave out. |
| `manifest_overlays` | Files that describe functions of another package of yours that become coroutines too. |

The [README][tool-settings] has the exact form of each value and the options of the command line.

### The report {#convert-report}

Each entry has a place, a code, a severity, what was found, and mostly a fix:

```text
src/app/jobs.py:21: CV022 [edit] `app.jobs.hourly` uses `AsyncSession.execute` without awaiting: in a function that stays sync
    fix: await it in the event loop, or add the function that calls it to `async_roots`
```

| Severity | What you do |
|---|---|
| `edit` | Change it by hand, before the application runs on 2.0. |
| `review` | Look at it. Many of these are right as they are. |
| `info` | Nothing. |

Each code belongs to a family, except for `PARSE` and `REPORT`, which name a file or a part of the report that failed:

| Family | What is in it |
|---|---|
| `prepare` | Lazy loads and `session.query`. Go back to 1.18 and use the `prepare` commands: that is less work. |
| `conversion` | The code of the application: calls that nothing awaits, code that has to stay sync, tasks, sessions. |
| `blocking` | Calls that would stop the event loop. See [Blocking calls](#blocking). |
| `test` | Mocks, patches and fixtures of the tests. |

What each code means is in the [table of report codes][tool-codes] of the README.

## What changes in the application {#application}

The examples use the models below. They leave out the schemas, the CRUD classes `crud_shelves` and `crud_books`, the
router `shelves_router = AuthenticatedRouter(prefix="/shelves")`, and the imports that a file of an application has
anyway. As a parameter of an endpoint or a dependency, `Session` and `Settings` are those of `kwik.dependencies`.
Elsewhere, `Session` is the class of SQLAlchemy and `Settings` the settings class of your application.

```python
class Shelf(Base, RecordInfoMixin):
    __tablename__ = "shelves"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    exports: Mapped[int] = mapped_column(default=0)
    books: Mapped[list[Book]] = relationship(back_populates="shelf")


class Book(Base, RecordInfoMixin):
    __tablename__ = "books"

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(unique=True)
    shelf_id: Mapped[int] = mapped_column(ForeignKey("shelves.id"))
    shelf: Mapped[Shelf] = relationship(back_populates="books")
```

### Endpoints and dependencies {#endpoints}

Each function that gets the session, a kwik context or the auth session store becomes `async def` and awaits what it
calls:

```python
# 1.18
@shelves_router.delete("/{shelf_id}")
def delete_shelf(shelf_id: int, context: UserContext) -> None:
    crud_shelves.delete(entity_id=shelf_id, context=context)
```

```python
# 2.0
@shelves_router.delete("/{shelf_id}")
async def delete_shelf(shelf_id: int, context: UserContext) -> None:
    await crud_shelves.delete(entity_id=shelf_id, context=context)
```

Change all of them, also those that only pass on what they get. The application does not start while a `def` endpoint or
dependency gets one of the three (`Session`, a context, `AuthSessions`) from kwik: a `TypeError` names each of them.
Tests with `client` start the application, so they fail with this error too. A call in such a function that blocks goes
through [`run_blocking`](#blocking).

The error does not name a function that gets one of them through a dependency of your own, nor a `def` function that
you give to `BackgroundTasks` or that replaces a dependency in `dependency_overrides`. Look for these yourself. Nor can
kwik see an `await` that is missing in an `async def`, and such a line may not fail. Without its `await`, the second
version above answers 200 and deletes nothing: the call only makes a coroutine, which nobody runs. A guard is worse,
because it lets everyone in:

```python
async def require_librarian(user: current_user, context: UserContext) -> None:
    if not crud_users.has_roles(user=user, roles=["librarian"], context=context):  # `await` is missing
        raise AccessDeniedError
```

`has_roles(...)` without `await` is a coroutine, and that is always true, so the guard never raises.
[How a missed `await` is found](#missed-await) says what finds such a line.

A `def` endpoint that gets none of the three and calls no coroutine can stay as it is. FastAPI runs it in a worker
thread, as before.

The dependencies of kwik keep their names, and each is an `async def` now. This matters where your own code calls kwik
directly. These calls check nothing without `await`: `require_active_session`, `authenticate_from_token`,
`forbid_privilege_escalation`, which also takes `context=` now, and the endpoint functions of kwik, such as
`read_users`.

These rules of authentication and access are new:

- On a route with API key authentication (`ApiKeyRouter`), the API key alone decides who made the request, also when a
  bearer token is sent along: `current_user`, `current_token` and `UserContext` answer 401 there. Use `resolved_user` or
  `ApiKeyContext`.
- An `AuthenticatedRouter` checks the account on each of its routes, also where the endpoint asks only for
  `current_token` or for the session: it refuses the token of an account that is inactive or gone. Such a route sends
  one statement more than before, and holds a connection of the pool from its start, as a route that asks for the user
  always did. If it then waits for something else, call `await session.commit()` first, which gives the connection back
  ([the pool](database.md#pool-size)). A route that asked for the user already sends the same statements.
- Whoever impersonates has to hold the permission `impersonification` and, with the privilege escalation guard on, each
  permission that the user holds, on each request and whichever route began the impersonation. If your application
  starts one itself, with `open_session` or `create_token` and `impersonator_user_id=`, grant these permissions to those
  who may use that route.
- A new name for a permission takes `role_update` as well as `permission_update`, with the privilege escalation guard on
  or off.
- The privilege escalation guard refuses more: taking away from others what the caller lacks, and a new name for a role
  that grants it. See [Privilege escalation guard](authentication.md#escalation-guard).

`ApiKey.last_used_at` is no longer exact: it may be a minute old, because a request writes it only when the stored time
is older than that. It does so when the key is accepted, before the endpoint runs, so a request that fails then counts
too, unless its session was in a transaction already. If your override of `_get_session` gives a session whose
`get_bind` sends only flushes to the primary database, let it send each `Update` there too, or this write fails and the
request answers 500.

kwik commits the session itself once it has read the key of a request or the user of a login, so an endpoint with an API
key begins outside of a transaction. A handler of SQLAlchemy's commit events that you register before runs then too,
whatever the request does later. A callback of [`after_commit`](#after-commit) waits for your commit.

Raise `kwik.exceptions.BadRequestError` where you raised a `ValueError` to answer 400 with a text for the client. It is
a `ValueError` too, and the one that kwik raises for a wrong filter or sort field and a wrong path of an upload. Any
other `ValueError` still gets a 400, but logs a warning, and kwik 3 will answer it with 500: look for
`kwik 3 will answer with 500` in the log of your application.

A request that waits in vain for a connection of the pool answers 503 and not 500. If your application registers
exception handlers of its own, note that an error goes to the handler of its closest class: one for `SQLAlchemyError` no
longer gets that timeout, and one for `ValueError` no longer gets a `BadRequestError`, which kwik raises in its place.
Register yours for `sqlalchemy.exc.TimeoutError` and `BadRequestError` to answer them.

### Replacing methods of `crud_users` {#override-contract}

kwik's own dependencies and routes call the methods of the instance `crud_users`. An application that replaces some of
them keeps this contract: the names and the keyword arguments stay, each method that queries is `async def`, and
`has_permissions`, `has_roles`, `get_permissions` and `get_roles` take `context=`, whose session they use.

`has_permissions` and `get_permissions` have to agree. The [escalation guard](authentication.md#escalation-guard) asks
the first what the caller holds, and the second what protects the account that the caller acts on. A class that gives an
account more in `has_permissions` than its roles grant, and leaves `get_permissions` as it is, leaves that account
without protection: somebody who may only reset passwords can take it over. The other way round nothing opens: what your
`get_permissions` leaves out of a role protects the account all the same.

And the rule must rest on something that nobody can write who should not have the rights. The guard compares what two
accounts hold at the moment of a request, so it does not see that a change of a field will give one of them more. The
email is such a field: users change their own with `PUT /users/me`, `user_update` changes that of others, and
`user_create` chooses it. A rule for the addresses of a domain gives its rights to whoever takes such an address.

Since kwik 2.3 there is one method for such a rule, from which both follow, so they cannot disagree. Replace this one, and not the two ([another rule for permissions](autocrud.md#permission-source)):

```python
from kwik.crud import CRUDUsers, MaybeUserCtx, crud_users
from kwik.models import Permission, User
from sqlalchemy import select

director_ids = set[int]()  # filled at the start, from the settings of the application


class LibraryUsers(CRUDUsers):
    async def permission_names(self, *, user: User, context: MaybeUserCtx) -> frozenset[str]:
        if user.id in director_ids:
            return frozenset(await context.session.scalars(select(Permission.name)))
        return await super().permission_names(user=user, context=context)


crud_users.__class__ = LibraryUsers
```

kwik 3.0 has the function `use_crud_users` in place of the last line: see
[the parts of kwik that you replace](migration-3.0.md#parts).

In 1.x `has_permissions` found the session through the user object, and the other three read `user.roles`. In 2.0 all
four query through the context, so they work whatever the user has loaded, and also for one that belongs to no session.

The report has a `CV026` for a replacement without `context`. Correct these entries first. Until then, each route with
`has_permission(...)`, each request with an impersonation token and each action that the escalation guard checks answer
500, since kwik passes `context` to your `has_permissions`, and in the guard to your `get_permissions` too. The report
has no such entry for a function that is assigned to `crud_users` or to its class, as in
`crud_users.has_permissions = my_function`: look for these yourself.

### Sessions and `kwik.database` {#sessions}

| 1.18 | 2.0 |
|---|---|
| `session.query(Book).all()` | `(await session.scalars(select(Book))).all()` |
| `session.execute(...)`, `scalar(...)`, `scalars(...)`, `get(...)`, `merge(...)`, `refresh(...)`, `delete(...)`, `flush()`, `commit()`, `rollback()` | the same with `await` |
| `session.add(...)`, `add_all(...)`, `expunge(...)` | unchanged, no `await` |
| `with session.begin_nested():` | `async with session.begin_nested():` |
| `savepoint = session.begin_nested()` | `savepoint = await session.begin_nested()` |
| `with app.state.SessionLocal() as session:` | `async with app.state.SessionLocal() as session:` |
| `with session_scope(session=..., commit=True):` | `async with async_session_scope(session=..., commit=True):` |
| `create_engine(settings)` | `create_async_engine(settings)` |
| `create_session_factory(engine)`, `create_session(engine)` | `create_async_session_factory(engine)`, `create_async_session(engine)` |

The [last table of this page](#methods-of-asyncsession-asyncengine-and-asyncconnection) says for each method whether it
is awaited. [Database](database.md) describes the functions.

The sync functions stay, for Alembic and for offline tools: `create_engine`, `create_session_factory`,
`create_session` and `session_scope`. Both kinds use the same database URL and the same driver. They do not mix:
`session_scope` refuses an async session, `async_session_scope` and `Context` refuse a sync one.

A session serves one task at a time, so two statements of one session cannot run in `asyncio.gather`.

**When a statement may fail.** PostgreSQL ends the transaction at the first error. Who catches the error and goes on
loses all that was written before, and the later commit does not say so. That is as in 1.x. Put the part that may fail
into a savepoint:

```python
@shelves_router.post("/{shelf_id}/books")
async def import_books(shelf_id: int, titles: list[str], context: UserContext) -> dict[str, int]:
    imported = 0
    for title in titles:
        try:
            async with context.session.begin_nested():
                await crud_books.create(obj_in=BookDefinition(title=title, shelf_id=shelf_id), context=context)
        except IntegrityError:
            continue  # only this book is rolled back
        imported += 1
    return {"imported": imported}
```

In 2.0, a rollback of the whole session has one more effect. `await session.rollback()` removes the values of all
objects that the session holds. In 1.x the next read loaded them again; in 2.0 it raises, also for `context.user`, which
every `create` and `update` reads. Write `await session.refresh(context.user)` after such a rollback.

A time limit such as `asyncio.timeout` that ends a statement leaves the transaction invalid. Roll back before the
session is used again.

### After the commit {#after-commit}

Work that must wait for the commit, such as putting a task into a queue, was often a list on the session and an event
listener. In 2.0 it is one call:

```python
# 1.18
def _announce(session: Session) -> None:
    announce_shelf.delay(shelf.id)


event.listen(context.session, "after_commit", _announce, once=True)
```

```python
# 2.0
from kwik.database import after_commit


@shelves_router.post("/", response_model=ShelfProfile)
async def create_shelf(shelf_in: ShelfDefinition, context: UserContext) -> Shelf:
    shelf = await crud_shelves.create(obj_in=shelf_in, context=context)
    after_commit(context.session, announce_shelf.delay, shelf.id)
    return shelf
```

- The callback runs once, after the real commit of the session and before the response is sent. A rollback of the whole
  transaction drops it.
- The end of a savepoint does not run the callback. When a savepoint is rolled back, the callbacks that were registered
  in it are dropped with its rows, and the others stay. So a function that writes a row and registers a callback can be
  called inside a `begin_nested()` block.
- Callbacks run in the order in which they were given. A coroutine function is awaited, any other function runs in a
  worker thread.
- An error in a callback is logged. It does not reach the caller, and the other callbacks still run.
- Give the callback plain values, such as `shelf.id`, and not an object of the session.

`event.listen(session, "after_commit", ...)` on an async session raises `NotImplementedError`, and its text points you
to `sync_session`. Do not follow it: such a listener runs on the event loop, and stops all requests while it works. A
listener on the class `Session` or on an engine still works, and has the same fault when it blocks.

### CRUD {#crud}

Every method of `AutoCRUD`, `crud_users`, `crud_roles` and `crud_permissions` that queries is a coroutine. The names
and the arguments stay, but for the methods that take `context=` now: `crud_users.has_permissions`, `has_roles`,
`get_permissions` and `get_roles`, `crud_roles.get_users_with` and `get_permissions_assigned_to`, and
`crud_permissions.get_roles_assigned_to`.

**What writes return.** `create` and `update` flush, and then read the object again with the `select_options` of the
class. So the columns that the database fills are there, and so is what the options load. Every relationship that a
response needs has to be in `select_options`:

```python
class ShelfCRUD(AutoCRUD[UserCtx, Shelf, ShelfDefinition, ShelfUpdate, int]):
    select_options = (selectinload(Shelf.books),)
```

`create` ignored the options in 1.x. Now it loads `shelf.books` while it is empty, and a book that is added afterwards
with `shelf_id=shelf.id` is missing in it, without an error: `await session.refresh(shelf, ["books"])` loads it again.

`update` also unloads each relationship that was loaded before, unless `select_options` names it or the model loads it
by itself. In 1.x the roles of a user were there after an update, and this endpoint answered 200 without its last
`await`. Now that one is needed, or the response fails with a 500:

```python
@users_router.put("/{user_id}/name", response_model=UserWithRoles)  # has the field `roles`
async def rename_user(user_id: int, user_in: UserProfileUpdate, context: UserContext) -> User:
    user = await crud_users.update(entity_id=user_id, obj_in=user_in, context=context)
    await context.session.refresh(user, ["roles"])
    return user
```

The other way is to name the relationship in `select_options`, with all that you read in it: `selectinload(User.roles)`
alone brings the roles without their permissions. The methods of `crud_roles` that assign and remove, such as
`assign_user`, keep what was loaded.

**A taken email.** `create`, `update` and `create_if_not_exist` of `crud_users` raise `DuplicatedEntityError`, of
`kwik.exceptions`, for an email that another user has, where they raised an `IntegrityError`. An `except IntegrityError`
around them no longer gets it, and the client gets the 409 of kwik in the place of your answer. Catch the new error
there too, before any handler of `KwikError`. For this error no `rollback()` is needed, since only the write is rolled
back; keep the one that is there if something else in the `try` writes. The report has a `CV046` for such a handler, but
not for each form of it: a `try` around a function of yours that calls the method has none, and the
[limits in the README][tool-limits] of the tool name the others.

**What `get` does.** Without `select_options` it returns an object that the session holds without a query, as in 1.x.
With them it always reads the row, and brings an object that the session holds up to date. Like `update`, it unloads
the relationships that the options do not name. Changes that are not flushed yet are flushed first and stay. Under
`no_autoflush` they are lost:

```python
async def rename_shelf(shelf_id: int, context: UserCtx) -> str:
    shelf = await crud_shelves.get_if_exist(entity_id=shelf_id, context=context)
    shelf.name = "Poems"
    with context.session.no_autoflush:
        await crud_shelves.get_if_exist(entity_id=shelf_id, context=context)
    return shelf.name  # the name from the database: "Poems" is gone
```

**Order.** `get_roles` and `get_permissions` of `crud_users` return their lists in the order of assignment.

**Fields for filtering and sorting.** A CRUD class without `list_allowed_fields` lets clients filter and sort by no
field; in 1.x it was every column whose name does not look like a secret. The list endpoint answers 400 then, a warning
in the log names the class, and the report has a `CV029` for it. The filters that your own code gives to `get_multi`
count too. Name the fields that are needed, but none that the response leaves out: a client can work out the value of a
column that it can filter by. For a filter of your own on such a column, write a query. One line in a base class for all
of yours keeps what 1.x did:

```python
from kwik.crud import ALL_FIELDS, AllFields, AutoCRUD, Context


class AppCRUD[C: Context, M: Base, In: BaseModel, Up: BaseModel, Pk](AutoCRUD[C, M, In, Up, Pk]):
    list_allowed_fields: ClassVar[set[str] | AllFields | None] = ALL_FIELDS
```

With the annotation a type checker accepts a subclass that names its fields.

### Relationships {#relationships}

An async session cannot load anything when an attribute is read. A relationship is either loaded by a statement, or
reading it raises. The fields of a response model are read too.

The relationships of kwik's own models are `lazy="raise"`: `User.roles`, `Role.permissions`, `Role.users` and
`Permission.roles`. In 1.x every user came with its roles, and every role with its permissions, whether somebody used
them or not. Now they come only when you ask for them, and reading one that is not there raises
`InvalidRequestError`, also in a sync session. `ApiKey.user` still comes with its key.

There are four ways to load one. In a CRUD class, `select_options` does it for all reads and writes of the
class, as above. In a statement of your own, an option does it:

```python
async def users_with_permissions(session: AsyncSession) -> list[User]:
    statement = select(User).options(selectinload(User.roles).selectinload(Role.permissions))
    return list(await session.scalars(statement))
```

Such a statement also fills the objects that the session holds already, such as `context.user`. For a single object,
name the relationship in `refresh`, or await it through `awaitable_attrs`:

```python
async def count_books(shelf: Shelf, session: AsyncSession) -> int:
    await session.refresh(shelf, ["books"])
    return len(shelf.books)


async def count_books_too(shelf: Shelf) -> int:
    return len(await shelf.awaitable_attrs.books)
```

`awaitable_attrs` does not load what is `lazy="raise"`, and so not the four relationships above. `refresh` does, when
it names them. `refresh(user)` without a name does not, and unloads them if they were loaded later: it brings them
only when the query that first brought the user into the session had the loader option.

- `user.permissions` reads `user.roles` and the permissions of each active role. The options above load both, and
  `refresh(user, ["roles"])` only the roles. You rarely need either:
  `await crud_users.get_permissions(user=user, context=context)` works whatever is loaded.
- `await crud_users.get_roles(user=user, context=context)` also works whatever is loaded. It gives the active roles,
  where `user.roles` has the inactive ones too.
- A new object has no relationship loaded once it is flushed, not even an empty one: after `session.add(shelf)` and
  `await session.flush()`, `shelf.books` raises. Load it with `refresh`.
- The four relationships are for reading only, as in 1.x: `User(..., roles=[role])` or a role that is appended is not
  saved. Assign with `crud_roles.assign_user` and `assign_permission`.
- A user that comes through another relationship, such as `ApiKey.user`, has no roles loaded either: chain the option.
- `session.merge(user)` no longer loads the roles. After `make_transient(user)` without loaded roles, `user.roles` is
  an empty list, without an error.
- `Role.user_count` is a deferred column. Your own query of roles for a response with `RoleProfile` needs the option
  `undefer(Role.user_count)`.
- `lazy="raise"` is a good choice for your models too. The error then names the relationship, where the default one
  shows only the SQL.

### Timestamps {#timestamps}

`last_modification_time` comes from the clock of the application, where in 1.x it was `now()` of the database. It is
in UTC without a time zone, and is known right after the flush. It is the moment of the flush, while `now()` was the
beginning of the transaction and so the same in all of its rows.

`creation_time` still comes from the database. kwik assumes that the time zone of the database is UTC, and logs a
warning at start if it is not. Behind a connection pooler it may not find out, and then says nothing. If it is not UTC,
`creation_time` is in the time of the database and `last_modification_time` in UTC, and rows written by 1.x have both in
the time of the database. Set the time zone to UTC, and convert the old values if you compare them.

### The tables of kwik {#tables}

Remove the [duplicates](#prepare) and add the constraints in one revision, or 1.18 can write new duplicates in between.
The revision can run while the application is still on 1.18, with two exceptions:

- **A seed that calls `create_if_not_exist` with capitals or spaces around the name in `filters`**, such as
  `filters={"name": "Editor"}`. 1.18 does not find the row with it and writes another one at each start. The database
  refuses that after the migration, and the application does not start. Write such names in lower case and without the
  spaces, which 1.18 finds too. Release that together with the revision, which has to run before the application starts:
  while there are duplicates, the corrected filter ends the start with `MultipleResultsFound`. A version with the old
  filter does not start any more on the migrated tables, so do not go back to one.
- **Tests on 1.18 that run your migrations**: `user_factory(admin=True)` makes a second role `admin` there, which the
  database refuses.

With 2.0 installed `alembic revision --autogenerate` finds the same changes, but without the last argument, which reads
the times that are stored as UTC:

```python
def upgrade() -> None:
    for table in ("permissions", "roles"):
        op.drop_index(f"ix_{table}_name", table_name=table)
        op.create_index(f"ix_{table}_name", table, ["name"], unique=True)
    op.create_unique_constraint("uq_users_roles_user_id_role_id", "users_roles", ["user_id", "role_id"])
    op.create_unique_constraint(
        "uq_roles_permissions_role_id_permission_id", "roles_permissions", ["role_id", "permission_id"]
    )
    op.alter_column(
        "api_keys",
        "created_at",
        type_=sa.DateTime(timezone=True),
        postgresql_using="created_at AT TIME ZONE 'UTC'",
    )
```

If the time zone of your database is not UTC, write its name there, as in `'Europe/Rome'`: 1.18 stored the times in it.

Keep the names: by them kwik knows a duplicate from other errors, and at start it logs a warning that names those that
are missing. That goes for `ix_users_email` too, the unique index that 1.18 has on the emails. If yours has another
name, as from a migration written by hand, rename it: `ALTER INDEX ... RENAME TO ix_users_email`. `create` and `update`
of `crud_roles` and `crud_permissions` raise `DuplicatedEntityError` for a name that is taken, and those of `crud_users`
for an email, where they raised an `IntegrityError`. The routes answer 409, also when two requests come at the same
time. An assignment that exists already is no error, as before.

`ApiKey.created_at` has a time zone now, as the other times of a key had, also in your responses. The default of
`ApiKey.prefix` is `kwik_`; it was `tbk_`. A key that exists keeps what is stored and goes on working. If your keys begin
with something else, say so where you make them: `ApiKey(..., prefix="tbk_")`.

### Settings and the log {#application-settings}

- What your settings class gives as the default of a field now counts where kwik derives another setting from it: the
  `POSTGRES_*` fields for `SQLALCHEMY_DATABASE_URI`, `APP_ENV` for `DEBUG`, and `APP_ENV` and `BACKEND_WORKERS` for
  `HOTRELOAD`. So do defaults for `SQLALCHEMY_DATABASE_URI` and `HOTRELOAD` themselves. Up to 1.18 kwik read only the
  environment and the arguments there and took its own defaults otherwise. If your class has such defaults, look at the
  values that the application starts with. The server that the command `kwik main:kwik_app` starts does not see them:
  as in 1.x, the command reads `APP_ENV`, the `BACKEND_*` fields, `HOTRELOAD` and `LOG_LEVEL` from the environment only.
  `kwik.run("main:kwik_app", settings=settings)` starts it with those of your class.
- A default for `SQLALCHEMY_DATABASE_URI` counts only if the environment, the `.env` file and the arguments give none of
  `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_SERVER`, `POSTGRES_PORT` and `POSTGRES_DB`. An application whose
  environment names the database there stays on the one that it had in 1.x.
- One of these five as an argument wins over a `SQLALCHEMY_DATABASE_URI` from every source that comes after the
  arguments: the environment, the `.env` file, a secrets directory, or a source of your own.
  `BaseKwikSettings(POSTGRES_DB="shop_test")` builds the URI, where in 1.x the one that was there won. The parts that are
  no arguments come from the `POSTGRES_*` variables, and not from that URI. If your code makes the settings with some of
  them and relies on that URI, take the arguments out.
- The validators `BaseKwikSettings.validate_interdependent_fields` and `ServerSettings.derive_hotreload` are gone. A class
  that calls one of them with `super()` gets an `AttributeError`: remove the call. What your own method does still counts,
  but it runs before kwik derives a value. One that reads what kwik had put there, such as
  `values["SQLALCHEMY_DATABASE_URI"]`, raises a `KeyError`: make it a `model_validator(mode="after")`, which reads the
  final values from `self`. One that builds the URI itself has to ask `if not values.get("SQLALCHEMY_DATABASE_URI")`,
  and not whether the key is there, as `setdefault` does: with one of those five as an argument the key is there, with an
  empty string, and kwik would build its own URI. kwik switches `HOTRELOAD` and `DEBUG` off after the fields are
  validated, so a field validator of yours can still see them on in production.
- `ACCESS_TOKEN_EXPIRE_MINUTES` has to be positive and `BACKEND_WORKERS` a number, or the settings raise a
  `ValidationError`. A test that needs an expired token passes `expires_at=` to `create_token`.
- With an auth session store, an access token lives for `SESSION_ACCESS_TOKEN_EXPIRE_MINUTES`, which is new: 15 minutes
  and not seven days. A client that never calls `/login/refresh` is logged out then, so let it refresh, or set a higher
  value. `ACCESS_TOKEN_EXPIRE_MINUTES` counts only for tokens without a session now: if your application has a store and
  sets it, set the new one in its place. If you forget that and your value is the lower one, the start logs a warning,
  since the tokens live longer than you asked for. Without a store nothing changes.
- The errors of the database no longer show the values of a row, which went to the log with them. Code that searches the
  text of an `IntegrityError` for a value has to read `error.orig.diag` instead. `POSTGRES_HIDE_PARAMETERS=False` brings
  them back: see [What a database error says](database.md#error-values).
- The import of kwik and `configure_logging` leave the handlers that your application added to loguru. If it adds one
  for the terminal before the import, each line now comes twice: call `logger.remove()` after the import and then add it.

### Auth session stores {#auth-stores}

The methods of a store become `async def`, and `revoke_user`, which 1.18 could do without, is one that every store has:
kwik calls it when a password is changed or reset, to end the sessions that the user signed in to. `Kwik` refuses a store
that lacks a method, or has one that is not `async def`; the report has a `CV028` for the first. In SQL `revoke_user` is
one `UPDATE`:

```python
async def revoke_user(self, user_id: int, *, at: datetime, except_session_id: str | None = None) -> None:
    signed_in = select(AuthSessionRow.id).where(
        AuthSessionRow.user_id == user_id,
        AuthSessionRow.impersonator_user_id.is_(None),
        AuthSessionRow.id != (except_session_id or ""),
    )
    await self.db.execute(
        update(AuthSessionRow)
        .where(
            AuthSessionRow.id.in_(signed_in) | AuthSessionRow.parent_session_id.in_(signed_in),
            AuthSessionRow.revoked_at.is_(None),
        )
        .values(revoked_at=at)
    )
```

A store that works on the session of the request needed an override of a private dependency in 1.x. In 2.0 the
application takes a function that builds the store. The report of `convert` does not name the override: look for
`_get_auth_session_store` yourself.

```python
# 1.18
def _sql_store(session: Session) -> SqlStore:
    return SqlStore(session)


kwik_app = Kwik(settings=settings, api_router=api_router)
kwik_app.app.dependency_overrides[_get_auth_session_store] = _sql_store
```

```python
# 2.0
def make_store(request: HTTPConnection | None, session: AsyncSession, settings: BaseKwikSettings) -> SqlStore:
    return SqlStore(session)


kwik_app = Kwik(settings=settings, api_router=api_router, auth_session_store_factory=make_store)
```

The function is a plain `def` that always returns a store. `request` is `None` when the store is needed outside a
request, as by `kwik.auth.store_for(app, session)`. `get` is called once per request now, where a route with a
permission check called it twice. In tests, `IdentityAwareTestClient(client)` finds a store that the function builds, so
its argument `auth_session_store=` can go.

`refresh_session` takes `context=` now. In a route of your own that calls it, pass a `NoUserContext`: kwik checks with
it, at the refresh of an impersonation, that it may go on.

Only a route of your own that ends an impersonation needs the new `continues=` of `open_session`: with the
impersonator's own session there, the new session is as old as that one and expires no later.

`get` has to read the row again when the session holds it already:
`await self.db.get(AuthSessionRow, session_id, populate_existing=True)`. The store in the handbook of 1.18 does not.
When two refreshes of one session come at the same time and something else in the slower request holds the row, such a
store gives old values. The request then fails, or kwik takes its token for a stolen one and revokes the session, or the
request gets a refresh token that is saved nowhere, and the next refresh with it revokes the session.

A store that commits in a transaction of its own takes the engine from `self.db.bind`. `get_bind()` gives the sync
engine, which an async session refuses:

```python
async with AsyncSession(self.db.bind) as own, own.begin():
    await own.execute(update(AuthSessionRow).where(AuthSessionRow.id == session_id).values(revoked_at=at))
```

Since 2.6 kwik has a complete store for the same table, [`SqlAuthSessionStore`](authentication.md#session-table-before).

### Dependency overrides in production {#overrides}

With a single entry in `app.dependency_overrides`, FastAPI works out the dependencies of a route again for each
request, by reading the signatures of all functions involved, those without an override included. That costs time on
the event loop in every request. Keep overrides for tests. kwik logs a warning when an application with
`APP_ENV="production"` starts with overrides, and names them. For an auth session store, use the function above; for a
route of kwik that you replace, [`build_api_router(exclude=...)`](writing-endpoints.md#overriding-built-in-routes).

An override of `get_token` no longer reaches `current_user` and `UserContext`, nor the check of the account that every
route of an `AuthenticatedRouter` makes: with that override alone they all answer 401. Its row in the [table](#names) says what
to override in tests instead.

### Blocking calls {#blocking}

A `def` endpoint ran in a thread of its own, where it could wait as long as it liked. An `async def` runs on the event
loop: while it waits in a call that is not awaited, no other request of the process goes on. Give such a call to a
worker thread:

```python
from kwik.concurrency import run_blocking


@shelves_router.get("/{shelf_id}/label")
async def read_label(shelf_id: int, context: UserContext) -> str:
    shelf = await crud_shelves.get_if_exist(entity_id=shelf_id, context=context)
    return await run_blocking(render_label, shelf.name)
```

- These calls block: HTTP clients such as `requests`, clients of file storages and mail servers, sync database engines,
  `time.sleep`, reading and writing large files, and long computations.
- A thread does not take a long computation in Python out of the way. It holds the interpreter's lock and takes turns
  with the event loop, so when several run at once, all other requests of the worker wait. In 1.x each of the other
  requests had a thread of its own, and so a larger share. Give such work to a task queue or to another process: see
  [Async endpoints](writing-endpoints.md#async). More workers help too.
- The function must not use the session or its objects. Give it plain values.
- The request keeps its database connection meanwhile, unless it commits before: see
  [What the size limits](database.md#pool-size).
- `get_password_hash`, `verify_password` and `burn_password_check` of `kwik.security` block. Their coroutines are
  `hash_password`, `check_password` and `burn_password_check_async`.

### Libraries that call back {#bridge}

Some libraries take a function from you and call it as a plain one. It cannot `await`, so it cannot use the session.
Run the call into the library with `kwik.bridge.call_sync`, and the function can use `wait`:

```python
from kwik.bridge import call_sync, wait


@shelves_router.post("/unknown-titles")
async def read_unknown_titles(titles: list[str], context: UserContext) -> list[str]:
    def is_known(title: str) -> bool:
        return wait(context.session.scalar(select(Book.id).where(Book.title == title))) is not None

    return await call_sync(context.session, catalogue.unknown_titles, titles, is_known)
```

Here `catalogue.unknown_titles(titles, is_known)` is the library. It runs on the event loop: a blocking call in it
stops all requests, unless it goes through `wait(run_blocking(...))`.

### Tasks and scripts {#tasks}

A Celery task or a script has no event loop. `AsyncRunner` starts one for each call and gives the coroutine a session:

```python
from celery import shared_task
from kwik.runner import AsyncRunner

runner = AsyncRunner(Settings)


async def _rename(shelf_id: int, name: str) -> None:
    async with runner.transaction() as session:
        shelf = await session.get_one(Shelf, shelf_id)
        shelf.name = name


@shared_task
def rename(shelf_id: int, name: str) -> None:
    runner.run(_rename, shelf_id, name)
```

A script ends with `runner.script(main)`, which exits with the status that `main` returns.

- `transaction()` commits at the end of the block, `transaction(commit=False)` does not. `async_session_scope` is the
  other way round: it commits only with `commit=True`.
- `Settings` is the class or a function, not an object. It is called at the first transaction, and its value is kept.
- Each `run` has its own event loop and engine, and each `transaction()` its own connection, which takes some
  milliseconds. Do the work of a task in one `run`.
- `run` cannot be called where an event loop runs already, such as in an endpoint, and `transaction()` works only inside
  `run`, or in a test with [`task_runner`](#tests-tools). So code that an endpoint needs too takes the session or the
  context as a parameter.
- A soft time limit of Celery arrives in the coroutine as a cancellation, at its next `await`. So an
  `except Exception` in the body does not see it, and sync code goes on until then. Such a task needs a hard limit too.
- A `ContextVar` that the coroutine sets has its old value after `run`.

### Telemetry {#telemetry}

`SQLAlchemyInstrumentor().instrument(engine=...)` traces the statements of the first engine that it gets, and of no
other. In 2.0 there are several: each `AsyncRunner.run` makes one. Register a function that kwik calls with every
engine that it creates:

```python
from kwik.database import on_engine_created
from opentelemetry import metrics, trace
from opentelemetry.instrumentation.sqlalchemy.engine import EngineTracer

connections = metrics.get_meter("library").create_up_down_counter("db.client.connections.usage")


def trace_engine(engine: Engine | AsyncEngine) -> None:
    sync_engine = engine.sync_engine if isinstance(engine, AsyncEngine) else engine
    EngineTracer(trace.get_tracer("library"), sync_engine, connections)


on_engine_created(trace_engine)
```

Do this once per process, before the application starts. `EngineTracer` is not documented as public by its package, so
pin the version of `opentelemetry-instrumentation-sqlalchemy`.

Code that replaces a private name of kwik for this, such as `kwik.database._create_engine`, raises no error in 2.0, and
the application makes its engine without it. The same can happen with any name of kwik that begins with an underscore,
and with a function that a module of kwik only imports, such as `kwik.applications.kwik.create_engine`. Look for such
replacements in your code.

### Streaming responses {#streaming}

The session of a request is committed before its response starts. What the body of a streaming response writes comes
after that, so the body commits it itself:

```python
@shelves_router.get("/{shelf_id}/export")
async def export_shelf(shelf_id: int, context: UserContext) -> StreamingResponse:
    shelf = await crud_shelves.get_if_exist(entity_id=shelf_id, context=context)

    async def lines() -> AsyncGenerator[str, None]:
        titles = await context.session.stream_scalars(select(Book.title).where(Book.shelf_id == shelf.id))
        async for title in titles:
            yield f"{title}\n"
        shelf.exports += 1
        await context.session.commit()

    return StreamingResponse(lines(), media_type="text/plain")
```

kwik still commits what is left when the response has ended. But a client that goes away ends the body at any point,
without an error, and what comes after that point does not happen.

### WebSockets {#websockets}

No WebSocket route worked in a `Kwik` application before 2.0. `UserContext`, the other dependencies that authenticate
and an `AuthenticatedRouter` need an HTTP request, so a socket is on a plain `APIRouter` and authenticates by hand:

```python
@api_router.websocket("/shelves/find")
async def find_shelves(websocket: WebSocket, session: Session, settings: Settings, store: AuthSessions) -> None:
    await websocket.accept()
    token = await websocket.receive_text()
    try:
        await authenticate_from_token(token=token, settings=settings, session=session, store=store)
    except KwikError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await session.commit()  # gives the connection back while the socket waits
    async for name in websocket.iter_text():
        found = await session.scalars(select(Shelf.id).where(Shelf.name == name))
        await session.commit()
        await websocket.send_json(list(found))
```

The socket has one session for as long as it is open. Commit or roll back before you wait for the client, or the
session keeps its database connection all the time. Catch a `KwikError` that is raised after `accept()`, as above:
kwik turns it into an HTTP response, which an open socket cannot send, so the connection would just break.

## What changes in the tests {#tests}

### Settings of the tests {#settings-of-the-tests}

The packages that only tests need are in the extra `testing` of kwik now: pytest, pytest-asyncio, Testcontainers and
`httpx2`. An application puts the extra into its development dependencies:

```bash
uv add --dev "kwik[testing]"
```

On 2.0 the tests and the fixtures of kwik are coroutines that share one event loop. The tests of an application need
these settings in its `pyproject.toml` for that; without them, kwik's testing plugin refuses to run:

```toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "session"
```

It also refuses `-p no:warnings` and `-p no:unraisableexception`, with which a test that forgets an `await` would pass.

If you measure coverage, tell it about the two ways in which async code of SQLAlchemy and of kwik runs. Without
`greenlet`, lines that did run can be missing in the report:

```toml
[tool.coverage.run]
concurrency = ["greenlet", "thread"]
```

### Tests and fixtures {#tests-client}

The plugin is still loaded with `pytest_plugins = ["kwik.testing.fixtures"]`, and its fixtures keep their names. What
uses the session or the client becomes `async def`:

```python
@pytest.fixture
async def shelf(session: KwikAsyncSession, admin_user: User) -> Shelf:
    shelf = Shelf(name="Novels", creator_user_id=admin_user.id)
    session.add(shelf)
    await session.flush()
    return shelf


async def test_read_shelf(client: KwikClient, shelf: Shelf, admin_user: User) -> None:
    response = await IdentityAwareTestClient(client).get_as(admin_user, f"/api/v1/shelves/{shelf.id}")

    assert response.json()["name"] == "Novels"
```

- `client` is a `kwik.testing.KwikClient`, an async client of `httpx2`. Its responses are `httpx2.Response`, also where
  your annotations and `isinstance` checks say `httpx`.
- The methods of `IdentityAwareTestClient` that send a request, its `token_for`, `Scenario().build(...)`, and what
  `user_factory`, `role_factory` and `permission_factory` give you are awaited.
- A mock of a function that is a coroutine now has to be an `AsyncMock`.
- Names are [unique](#tables) in tests too. `role_factory`, `permission_factory` and `Scenario().with_role(...)` raise
  `DuplicatedEntityError` for a name that exists, also for `admin`, the role of `admin_user`, which the admins of
  `user_factory(admin=True)` and of a scenario share now. `user_factory` raises the same error, and no `IntegrityError`,
  for an email that exists. A note of the error names the model and the constraint. The `permissions` of a role may
  exist, and are used again. Without a name the factories go on working: the first role is `test_role` as before, later
  ones are `test_role_2` and so on, and the same holds for `test_permission`.

If you override a fixture of kwik, look up its row under [Fixtures](#fixtures). The report names each override (`CV081`,
`CV082`). `engine` is an `AsyncEngine` now and no longer creates the tables: `kwik_schema` does. So an override of
`engine` that ran your migrations becomes one of `kwik_schema`:

```python
@pytest.fixture(scope="session")
def kwik_schema(settings: BaseKwikSettings) -> None:
    run_migrations(settings.SQLALCHEMY_DATABASE_URI)  # your function that calls Alembic
```

`kwik_schema` drops at the end only what it has created, where the fixtures of 1.18 dropped the tables of any database
that they were given. If one of the tables, or of their types and sequences, is there at the beginning, the run stops
and leaves the database as it is. So if your `settings` name a database that has the tables, give the tests
[an empty one](testing-fixtures.md#use-an-existing-database-no-container), or override `kwik_schema` as above. A
`KWIK_SQLALCHEMY_DATABASE_URI` in the environment no longer takes the tests to another database than the one that the
`POSTGRES_*` arguments of your `settings` [name](#application-settings).

An override of `session` makes it with `async with rolled_back_session(engine)`, since `client` refuses any other.

### The session of the test and the request {#tests-session}

In 1.x a request in a test worked on the session of the test. In 2.0 it has a session of its own, as in production, on
the same database connection. The test still sees what a request committed, and everything is rolled back at the end.
Six rules follow from this:

1. Flush before a request. The application does not see what the test has not flushed. The client then fails the test
   and names the objects.
2. After a request, the objects that the test holds have the current values of their columns. Their relationships and
   deferred columns are unloaded, except for those that the model loads by itself; load one again before you read it.
3. One request runs at a time, and only its own code uses the session of the test meanwhile.
4. `await session.rollback()` in a test also discards what a request before it committed, if `session` was in a
   transaction when that request began. Its first statement or flush after a commit begins one.
5. A relationship that an endpoint reads without loading it raises, also when the test has it loaded.
6. A session that the application opens besides that of the request shares its transaction in a test. What it commits is
   lost when the request is rolled back, and it must end before the session of the request commits.

```python
async def test_add_books(client: KwikClient, session: KwikAsyncSession, shelf: Shelf, admin_user: User) -> None:
    await session.refresh(shelf, ["books"])
    assert shelf.books == []

    path = f"/api/v1/shelves/{shelf.id}/books"
    await IdentityAwareTestClient(client).post_as(admin_user, path, json=["Emma"])

    await session.refresh(shelf, ["books"])  # the request has unloaded it
    assert [book.title for book in shelf.books] == ["Emma"]
```

A task that the lifespan of the application runs, or a job that it takes from a queue, is not part of the test: what it
commits is committed for real.

The client reads the held objects again with statements of its own. `assert_max_queries` leaves them out; its first
parameter is called `target` now and takes a session or an engine. A listener of your own asks `is_refresh`:

```python
@pytest.fixture
def statements(session: KwikAsyncSession) -> Generator[list[str], None, None]:
    sent: list[str] = []

    def record(connection, cursor, statement, parameters, context, executemany) -> None:
        if not is_refresh(context):
            sent.append(statement)

    event.listen(session.get_bind(), "before_cursor_execute", record)
    yield sent
    event.remove(session.get_bind(), "before_cursor_execute", record)
```

### Tools for special cases {#tests-tools}

[Fixtures](testing-fixtures.md) describes each of them. In short:

**A second session.** `sibling_session` is on the connection of the test too, as one that the application opens:

```python
async def test_rename_elsewhere(session: KwikAsyncSession, sibling_session, shelf: Shelf) -> None:
    async with sibling_session as other:
        (await other.get_one(Shelf, shelf.id)).name = "Poems"
        await other.commit()

    await session.refresh(shelf)
    assert shelf.name == "Poems"
```

**Another client.** `client.sibling` makes one with another address, or one that returns the 500 response where
`client` raises the exception of the application:

```python
async def test_server_error(client: KwikClient) -> None:
    response = await client.sibling(raise_server_exceptions=False).get("/api/v1/broken")

    assert response.status_code == HTTPStatus.INTERNAL_SERVER_ERROR
```

**After each request.** An application that writes something after a request on a connection of its own, such as a
buffered log, can write it on the session of the test instead:

```python
@pytest.fixture
def client(client: KwikClient) -> KwikClient:
    client.after_request(visits.write)  # `async def write(session)`
    return client
```

**Requests at the same time.** `client` sends one request after the other. `concurrent_client` works on a copy of the
database, where each request has a connection of its own and commits for real. It cannot be used together with
`session`:

```python
async def test_create_many(concurrent_client: KwikClient, admin_user: User) -> None:
    identity = IdentityAwareTestClient(concurrent_client)
    names = ["Novels", "Poems", "Letters"]

    responses = await asyncio.gather(
        *(identity.post_as(admin_user, "/api/v1/shelves/", json={"name": name}) for name in names)
    )

    assert {response.json()["name"] for response in responses} == set(names)
```

**Tasks.** With `task_runner`, each `AsyncRunner` works on the connection of the test. The test awaits the coroutine
function, not the task:

```python
@pytest.mark.usefixtures("task_runner")
async def test_rename_task(session: KwikAsyncSession, shelf: Shelf) -> None:
    await _rename(shelf.id, "Poems")

    await session.refresh(shelf)
    assert shelf.name == "Poems"
```

**Code that stays sync.** `sync_session` is a sync session on a connection of its own. It does not see what `session`
wrote, so the test adds its data there:

```python
def test_offline_tool(sync_session: Session, admin_user: User) -> None:
    sync_session.add(Shelf(name="Novels", creator_user_id=admin_user.id))
    sync_session.flush()

    assert shelf_names(sync_session) == ["Novels"]
```

**Streams.** The response is complete when the block begins, so a stream without an end would hang the test:

```python
async def test_export(client: KwikClient, shelf: Shelf, admin_user: User) -> None:
    token = await IdentityAwareTestClient(client).token_for(admin_user)
    headers = {"Authorization": f"Bearer {token}"}

    async with client.stream("GET", f"/api/v1/shelves/{shelf.id}/export", headers=headers) as response:
        assert [line async for line in response.aiter_lines()] == []

    assert shelf.exports == 1
```

**WebSockets.** `KwikClient` has none. Starlette's client finds the same sessions in the application:

```python
async def test_find_shelves(client: KwikClient, shelf: Shelf, admin_user: User) -> None:
    token = await IdentityAwareTestClient(client).token_for(admin_user)

    with TestClient(client.app).websocket_connect("/api/v1/shelves/find") as socket:
        socket.send_text(token)
        socket.send_text("Novels")
        assert socket.receive_json() == [shelf.id]
```

## How a missed `await` is found {#missed-await}

A call without its `await` does nothing, and its result is a coroutine, which counts as true. Three things find it:

**A type checker**, before anything runs. kwik ships its types now. With these settings, mypy reports a coroutine that
is dropped (`unused-coroutine`), one that is tested in an `if` (`truthy-bool`), and one that is used as its result:

```toml
[tool.mypy]
check_untyped_defs = true
enable_error_code = ["truthy-bool"]
ignore_missing_imports = true
```

```text
app/api.py:7: error: "has_roles" returns "Coroutine[Any, Any, bool]" which does not implement __bool__ or __len__ so it could always be true in boolean context  [truthy-bool]
app/api.py:12: error: Value of type "Coroutine[Any, Any, User]" must be used  [unused-coroutine]
```

pyright and ty find the same: pyright a coroutine in an `if` only with `reportUnnecessaryComparison = "error"` in
`[tool.pyright]`, ty without a setting, as the warnings `unused-coroutine` and `redundant-condition`.

Run mypy in the environment of the application, where kwik is installed, as with `uv run mypy`. Elsewhere, as with
`uvx mypy` or in a pre-commit hook with an environment of its own, it does not find kwik. `ignore_missing_imports` hides
that, and mypy reports no missing `await` on a call of kwik.

If mypy finds much else in the application, look at these two codes first.

**The tests.** The plugin turns a coroutine that nobody awaits into a failure: `RuntimeWarning: coroutine
'AutoCRUD.delete' was never awaited`. Python notices it when the coroutine is deleted, so the failure can be reported
by a later test than the one that caused it. Look for the function that the message names.

**The log of the server.** In production Python writes the same warning to stderr, once for each line of code and
process. Look for `was never awaited` after the first deployment.

The type checkers do not find the following. A test finds them, if it runs the line:

- `user = crud_users.get(...)` followed by `if user is None:`. The comparison is allowed, and never true. Only pyright
  reports it, with the setting above.
- A call on an object without a type, as in `def purge(crud, context)`. Nothing says that it is a coroutine.
- A coroutine that is handed on, such as one in a list. It is used, only not awaited.

So nothing finds a missing `await` in a line of this kind that no test runs, until it runs in production. The guards
are worth a test each, one that expects the refusal.

## When something fails {#errors}

| What you see | Cause | What to do |
|---|---|---|
| `AttributeError: 'KwikAsyncSession' object has no attribute 'query'` | `session.query(...)` | `await session.scalars(select(...))`, or `prepare query` on 1.18. |
| `'coroutine' object has no attribute 'scalar_one'`, `'coroutine' object is not iterable` | The result is used before it is awaited. | `(await session.execute(...)).scalar_one()` |
| `coroutine '...' was never awaited` | A call without `await`; in tests possibly in an earlier test. | Search for the function in the message. |
| `TypeError: object ... can't be used in 'await' expression`, from Python 3.14 on `'...' object can't be awaited` | What is awaited is no coroutine: a function that is still `def`, or a `Mock`. | Make it `async def`; use `AsyncMock`. |
| `TypeError: ... object does not support the context manager protocol` | `with` on what is async now, such as `SessionLocal()` or `rolled_back_session(engine)`. | `async with`. |
| `TypeError: ... object does not support the asynchronous context manager protocol` | `async with` on what is sync. In every test at once: your fixture `engine` gives a sync engine. | `with`. For the fixture, [override `kwik_schema`](#tests-client) instead. |
| `MissingGreenlet: greenlet_spawn has not been called; can't call await_() here`, alone or inside a `StatementError` | An attribute is read that is not loaded: a relationship, a deferred column, or any column after a rollback. | [Load it](#relationships) with the query or with `await session.refresh(...)`. After a rollback, [refresh the object](#sessions). |
| `InvalidRequestError: 'User.roles' is not available due to lazy='raise'` | A relationship with `lazy="raise"` is read and not loaded. | [Load it](#relationships) with the query or with `await session.refresh(user, ["roles"])`. |
| 400 with `Invalid filter field 'x'` or `Invalid sort field 'x'` | The CRUD class does not allow the field. If the log has `... has no list_allowed_fields, so clients can filter and sort by no field`, it allows none. | [Name the fields](#crud), or use `ALL_FIELDS`. |
| `could not create unique index "ix_roles_name"` or another one, when the migration runs | The table has duplicates. | [Remove them](#prepare). |
| `UniqueViolation: ... "ix_roles_name"` or `"ix_permissions_name"` when 1.18 starts on the migrated tables, or `MultipleResultsFound` when it starts on the old ones | A seed looks for a name with capitals or spaces around it, or for one that has duplicates. | [Correct the filter](#tables), and remove the duplicates in the revision that adds the constraints. |
| 403 with `... permissions that you lack`, `Roles have the permission, and you lack it` or `The action reaches beyond your own permissions`, and `The privilege escalation guard refused user ...` in the log | The guard [covers more](#endpoints): names of roles, inactive roles, and taking away what others hold. | The line in the log names the missing permissions; [the rules](authentication.md#escalation-guard) say who may act. |
| 403 with `A new name for a permission needs role_update as well as permission_update` | The caller lacks `role_update`. The guard has no part in it. | Grant both to those who [administer access control](authentication.md#escalation-guard). |
| 401 with `Inactive user` on a route that asks only for the token | Every route of an `AuthenticatedRouter` [checks the account](#endpoints) now. | Nothing, if the account should not get in. Else a plain `APIRouter` with `current_token`. |
| 401 with `Impersonation no longer allowed` | The impersonator does not hold `impersonification`, or lacks a permission that the user holds; then the log also has `The privilege escalation guard refused user ...`. | [Grant them](#endpoints) to those who may impersonate. `POST /login/stop_impersonating` works all the same. |
| Users have to log in again after 15 minutes | With an auth session store the access token is short, and the client does not refresh it. | Call `/login/refresh`, or [set the lifetime](#application-settings). |
| `The access tokens of auth sessions live 15 minutes, longer than ...` in the log at the start | `ACCESS_TOKEN_EXPIRE_MINUTES` is lower, and no longer counts for them. | [Set `SESSION_ACCESS_TOKEN_EXPIRE_MINUTES`](#application-settings), and take the other one out. |
| 503 with `The server is busy, try again later`, and `No database connection for ...` in the log | All connections of the pool were taken until `POSTGRES_POOL_TIMEOUT`, or PostgreSQL gave none, as the line says; it was a 500. | See [what the size limits](database.md#pool-size), and look for requests that [wait with a connection](#blocking). |
| `(hidden, see POSTGRES_HIDE_PARAMETERS)` or `[SQL parameters hidden due to hide_parameters=True]` in an error | The errors of the database leave out the values of the row. | [`POSTGRES_HIDE_PARAMETERS=False`](#application-settings) for local work. |
| `AttributeError: 'super' object has no attribute 'validate_interdependent_fields'`, or `'derive_hotreload'` | Your settings class calls a validator of kwik that is gone. | [Remove the call](#application-settings). |
| `KeyError: 'SQLALCHEMY_DATABASE_URI'` when the settings are made | A validator of yours reads the value before kwik has built it. | [A validator after the model](#application-settings) |
| `there is no unique or exclusion constraint matching the ON CONFLICT specification` when the application starts, or `The tables of kwik lack the unique indexes or constraints ...` in its log | The database still has the tables of 1.18, or an index of its tables has another name. | [Migrate them](#tables), or rename the index. |
| 409 with `Entity already exists` where your code has an answer of its own for a taken email | An `except IntegrityError` around a method of `crud_users`, which raises `DuplicatedEntityError` now. | [Catch that](#crud) |
| `DuplicatedEntityError` from a factory, a scenario or `crud_roles.create` in a test | The name or the email exists already, as the role `admin` does from `admin_user` on. | [Give another one](#tests-client). |
| ``the database `...` on ... already has tables ...``, or types or sequences, and the run of the tests stops | `kwik_schema` drops them at the end of a run, and it has not created these. | An [empty database](testing-fixtures.md#use-an-existing-database-no-container) only for tests, one for each worker of pytest-xdist; or an [override of `kwik_schema`](#tests-client), if your own code creates the tables. |
| `ResponseValidationError` with `get_attribute_error` and the name of a field | The response model reads a relationship that is not loaded. | Name it in `select_options`, or in the options of the query. |
| 400 with "Invalid request", and `ValidationError in GET ...` as a warning in the log | `model_validate` in your endpoint reads a relationship that is not loaded. Its error is a `ValueError`, which kwik answers with a 400. | Name it in `select_options`, or in the options of the query. |
| `ValueError in POST ...: answered with 400. kwik 3 will answer with 500` in the log | Your code, or a library, raised a `ValueError`. | [`BadRequestError`](#endpoints) for a mistake of the client; else correct the code. |
| `NotImplementedError: asynchronous events are not implemented at this time` | `event.listen` on an async session. | [`after_commit`](#after-commit), and not `sync_session`. |
| `ArgumentError: AsyncEngine expected, got ...` | An async session is made with `get_bind()`. | [`self.db.bind`](#auth-stores) |
| `TypeError: the application cannot start: these functions get an async database session, a kwik context or the auth session store and are not async def` | An endpoint or a dependency is still `def`. In tests, each one with `client` fails. | [Make it `async def`](#endpoints), also when it only passes on what it gets. |
| `TypeError: seed_db must be a coroutine function (async def)` | `seed_db` is a `def`. | `async def seed_db(session, settings)`, with `await` on what it calls. |
| `TypeError: auth_session_store must be a store whose methods are coroutine functions (async def)` | A method of the store is a `def`, or it lacks one, such as `revoke_user`, or the class is passed and not an object. | [Auth session stores](#auth-stores) |
| `TypeError: ... missing 1 required keyword-only argument: 'context'` | A function that takes `context=` now. | [CRUD](#crud) has the list of the methods; for `refresh_session` see [Auth session stores](#auth-stores). |
| `TypeError: WebSocket ... cannot be authenticated`, or in 2.0.0 `TypeError: _bearer_payload() missing 1 required positional argument: 'request'` | A WebSocket route on an `AuthenticatedRouter`, which is for HTTP routes. | A plain `APIRouter`, and [authenticate by hand](#websockets). |
| `TypeError: ... got an unexpected keyword argument 'context'` | Your replacement of a method of `crud_users` does not take it. | [The contract](#override-contract) |
| `TypeError: Context needs an AsyncSession, not Session` | A task or script gives a sync session to a CRUD class. | [`AsyncRunner`](#tasks) |
| `InvalidRequestError: This session is provisioning a new connection; concurrent operations are not permitted` | Two tasks use one session, as in `asyncio.gather`. | One after the other, or a session for each. |
| `PendingRollbackError: Can't reconnect until invalid transaction is rolled back` | A statement was cancelled, for example by a time limit. | `await session.rollback()` before the session is used again. |
| A write is missing, without an error | A SQL error was caught, and the transaction was over. | [`begin_nested()`](#sessions) around the part that may fail. |
| `RuntimeError: AsyncRunner.run starts an event loop, so it cannot be called where an event loop is running` | An endpoint or an async test calls `run`. | In an endpoint, await a coroutine function that [takes the session](#tasks). In a test, await that of the task, with [`task_runner`](#tests-tools). |
| `RuntimeError: AsyncRunner.transaction works only in a coroutine started with run() of the same runner` | An endpoint or a test awaits the coroutine function of a task. | In an endpoint, await one that [takes the session](#tasks). In a test, use [`task_runner`](#tests-tools). |
| All requests wait for one | A blocking call in an `async def`. | [`run_blocking`](#blocking) |
| 401 on a route with an API key | `current_user`, `current_token` or `UserContext` on it. | [`resolved_user` or `ApiKeyContext`](#endpoints) |
| `ImportError: ... was removed in kwik 2.0` | The name is gone. | [Removed names](#removed-names) |
| `ImportError: kwik.testing cannot import ...`, or `kwik.testing needs pytest-asyncio>=1.2, not ...` | A package for tests is missing or too old. | [`kwik[testing]`](#settings-of-the-tests) in the development dependencies. |
| `kwik's testing plugin runs every async fixture and coroutine test on one event loop per session` | The settings of pytest are missing. | [Settings of the tests](#settings-of-the-tests) |
| `the test's session has changes that are not flushed` | The test sends a request before it flushes. | `await session.flush()` |
| `... overlaps with ..., which is still running` | Two requests of `client` at the same time. | Await one after the other, or use [`concurrent_client`](#tests-tools). |

## How to read the table

The table is generated from the data that `kwik-migrate` reads, so the page and the tool agree. The **2.0** column gives
the fate of a name:

| Fate | Meaning |
|---|---|
| coroutine | The call returns a coroutine and must be awaited. For a dependency, it is now an `async def` with the same identity. |
| unchanged | Same name, same use. A class stays unchanged when only its methods become coroutines; those methods have rows of their own. |
| renamed | Same function under a new name, given as the replacement. |
| retyped | Same name, but the type it takes or returns changed. |
| removed | Gone in 2.0. |
| new | Added in 2.0, or in the later version that the notes name. |

A name is the dotted path in the module that defined it in kwik 1.x, or, for a name new in 2.0, in the public module
that exports it, with methods as `Class.method`. A name listed under *Also importable as* works at those paths too,
including the paths of the instances `crud_users`, `crud_roles` and `crud_permissions`.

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
`kwik.testing` inside `async with bind_app_sessions(app, session):` of `kwik.testing.fixtures`. `session` has to be the
fixture of that name, since a session that the test makes itself is refused. What `session` holds is not read again
after a request of this client, so the test calls `await session.refresh(x)` before it reads `x`.

<!-- api-table:start -->

### Names

| Name | Kind | 2.0 | Notes |
|---|---|---|---|
| `app.state.SessionLocal` | attribute | retyped | An async_sessionmaker of AsyncSession. |
| `app.state.auth_session_store` | attribute | unchanged |  |
| `app.state.auth_session_store_factory` | attribute | new | Builds the store when auth_session_store is None: called with the request or WebSocket (None outside both), its AsyncSession and the settings. |
| `app.state.login_limiter` | attribute | new | The limiter of Kwik(login_limiter=...), or None; may be assigned; since 2.4. |
| `app.state.on_sign_in_event` | attribute | new | The function of Kwik(on_sign_in_event=...), or None; may be assigned; since 2.6. |
| `app.state.password_reset_limiters` | attribute | new | The limits on asking for a link, or None without send_password_reset; may be assigned; since 2.4. |
| `app.state.send_password_reset` | attribute | new | The function of Kwik(send_password_reset=...), or None; may be assigned where one was passed; since 2.4. |
| `app.state.settings` | attribute | unchanged |  |
| `kwik.api.api.api_router` | instance | unchanged | Instance of `fastapi.routing.APIRouter`. Also importable as `kwik.api.api_router`, `kwik.api_router`. |
| `kwik.api.api.build_api_router` | function | unchanged | Also importable as `kwik.api.build_api_router`. |
| `kwik.api.endpoints.login._refresh_token_if_given` | function | new | Private; the body of a logout, if it is a refresh token; since 2.5. |
| `kwik.api.endpoints.login.impersonate` | function | coroutine |  |
| `kwik.api.endpoints.login.is_impersonating` | function | coroutine |  |
| `kwik.api.endpoints.login.login_access_token` | function | coroutine |  |
| `kwik.api.endpoints.login.login_router` | instance | unchanged | Instance of `fastapi.routing.APIRouter`. Also importable as `kwik.api.endpoints.login_router`. |
| `kwik.api.endpoints.login.logout` | function | coroutine |  |
| `kwik.api.endpoints.login.refresh` | function | coroutine | New parameters, passed by keyword: `context`. |
| `kwik.api.endpoints.login.reset_password` | function | coroutine |  |
| `kwik.api.endpoints.login.stop_impersonating` | function | coroutine |  |
| `kwik.api.endpoints.login.test_token` | function | coroutine |  |
| `kwik.api.endpoints.password_reset.password_reset_router` | instance | new | The routes for a forgotten password: Kwik(send_password_reset=...) adds them, and include_router cannot; since 2.4. Instance of `fastapi.routing.APIRouter`. |
| `kwik.api.endpoints.permissions.create_permission` | function | coroutine |  |
| `kwik.api.endpoints.permissions.delete_permission` | function | coroutine | New parameters, passed by keyword: `settings`. |
| `kwik.api.endpoints.permissions.permissions_router` | instance | unchanged | Instance of `kwik.routers.AuthenticatedRouter`. Also importable as `kwik.api.endpoints.permissions_router`. |
| `kwik.api.endpoints.permissions.purge_all_roles` | function | coroutine | New parameters, passed by keyword: `settings`. |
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
| `kwik.api.endpoints.roles.remove_all_permissions_from_role` | function | coroutine | New parameters, passed by keyword: `settings`. |
| `kwik.api.endpoints.roles.remove_all_users_from_role` | function | coroutine | New parameters, passed by keyword: `settings`. |
| `kwik.api.endpoints.roles.remove_permission_from_role` | function | coroutine |  |
| `kwik.api.endpoints.roles.remove_user_from_role` | function | coroutine | New parameters, passed by keyword: `settings`. |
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
| `kwik.api.health.build_health_router` | function | new | GET /health and GET /ready; since 2.8. Also importable as `kwik.api.build_health_router`. |
| `kwik.applications.gunicorn.KwikGunicornApplication` | class | unchanged | Bases: `gunicorn.app.base.BaseApplication`. |
| `kwik.applications.kwik.Kwik` | class | retyped | seed_db is a coroutine function taking an AsyncSession, and a plain function raises TypeError at construction; the lifespan creates an async engine and session factory. New parameters, passed by keyword: `auth_session_store_factory`. Also importable as `kwik.Kwik`, `kwik.applications.Kwik`. |
| `kwik.applications.run.run` | function | unchanged | Also importable as `kwik.applications.run`, `kwik.run`. |
| `kwik.applications.uvicorn.KwikUvicornWorker` | class | unchanged | Bases: `uvicorn_worker._workers.UvicornWorker`. |
| `kwik.auth.checked.CheckedAccount` | class | new | An account as it was when its password was checked, for open_checked_session; since 2.2. Also importable as `kwik.auth.CheckedAccount`. |
| `kwik.auth.checked.CheckedAccount.of` | method | new | Awaited; since 2.2. Also importable as `kwik.auth.CheckedAccount.of`. |
| `kwik.auth.checked.open_checked_session` | function | new | Awaited; since 2.2, opens the session of a login of your own if the account has not changed since its password was checked. Also importable as `kwik.auth.open_checked_session`. |
| `kwik.auth.cookie_sessions.CookieSessionColumns` | class | new | The columns of the table of CookieSessions, for a model of the application; since 2.5. Also importable as `kwik.auth.CookieSessionColumns`. |
| `kwik.auth.cookie_sessions.CookieSessions` | class | new | Sessions in a cookie for people outside users: open, current, close, close_all and delete_ended; since 2.5. Also importable as `kwik.auth.CookieSessions`. |
| `kwik.auth.limiter.InMemoryLoginLimiter` | class | new | Counts wrong passwords in the memory of a worker; since 2.4. Also importable as `kwik.auth.InMemoryLoginLimiter`. |
| `kwik.auth.limiter.LoginAttempt` | class | new | What a limiter is asked about: who, from where, and for what; since 2.4. Also importable as `kwik.auth.LoginAttempt`. |
| `kwik.auth.limiter.LoginLimiter` | class | new | The protocol of a login limiter: every method is a coroutine; since 2.4. Also importable as `kwik.auth.LoginLimiter`. |
| `kwik.auth.limiter.limited_attempt` | function | new | An async context manager; since 2.4, puts the login limiter around a check of your own. Used with `async with`. Also importable as `kwik.auth.limited_attempt`. |
| `kwik.auth.memory.InMemoryAuthSessionStore` | class | unchanged | Implements the async protocol; its methods are coroutines. Also importable as `kwik.auth.InMemoryAuthSessionStore`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.create` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.create`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.get` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.get`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.revoke` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.revoke`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.revoke_user` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.revoke_user`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.rotate` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.rotate`. |
| `kwik.auth.memory.InMemoryAuthSessionStore.update` | method | coroutine | Also importable as `kwik.auth.InMemoryAuthSessionStore.update`. |
| `kwik.auth.password_reset.PasswordReset` | class | new | What send_password_reset gets: the user, the token of the link and when it ends; since 2.4. Also importable as `kwik.auth.PasswordReset`. |
| `kwik.auth.password_reset.PasswordResetLimiters` | class | new | The two limits on asking for a link; since 2.4. Also importable as `kwik.auth.PasswordResetLimiters`. |
| `kwik.auth.service.IssuedSession` | class | new | The record of a session with its tokens; since 2.2. Also importable as `kwik.auth.IssuedSession`. |
| `kwik.auth.service.issue_session` | function | new | Awaited; since 2.2, open_session that returns the record too. Also importable as `kwik.auth.issue_session`. |
| `kwik.auth.service.open_session` | function | coroutine | Awaited; the store is an async store. New parameters, passed by keyword: `continues`. Also importable as `kwik.auth.open_session`. |
| `kwik.auth.service.refresh_session` | function | coroutine | Awaited; the store is an async store. New parameters, passed by keyword: `context`. Also importable as `kwik.auth.refresh_session`. |
| `kwik.auth.service.require_active_session` | function | coroutine | Awaited; the store is an async store. Also importable as `kwik.auth.require_active_session`. |
| `kwik.auth.service.revoke_session` | function | coroutine | Awaited; the store is an async store; returns the ids of the sessions that it has ended since 2.6. Also importable as `kwik.auth.revoke_session`. |
| `kwik.auth.service.revoke_user_sessions` | function | coroutine | Awaited; the store is an async store. Also importable as `kwik.auth.revoke_user_sessions`. |
| `kwik.auth.service.rotate_session` | function | new | Awaited; since 2.2, refresh_session that returns the record too. Also importable as `kwik.auth.rotate_session`. |
| `kwik.auth.sign_in_events.SignInEvent` | class | new | What on_sign_in_event gets: something that happened to an account or to its sessions; since 2.6. Also importable as `kwik.auth.SignInEvent`. |
| `kwik.auth.sign_in_events.emit_sign_in_event` | function | new | Tells the on_sign_in_event of the application of something that kwik cannot know; since 2.6. Also importable as `kwik.auth.emit_sign_in_event`. |
| `kwik.auth.sql_limiter.LoginLimitColumns` | class | new | The columns of the table of SqlLoginLimiter, for a model of the application; since 2.4. Also importable as `kwik.auth.LoginLimitColumns`. |
| `kwik.auth.sql_limiter.SqlLoginLimiter` | class | new | Counts wrong passwords in a table that all workers share; since 2.4. Also importable as `kwik.auth.SqlLoginLimiter`. |
| `kwik.auth.sql_store.AuthSessionColumns` | class | new | The columns of a table for SqlAuthSessionStore, for a model of the application; since 2.6. Also importable as `kwik.auth.AuthSessionColumns`. |
| `kwik.auth.sql_store.SqlAuthSessionStore` | class | new | An auth session store on a table of the application, in the database session of the request; since 2.6. Also importable as `kwik.auth.SqlAuthSessionStore`. |
| `kwik.auth.store.AuthSession` | class | unchanged | Also importable as `kwik.auth.AuthSession`. |
| `kwik.auth.store.AuthSessionStore` | class | unchanged | Every method is a coroutine; the protocol table lists them. Also importable as `kwik.auth.AuthSessionStore`. |
| `kwik.auth.store.store_for` | function | new | The app's store instance, else one its auth_session_store_factory builds for a database session; None without either. Also importable as `kwik.auth.store_for`. |
| `kwik.auth.token_cookie.delete_refresh_cookie` | function | new | Not awaited; deletes the cookie of the refresh token, for a logout of your own; since 2.5. Also importable as `kwik.auth.delete_refresh_cookie`. |
| `kwik.auth.token_cookie.send_refresh_cookie` | function | new | Not awaited; puts the refresh token into the cookie of a login of your own; since 2.5. Also importable as `kwik.auth.send_refresh_cookie`. |
| `kwik.bridge.call_sync` | function | new | Awaited; runs a sync function, such as a library that calls hooks, whose code can then use session and wait. |
| `kwik.bridge.session` | function | new | Not awaited; the sync view of the session given to call_sync. |
| `kwik.bridge.wait` | function | new | Not awaited; runs a coroutine to its end from the sync code that call_sync runs. |
| `kwik.concurrency.run_blocking` | function | new | Coroutine; runs a blocking callable in a worker thread and returns its result. |
| `kwik.concurrency.watch_loop` | function | new | For a block with `async with`: says which line blocks the event loop; since 2.8. |
| `kwik.core.BCRYPT_MAX_PASSWORD_BYTES` | attribute | unchanged |  |
| `kwik.core.enum.PermissionNamesBase` | class | unchanged | Bases: `enum.StrEnum`. |
| `kwik.core.enum.Permissions` | class | unchanged | Bases: `enum.StrEnum`. |
| `kwik.core.password_policy.DEFAULT_PASSWORD_MIN_LENGTH` | attribute | unchanged | Also importable as `kwik.core.DEFAULT_PASSWORD_MIN_LENGTH`. |
| `kwik.core.password_policy.configure_password_policy` | function | unchanged | Also importable as `kwik.security.configure_password_policy`. |
| `kwik.core.password_policy.password_min_length` | function | unchanged | Also importable as `kwik.security.password_min_length`. |
| `kwik.crud.api_keys.NewApiKey` | class | new | A key that was just issued, with its row; since 2.9. Also importable as `kwik.crud.NewApiKey`. |
| `kwik.crud.api_keys.crud_api_keys` | instance | new | Issues, lists and revokes API keys; since 2.9. Instance of `kwik.crud.api_keys._CRUDApiKeys`. Also importable as `kwik.crud.crud_api_keys`. |
| `kwik.crud.autocrud.ALL_FIELDS` | attribute | new | The value of list_allowed_fields that allows every column whose name does not look like a secret. Also importable as `kwik.crud.ALL_FIELDS`. |
| `kwik.crud.autocrud.AllFields` | class | new | The type of ALL_FIELDS, for an annotation of list_allowed_fields. Bases: `enum.Enum`. Also importable as `kwik.crud.AllFields`. |
| `kwik.crud.autocrud.AutoCRUD` | class | unchanged | Without list_allowed_fields clients filter and sort lists by no field. Also importable as `kwik.crud.AutoCRUD`. |
| `kwik.crud.autocrud.AutoCRUD.create` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.create`. |
| `kwik.crud.autocrud.AutoCRUD.create_from_values` | method | new | Awaited; since 2.2, create from values by the names of the attributes. Also importable as `kwik.crud.AutoCRUD.create_from_values`. |
| `kwik.crud.autocrud.AutoCRUD.create_if_not_exist` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.create_if_not_exist`. |
| `kwik.crud.autocrud.AutoCRUD.delete` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.delete`. |
| `kwik.crud.autocrud.AutoCRUD.filtered` | method | new | Builds a statement; nothing to await; a select with the filters of a list; since 2.7. Also importable as `kwik.crud.AutoCRUD.filtered`. |
| `kwik.crud.autocrud.AutoCRUD.get` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.get`. |
| `kwik.crud.autocrud.AutoCRUD.get_if_exist` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.get_if_exist`. |
| `kwik.crud.autocrud.AutoCRUD.get_multi` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.get_multi`. |
| `kwik.crud.autocrud.AutoCRUD.list_default_sort` | attribute | new | The order of a list that nobody has asked one for; since 2.7. Also importable as `kwik.crud.AutoCRUD.list_default_sort`. |
| `kwik.crud.autocrud.AutoCRUD.list_expressions` | attribute | new | Names for values that are no column, for lists; since 2.7. Also importable as `kwik.crud.AutoCRUD.list_expressions`. |
| `kwik.crud.autocrud.AutoCRUD.list_search_fields` | attribute | new | The fields in which a search in a list looks; since 2.7. Also importable as `kwik.crud.AutoCRUD.list_search_fields`. |
| `kwik.crud.autocrud.AutoCRUD.not_found_error` | method | new | Not awaited; since 2.2, the error of get_if_exist, for a class of your own to replace. Also importable as `kwik.crud.AutoCRUD.not_found_error`. |
| `kwik.crud.autocrud.AutoCRUD.paginate` | method | new | Awaited; a page of what a select of your own gives, by the rules of get_multi; since 2.7. Also importable as `kwik.crud.AutoCRUD.paginate`. |
| `kwik.crud.autocrud.AutoCRUD.refuse_duplicates` | attribute | new | Since 2.2; True makes a duplicate a DuplicatedEntityError in create and update. Also importable as `kwik.crud.AutoCRUD.refuse_duplicates`. |
| `kwik.crud.autocrud.AutoCRUD.update` | method | coroutine | Also importable as `kwik.crud.AutoCRUD.update`. |
| `kwik.crud.autocrud.AutoCRUD.update_from_values` | method | new | Awaited; since 2.2, update from values by the names of the attributes. Also importable as `kwik.crud.AutoCRUD.update_from_values`. |
| `kwik.crud.autocrud.NoDatabaseConnectionError` | class | unchanged | Bases: `builtins.Exception`. Also importable as `kwik.crud.NoDatabaseConnectionError`. |
| `kwik.crud.autocrud._sort_query` | function | removed | Deprecated alias of sort_query. Replaced by `kwik.crud.sort_query`. |
| `kwik.crud.autocrud.sort_query` | function | unchanged | Builds a statement; nothing to await. Also importable as `kwik.crud.sort_query`. |
| `kwik.crud.context.Context` | class | retyped | session is an AsyncSession; a sync Session raises TypeError. Also importable as `kwik.crud.Context`. |
| `kwik.crud.context.MaybeUserCtx` | attribute | unchanged | Context over an AsyncSession. Also importable as `kwik.crud.MaybeUserCtx`. |
| `kwik.crud.context.NoUserCtx` | attribute | unchanged | Context over an AsyncSession. Also importable as `kwik.crud.NoUserCtx`. |
| `kwik.crud.context.UserCtx` | attribute | unchanged | Context over an AsyncSession. Also importable as `kwik.crud.UserCtx`. |
| `kwik.crud.permissions.CRUDPermission` | class | unchanged | Bases: `kwik.crud.autocrud.AutoCRUD`. |
| `kwik.crud.permissions.CRUDPermission.create` | method | coroutine | Raises DuplicatedEntityError when a permission of the name exists. Also importable as `kwik.crud.crud_permissions.create`, `kwik.crud.permissions.crud_permissions.create`. |
| `kwik.crud.permissions.CRUDPermission.delete` | method | coroutine | Also importable as `kwik.crud.crud_permissions.delete`, `kwik.crud.permissions.crud_permissions.delete`. |
| `kwik.crud.permissions.CRUDPermission.get_by_name` | method | coroutine | Also importable as `kwik.crud.crud_permissions.get_by_name`, `kwik.crud.permissions.crud_permissions.get_by_name`. |
| `kwik.crud.permissions.CRUDPermission.get_roles_assignable_to` | method | coroutine | Also importable as `kwik.crud.crud_permissions.get_roles_assignable_to`, `kwik.crud.permissions.crud_permissions.get_roles_assignable_to`. |
| `kwik.crud.permissions.CRUDPermission.get_roles_assigned_to` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_permissions.get_roles_assigned_to`, `kwik.crud.permissions.crud_permissions.get_roles_assigned_to`. |
| `kwik.crud.permissions.CRUDPermission.purge_all_roles` | method | coroutine | Also importable as `kwik.crud.crud_permissions.purge_all_roles`, `kwik.crud.permissions.crud_permissions.purge_all_roles`. |
| `kwik.crud.permissions.CRUDPermission.update` | method | coroutine | Raises DuplicatedEntityError when another permission has the new name. Also importable as `kwik.crud.crud_permissions.update`, `kwik.crud.permissions.crud_permissions.update`. |
| `kwik.crud.permissions.crud_permissions` | instance | unchanged | Instance of `kwik.crud.permissions.CRUDPermission`. Also importable as `kwik.crud.crud_permissions`. |
| `kwik.crud.refuse_duplicate` | function | new | An async context manager; since 2.2, makes the refusal of a unique constraint a DuplicatedEntityError. Used with `async with`. |
| `kwik.crud.roles.CRUDRole` | class | unchanged | Bases: `kwik.crud.autocrud.AutoCRUD`. |
| `kwik.crud.roles.CRUDRole.assign_permission` | method | coroutine | Also importable as `kwik.crud.crud_roles.assign_permission`, `kwik.crud.roles.crud_roles.assign_permission`. |
| `kwik.crud.roles.CRUDRole.assign_user` | method | coroutine | Also importable as `kwik.crud.crud_roles.assign_user`, `kwik.crud.roles.crud_roles.assign_user`. |
| `kwik.crud.roles.CRUDRole.create` | method | coroutine | Raises DuplicatedEntityError when a role of the name exists. Also importable as `kwik.crud.crud_roles.create`, `kwik.crud.roles.crud_roles.create`. |
| `kwik.crud.roles.CRUDRole.get_by_name` | method | coroutine | Also importable as `kwik.crud.crud_roles.get_by_name`, `kwik.crud.roles.crud_roles.get_by_name`. |
| `kwik.crud.roles.CRUDRole.get_permissions_assignable_to` | method | coroutine | Also importable as `kwik.crud.crud_roles.get_permissions_assignable_to`, `kwik.crud.roles.crud_roles.get_permissions_assignable_to`. |
| `kwik.crud.roles.CRUDRole.get_permissions_assigned_to` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_roles.get_permissions_assigned_to`, `kwik.crud.roles.crud_roles.get_permissions_assigned_to`. |
| `kwik.crud.roles.CRUDRole.get_users_with` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_roles.get_users_with`, `kwik.crud.roles.crud_roles.get_users_with`. |
| `kwik.crud.roles.CRUDRole.get_users_without` | method | coroutine | Also importable as `kwik.crud.crud_roles.get_users_without`, `kwik.crud.roles.crud_roles.get_users_without`. |
| `kwik.crud.roles.CRUDRole.remove_all_permissions` | method | coroutine | Also importable as `kwik.crud.crud_roles.remove_all_permissions`, `kwik.crud.roles.crud_roles.remove_all_permissions`. |
| `kwik.crud.roles.CRUDRole.remove_all_users` | method | coroutine | Also importable as `kwik.crud.crud_roles.remove_all_users`, `kwik.crud.roles.crud_roles.remove_all_users`. |
| `kwik.crud.roles.CRUDRole.remove_permission` | method | coroutine | Also importable as `kwik.crud.crud_roles.remove_permission`, `kwik.crud.roles.crud_roles.remove_permission`. |
| `kwik.crud.roles.CRUDRole.remove_user` | method | coroutine | Also importable as `kwik.crud.crud_roles.remove_user`, `kwik.crud.roles.crud_roles.remove_user`. |
| `kwik.crud.roles.CRUDRole.update` | method | coroutine | Raises DuplicatedEntityError when another role has the new name. Also importable as `kwik.crud.crud_roles.update`, `kwik.crud.roles.crud_roles.update`. |
| `kwik.crud.roles.crud_roles` | instance | unchanged | Instance of `kwik.crud.roles.CRUDRole`. Also importable as `kwik.crud.crud_roles`. |
| `kwik.crud.users.CRUDUsers` | class | new | Since 2.3, the public name of the class of crud_users. Also importable as `kwik.crud.CRUDUsers`. |
| `kwik.crud.users._CRUDUsers` | class | unchanged | Bases: `kwik.crud.autocrud.AutoCRUD`. |
| `kwik.crud.users._CRUDUsers.admin_reset_password` | method | coroutine | Also importable as `kwik.crud.crud_users.admin_reset_password`, `kwik.crud.users.crud_users.admin_reset_password`. |
| `kwik.crud.users._CRUDUsers.authenticate` | method | coroutine | Also importable as `kwik.crud.crud_users.authenticate`, `kwik.crud.users.crud_users.authenticate`. |
| `kwik.crud.users._CRUDUsers.change_password` | method | coroutine | Also importable as `kwik.crud.crud_users.change_password`, `kwik.crud.users.crud_users.change_password`. |
| `kwik.crud.users._CRUDUsers.create` | method | coroutine | Raises DuplicatedEntityError when a user with the email exists. Also importable as `kwik.crud.crud_users.create`, `kwik.crud.users.crud_users.create`. |
| `kwik.crud.users._CRUDUsers.create_if_not_exist` | method | coroutine | Also importable as `kwik.crud.crud_users.create_if_not_exist`, `kwik.crud.users.crud_users.create_if_not_exist`. |
| `kwik.crud.users._CRUDUsers.dormant_permission_names` | method | new | Awaited; since 2.3, what inactive roles grant, which protects an account too. Also importable as `kwik.crud.crud_users.dormant_permission_names`, `kwik.crud.users.crud_users.dormant_permission_names`. |
| `kwik.crud.users._CRUDUsers.get_by_email` | method | coroutine | Also importable as `kwik.crud.crud_users.get_by_email`, `kwik.crud.users.crud_users.get_by_email`. |
| `kwik.crud.users._CRUDUsers.get_permissions` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_users.get_permissions`, `kwik.crud.users.crud_users.get_permissions`. |
| `kwik.crud.users._CRUDUsers.get_roles` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_users.get_roles`, `kwik.crud.users.crud_users.get_roles`. |
| `kwik.crud.users._CRUDUsers.has_permissions` | method | coroutine | Takes context and no longer falls back to a detached user. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_users.has_permissions`, `kwik.crud.users.crud_users.has_permissions`. |
| `kwik.crud.users._CRUDUsers.has_roles` | method | coroutine | Takes context. New parameters, passed by keyword: `context`. Also importable as `kwik.crud.crud_users.has_roles`, `kwik.crud.users.crud_users.has_roles`. |
| `kwik.crud.users._CRUDUsers.is_active` | method | unchanged | Pure check; stays sync. Also importable as `kwik.crud.crud_users.is_active`, `kwik.crud.users.crud_users.is_active`. |
| `kwik.crud.users._CRUDUsers.permission_names` | method | new | Awaited; since 2.3, what a user may do: the one method to replace for another rule. Also importable as `kwik.crud.crud_users.permission_names`, `kwik.crud.users.crud_users.permission_names`. |
| `kwik.crud.users._CRUDUsers.reset_password` | method | coroutine | Also importable as `kwik.crud.crud_users.reset_password`, `kwik.crud.users.crud_users.reset_password`. |
| `kwik.crud.users._CRUDUsers.update` | method | coroutine | Raises DuplicatedEntityError when another user has the new email. Also importable as `kwik.crud.crud_users.update`, `kwik.crud.users.crud_users.update`. |
| `kwik.crud.users.crud_users` | instance | unchanged | Instance of `kwik.crud.users._CRUDUsers`. Also importable as `kwik.crud.crud_users`. |
| `kwik.database.KwikAsyncSession` | class | new | AsyncSession whose commit runs the after-commit callbacks. Bases: `sqlalchemy.ext.asyncio.session.AsyncSession`. |
| `kwik.database.after_commit` | function | new | Runs a callback once the session's outermost transaction commits. |
| `kwik.database.after_rollback` | function | new | Registers a callback for a transaction that ends without a commit; since 2.9. |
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
| `kwik.database.set_audit_user` | function | new | Says who writes what a session writes; since 2.9. |
| `kwik.database.wait_for_database` | function | new | Awaited; returns when PostgreSQL answers; since 2.8. |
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
| `kwik.dependencies.pagination.PaginationParameters` | class | new | Since 2.2, what Pagination gives an endpoint. Also importable as `kwik.dependencies.PaginationParameters`. |
| `kwik.dependencies.pagination._parse_pagination_parameters` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.pagination.bounded_pagination` | function | new | Not awaited; since 2.2, a dependency like Pagination with a bound of its own. Also importable as `kwik.dependencies.bounded_pagination`. |
| `kwik.dependencies.permissions._check_signed_in` | function | new | Private; since 2.3, the dependency behind signed_in_only. |
| `kwik.dependencies.permissions._check_token` | function | new | Private; since 2.3, the dependency of the login routes that ask only for a token. |
| `kwik.dependencies.permissions.declares_access` | function | new | Not awaited; since 2.3, a dependency that runs a check of the application and says that it decides who may call the route. Also importable as `kwik.dependencies.declares_access`. |
| `kwik.dependencies.permissions.forbid_privilege_escalation` | function | coroutine | Awaited; takes the CRUD context. New parameters, passed by keyword: `context`. Also importable as `kwik.dependencies.forbid_privilege_escalation`. |
| `kwik.dependencies.permissions.has_any_permission` | function | new | Not awaited; since 2.2, like has_permission for a user who holds any one of the names. Also importable as `kwik.dependencies.has_any_permission`. |
| `kwik.dependencies.permissions.has_permission` | function | unchanged | Sync factory; the dependency it returns is async. Also importable as `kwik.dependencies.has_permission`. |
| `kwik.dependencies.permissions.has_permission.<locals>.check_permissions` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.permissions.signed_in_only` | function | new | Not awaited; since 2.3, a dependency for a route that every signed-in user may call. Also importable as `kwik.dependencies.signed_in_only`. |
| `kwik.dependencies.search_query.Search` | attribute | new | The text of ?search=, for paginate and filtered; since 2.7. Also importable as `kwik.dependencies.Search`. |
| `kwik.dependencies.search_query._read_search` | function | new | Private; since 2.7, the callable of Search. |
| `kwik.dependencies.session.Session` | attribute | retyped | Annotated AsyncSession. Also importable as `kwik.dependencies.Session`. |
| `kwik.dependencies.session._commit_session` | function | retyped | Async generator dependency; not awaited. |
| `kwik.dependencies.session._get_session` | function | retyped | Async generator dependency that yields an AsyncSession; not awaited. |
| `kwik.dependencies.settings.Settings` | attribute | unchanged | Also importable as `kwik.dependencies.Settings`. |
| `kwik.dependencies.settings._get_settings` | function | coroutine | Same identity; now an async def dependency. Also importable as `kwik.dependencies.get_settings`, `kwik.dependencies.settings.get_settings`. |
| `kwik.dependencies.sorting_query.ParsedSortingQuery` | attribute | new | Since 2.2 exported; what Sorting gives an endpoint. Also importable as `kwik.dependencies.ParsedSortingQuery`. |
| `kwik.dependencies.sorting_query.Sorting` | attribute | unchanged | Also importable as `kwik.dependencies.Sorting`. |
| `kwik.dependencies.sorting_query._parse_sorting_query` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.token.AuthSessions` | attribute | unchanged | The store is an async store; its methods are coroutines. Also importable as `kwik.dependencies.AuthSessions`. |
| `kwik.dependencies.token._bearer_payload` | function | new | Decodes the bearer token and checks its auth session once per request; never raises an authentication error. |
| `kwik.dependencies.token._bearer_token` | function | coroutine | Same identity; now an async def dependency. |
| `kwik.dependencies.token._get_auth_session_store` | function | coroutine | Same identity; now an async def dependency that also takes the request, the session and the settings. |
| `kwik.dependencies.token._http_request` | function | new | Since 2.1. Gives the dependencies that authenticate their HTTP request; for a WebSocket it raises a TypeError that names the way. |
| `kwik.dependencies.token.bearer_scheme` | instance | unchanged | Instance of `fastapi.security.http.HTTPBearer`. |
| `kwik.dependencies.token.current_token` | attribute | unchanged | On a request an API key authenticated, a bearer token sent with it is now ignored: 401, where 1.x returned the token's payload; use resolved_user or ApiKeyContext there. This needs verify_api_key to run first, as a router or route dependency (ApiKeyRouter) does: a current_token parameter declared before an ApiKeyContext parameter still gets the bearer token. Also importable as `kwik.dependencies.current_token`. |
| `kwik.dependencies.token.get_token` | function | coroutine | Same identity; now an async def dependency. On a request an API key authenticated, a bearer token sent with it is now ignored: 401, where 1.x returned the token's payload; use resolved_user or ApiKeyContext there. This needs verify_api_key to run first, as a router or route dependency (ApiKeyRouter) does: a current_token parameter declared before an ApiKeyContext parameter still gets the bearer token. An entry for get_token in dependency_overrides no longer reaches current_user or UserContext: override _bearer_token, _get_auth_session_store or the user dependency itself. No longer takes raw_token, settings and store: it takes the payload of the bearer token, so a direct call with the 1.x arguments fails. |
| `kwik.dependencies.users._bearer_user` | function | new | Loads the user (and the impersonator) once per request; never raises an authentication error. |
| `kwik.dependencies.users._get_current_user` | function | coroutine | Same identity; now an async def dependency. On a request an API key authenticated, a bearer token sent with it is now ignored: 401, where 1.x returned the token's user; use resolved_user or ApiKeyContext there. This needs verify_api_key to run first, as a router or route dependency (ApiKeyRouter) does: a current_user parameter declared before an ApiKeyContext parameter still gets the bearer token's user. No longer takes token and session: it takes the user loaded from the bearer token, so a direct call with the 1.x arguments fails. |
| `kwik.dependencies.users._resolve_current_user` | function | coroutine | Same identity; now an async def dependency. No longer takes raw_token, settings, session and store: it takes the request and the user loaded from the bearer token, so a direct call with the 1.x arguments fails. |
| `kwik.dependencies.users.current_user` | attribute | unchanged | On a request an API key authenticated, a bearer token sent with it is now ignored: 401, where 1.x returned the token's user; use resolved_user or ApiKeyContext there. This needs verify_api_key to run first, as a router or route dependency (ApiKeyRouter) does: a current_user parameter declared before an ApiKeyContext parameter still gets the bearer token's user. Also importable as `kwik.dependencies.current_user`. |
| `kwik.dependencies.users.resolved_user` | attribute | unchanged | Also importable as `kwik.dependencies.resolved_user`. |
| `kwik.exceptions.answers.ErrorAnswer` | class | new | What an error is answered with: status, detail, code and headers; since 2.9. Also importable as `kwik.exceptions.ErrorAnswer`. |
| `kwik.exceptions.answers.answer_for` | function | new | Returns an ErrorAnswer, or None for an error that nobody answers; since 2.9. Also importable as `kwik.exceptions.answer_for`. |
| `kwik.exceptions.answers.error_responses` | function | new | The responses of a route that raises these errors, for the OpenAPI document; since 2.9. Also importable as `kwik.exceptions.error_responses`. |
| `kwik.exceptions.auth.AuthSessionsNotConfiguredError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.AuthSessionsNotConfiguredError`. |
| `kwik.exceptions.auth.InvalidBearerTokenError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.InvalidBearerTokenError`. |
| `kwik.exceptions.auth.MissingBearerTokenError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.MissingBearerTokenError`. |
| `kwik.exceptions.auth.NotSignedInError` | class | new | A request without a cookie session that works: 401 without a challenge; since 2.5. Also importable as `kwik.exceptions.NotSignedInError`. |
| `kwik.exceptions.auth.OtherOriginError` | class | new | A page of another origin has caused a request in which a cookie counts: 403; since 2.5. Also importable as `kwik.exceptions.OtherOriginError`. |
| `kwik.exceptions.auth.RefreshTokenReusedError` | class | new | Since 2.2, a SessionRevokedError for a refresh token that is presented again. Bases: `kwik.exceptions.auth.SessionRevokedError`. Also importable as `kwik.exceptions.RefreshTokenReusedError`. |
| `kwik.exceptions.auth.SessionRevokedError` | class | unchanged | Bases: `kwik.exceptions.auth.InvalidBearerTokenError`. Also importable as `kwik.exceptions.SessionRevokedError`. |
| `kwik.exceptions.base.AccessDeniedError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.AccessDeniedError`. |
| `kwik.exceptions.base.BadRequestError` | class | new | Answers 400 with its text; raise it in place of a ValueError for the client. Bases: `kwik.exceptions.base.KwikError`, `builtins.ValueError`. Also importable as `kwik.exceptions.BadRequestError`. |
| `kwik.exceptions.base.DuplicatedEntityError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.DuplicatedEntityError`. |
| `kwik.exceptions.base.EntityNotFoundError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.EntityNotFoundError`. |
| `kwik.exceptions.base.FileTooLargeError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.FileTooLargeError`. |
| `kwik.exceptions.base.KwikError` | class | unchanged | Bases: `builtins.Exception`. Also importable as `kwik.exceptions.KwikError`. |
| `kwik.exceptions.base.NoAdministratorLeftError` | class | new | A change that would leave nobody who can administer access control, which kwik's routes refuse with 409; since 2.3. Also importable as `kwik.exceptions.NoAdministratorLeftError`. |
| `kwik.exceptions.base.StoredFileNotFoundError` | class | new | Raised for the name of a stored file that is not there; since 2.9. Also importable as `kwik.exceptions.StoredFileNotFoundError`. |
| `kwik.exceptions.base.TokenValidationError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.TokenValidationError`. |
| `kwik.exceptions.base.TooManyRequestsError` | class | new | A client that has to wait: 429 with Retry-After; since 2.4. Also importable as `kwik.exceptions.TooManyRequestsError`. |
| `kwik.exceptions.handler.integrity_error_handler` | function | new | Since 2.1. Answers 409 when a foreign key is violated. Also importable as `kwik.exceptions.integrity_error_handler`. |
| `kwik.exceptions.handler.kwik_exception_handler` | function | unchanged | Also importable as `kwik.exceptions.kwik_exception_handler`. |
| `kwik.exceptions.handler.operational_error_handler` | function | new | Since 2.1. Answers 503 with Retry-After when PostgreSQL refuses the connection or cannot be reached. Also importable as `kwik.exceptions.operational_error_handler`. |
| `kwik.exceptions.handler.pool_timeout_handler` | function | new | Answers 503 with Retry-After when a request gets no database connection in time. Also importable as `kwik.exceptions.pool_timeout_handler`. |
| `kwik.exceptions.handler.stale_data_error_handler` | function | new | Since 2.1. Answers 409 when another transaction has deleted the row that a request changes. Also importable as `kwik.exceptions.stale_data_error_handler`. |
| `kwik.exceptions.handler.value_error_handler` | function | unchanged | Logs a warning for each ValueError it answers; kwik 3 will answer them with 500. Also importable as `kwik.exceptions.value_error_handler`. |
| `kwik.exceptions.users.AuthenticationFailedError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.AuthenticationFailedError`. |
| `kwik.exceptions.users.InactiveUserError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.InactiveUserError`. |
| `kwik.exceptions.users.PasswordTooLongError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.PasswordTooLongError`. |
| `kwik.exceptions.users.UserNotFoundError` | class | unchanged | Bases: `kwik.exceptions.base.KwikError`. Also importable as `kwik.exceptions.UserNotFoundError`. |
| `kwik.logging.RequestIdFilter` | class | new | The id for the format of a handler of the standard library; since 2.8. |
| `kwik.logging.bind_request_id` | function | new | Around a block, with `with`: gives a task the id of its request; since 2.8. |
| `kwik.logging.capture_stdlib` | function | new | The log of the standard library goes through kwik's; since 2.8. |
| `kwik.logging.configure_logging` | function | unchanged |  |
| `kwik.logging.current_request_id` | function | new | The id of the request that is being answered; since 2.8. |
| `kwik.logging.forward_to_stdlib` | function | new | The log of kwik goes to the standard library's; since 2.8. |
| `kwik.mail.Attachment` | class | new | A file that goes with an e-mail; since 2.3. |
| `kwik.mail.Email` | class | new | What to send, and to whom; since 2.3. |
| `kwik.mail.MailError` | class | new | An e-mail that was not sent, or not to everybody; since 2.3. |
| `kwik.mail.MailSender` | class | new | The protocol of what sends an e-mail; since 2.3. |
| `kwik.mail.MailSettings` | class | new | How to reach the mail server; since 2.3. |
| `kwik.mail.MemorySender` | class | new | A sender for tests, which keeps the e-mails; since 2.3. |
| `kwik.mail.SmtpSender` | class | new | A sender over SMTP; since 2.3. |
| `kwik.models.api_key.ApiKey` | class | unchanged | prefix is kwik_ by default, and created_at has a time zone. Bases: `kwik.models.base.Base`. Also importable as `kwik.models.ApiKey`. |
| `kwik.models.base.Base` | class | unchanged | Adds awaitable_attrs for async sessions. Bases: `sqlalchemy.ext.asyncio.session.AsyncAttrs`, `sqlalchemy.orm.decl_api.DeclarativeBase`. Also importable as `kwik.models.Base`. |
| `kwik.models.mixins.RecordInfoMixin` | class | unchanged | Bases: `kwik.models.mixins.TimeStampsMixin`, `kwik.models.mixins.UserMixin`. Also importable as `kwik.models.RecordInfoMixin`. |
| `kwik.models.mixins.TimeStampsMixin` | class | unchanged | last_modification_time is set by the application clock, in naive UTC. Also importable as `kwik.models.TimeStampsMixin`. |
| `kwik.models.mixins.UserMixin` | class | unchanged | Also importable as `kwik.models.UserMixin`. |
| `kwik.models.user.Permission` | class | unchanged | Relationships raise instead of loading lazily; load them with loader options. The name is unique. Bases: `kwik.models.base.Base`, `kwik.models.mixins.RecordInfoMixin`. Also importable as `kwik.models.Permission`. |
| `kwik.models.user.Role` | class | unchanged | Relationships raise instead of loading lazily; load them with loader options. The name is unique. Bases: `kwik.models.base.Base`, `kwik.models.mixins.RecordInfoMixin`. Also importable as `kwik.models.Role`. |
| `kwik.models.user.RolePermission` | class | unchanged | The pair of role and permission is unique. Bases: `kwik.models.base.Base`, `kwik.models.mixins.RecordInfoMixin`. Also importable as `kwik.models.RolePermission`. |
| `kwik.models.user.User` | class | unchanged | Relationships raise instead of loading lazily; load them with loader options. Bases: `kwik.models.base.Base`. Also importable as `kwik.models.User`. |
| `kwik.models.user.UserRole` | class | unchanged | The pair of user and role is unique. Bases: `kwik.models.base.Base`, `kwik.models.mixins.RecordInfoMixin`. Also importable as `kwik.models.UserRole`. |
| `kwik.routers.ApiKeyRouter` | class | unchanged | Bases: `fastapi.routing.APIRouter`. |
| `kwik.routers.AuthenticatedRouter` | class | unchanged | Bases: `fastapi.routing.APIRouter`. |
| `kwik.routers.RouteAccess` | class | new | What route_access lists: the method, the path, what the route requires and the permissions; since 2.3. |
| `kwik.routers.route_access` | function | new | Not awaited; since 2.3, the routes of an application with what each asks of its caller. |
| `kwik.runner.AsyncRunner` | class | new | Runs coroutine functions from code that is not async, such as tasks of a task queue and scripts; takes a callable that returns the settings. |
| `kwik.runner.AsyncRunner.run` | method | new | Sync; runs a coroutine function on a new event loop and returns its result; raises RuntimeError where an event loop is running. |
| `kwik.runner.AsyncRunner.script` | method | new | Sync; runs a coroutine function and exits the process with the status it returns. |
| `kwik.runner.AsyncRunner.transaction` | method | new | Gives the coroutine that run drives a KwikAsyncSession, committed when the block completes unless commit is false. Used with `async with`. |
| `kwik.schemas.api_key.ApiKeyDefinition` | class | new | The name and the expiry of a key to issue; since 2.9. Also importable as `kwik.schemas.ApiKeyDefinition`. |
| `kwik.schemas.api_key.ApiKeyIssued` | class | new | The answer that has the key itself; since 2.9. Also importable as `kwik.schemas.ApiKeyIssued`. |
| `kwik.schemas.api_key.ApiKeyProfile` | class | new | A key without itself and without its hash; since 2.9. Also importable as `kwik.schemas.ApiKeyProfile`. |
| `kwik.schemas.auth.PasswordResetRequest` | class | new | The body of POST /login/request-password-reset; since 2.4. Also importable as `kwik.schemas.PasswordResetRequest`. |
| `kwik.schemas.auth.RefreshRequest` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.RefreshRequest`. |
| `kwik.schemas.auth.ResetTokenCheck` | class | new | The body of POST /login/check-reset-token; since 2.4. Also importable as `kwik.schemas.ResetTokenCheck`. |
| `kwik.schemas.error.ErrorResponse` | class | new | The schema of an error, with its detail and its code; since 2.9. Also importable as `kwik.schemas.ErrorResponse`. |
| `kwik.schemas.mixins.AtLeastOneFieldMixin` | class | unchanged | Bases: `pydantic.main.BaseModel`. |
| `kwik.schemas.mixins.ORMMixin` | class | unchanged | Bases: `pydantic.main.BaseModel`. Also importable as `kwik.schemas.ORMMixin`. |
| `kwik.schemas.mixins.RecordInfoMixin` | class | unchanged | Bases: `kwik.schemas.mixins.ORMMixin`. Also importable as `kwik.schemas.RecordInfoMixin`. |
| `kwik.schemas.pagination.Page` | class | new | Since 2.2, the type of what a list endpoint returns, of which Paginated is the schema. Also importable as `kwik.schemas.Page`. |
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
| `kwik.security._assert_acting_account_active` | function | coroutine | Awaited; takes an AsyncSession. New parameters, passed by keyword: `settings`. |
| `kwik.security.authenticate_from_payload` | function | new | Awaited; since 2.2, checks the payload of a decoded token again, without its expiry, on a connection that stays open. |
| `kwik.security.authenticate_from_token` | function | coroutine | Awaited; takes an AsyncSession. |
| `kwik.security.burn_password_check` | function | unchanged | Sync and blocking; burn_password_check_async is the coroutine. Blocks the calling thread. |
| `kwik.security.burn_password_check_async` | function | new | Coroutine; burn_password_check in a worker thread. |
| `kwik.security.check_password` | function | new | Coroutine; verify_password in a worker thread. |
| `kwik.security.create_refresh_token` | function | unchanged |  |
| `kwik.security.create_token` | function | unchanged |  |
| `kwik.security.decode_token` | function | unchanged |  |
| `kwik.security.generate_password_reset_token` | function | unchanged |  |
| `kwik.security.get_password_hash` | function | unchanged | Sync and blocking; hash_password is the coroutine. Blocks the calling thread. |
| `kwik.security.hash_api_key` | function | new | Not awaited; the hash of an API key, as the table has it; since 2.9. |
| `kwik.security.hash_password` | function | new | Coroutine; get_password_hash in a worker thread. |
| `kwik.security.password_fingerprint` | function | unchanged |  |
| `kwik.security.verify_password` | function | unchanged | Sync and blocking; check_password is the coroutine. Blocks the calling thread. |
| `kwik.security.verify_password_reset_token` | function | coroutine | Awaited; takes an async context. |
| `kwik.seed.ADMIN_ROLE` | attribute | new | The name of the role that the first administrator gets. |
| `kwik.seed.register_first_administrator` | function | new | Awaited; since 2.2, creates the first user of an empty database, without a role; None when there is a user. |
| `kwik.seed.seed_admin_user` | function | new | Coroutine; creates the built-in permissions and the first administrator where they are missing, and is what Kwik(seed_db=...) takes. |
| `kwik.seed.seed_permissions` | function | new | Awaited; since 2.2, creates the permissions of an application that are missing, in one statement. |
| `kwik.settings.BaseKwikSettings` | class | unchanged | Bases: `kwik.settings.ServerSettings`, `kwik.settings.UploadSettings`. |
| `kwik.settings.ServerSettings` | class | unchanged | Bases: `pydantic_settings.main.BaseSettings`. |
| `kwik.settings.UploadSettings` | class | unchanged | Bases: `pydantic_settings.main.BaseSettings`. |
| `kwik.settings.redacted_settings_dump` | function | unchanged |  |
| `kwik.testing` | module | unchanged |  |
| `kwik.testing.KwikClient` | class | new | The async client that the client fixture yields, bound to the test's session. Bases: `httpx2.AsyncClient`. |
| `kwik.testing.captured_statements` | function | new | A context manager; documented since 2.2, gives the list of the statements that a block sends. |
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
| `kwik.testing.fixtures.core_fixtures.seed_admin_user` | function | coroutine | Awaited; takes an AsyncSession. The same function as kwik.seed.seed_admin_user. Also importable as `kwik.testing.fixtures.seed_admin_user`. |
| `kwik.testing.fixtures.core_fixtures.session` | fixture | retyped | Rolled back after the test; the application gets its own sessions on the same connection. Also importable as `kwik.testing.fixtures.session`. |
| `kwik.testing.fixtures.core_fixtures.settings` | fixture | unchanged | Settings for the test container. Also importable as `kwik.testing.fixtures.settings`. |
| `kwik.testing.fixtures.engine_registry` | fixture | new | Internal; the engines kwik creates on the worker, held weakly. |
| `kwik.testing.fixtures.factories.permission_factory` | fixture | retyped | The factory is an async callable. Also importable as `kwik.testing.fixtures.permission_factory`, `kwik.testing.permission_factory`. |
| `kwik.testing.fixtures.factories.role_factory` | fixture | retyped | The factory is an async callable. Also importable as `kwik.testing.fixtures.role_factory`, `kwik.testing.role_factory`. |
| `kwik.testing.fixtures.factories.user_factory` | fixture | retyped | The factory is an async callable. Also importable as `kwik.testing.fixtures.user_factory`, `kwik.testing.user_factory`. |
| `kwik.testing.fixtures.identity_aware_client` | fixture | new | The client of the client fixture, to send requests as a user; since 2.9. |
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
| `kwik.testing.is_in_application` | function | new | Not awaited; documented since 2.2, whether a request runs the code. |
| `kwik.testing.is_refresh` | function | new | True for a statement with which the client reads the objects a test holds again; for a before_cursor_execute listener. |
| `kwik.testing.query_counting.assert_max_queries` | function | retyped | Takes an AsyncSession or an AsyncEngine as its first parameter, renamed from session to target. Also importable as `kwik.testing.assert_max_queries`. |
| `kwik.testing.refresh_held_objects` | function | new | Awaited; documented since 2.2, reads the objects of a session again. |
| `kwik.testing.scenario.Scenario` | class | unchanged | Also importable as `kwik.testing.Scenario`. |
| `kwik.testing.scenario.Scenario.build` | method | coroutine | Also importable as `kwik.testing.Scenario.build`. |
| `kwik.testing.scenario.ScenarioResult` | class | unchanged | Also importable as `kwik.testing.ScenarioResult`. |
| `kwik.utils.files.delete_file` | function | new | Awaited; deletes a stored file, with a session once that has committed; since 2.9. Also importable as `kwik.utils.delete_file`. |
| `kwik.utils.files.file_response` | function | new | Awaited; the response with a stored file; since 2.9. Also importable as `kwik.utils.file_response`. |
| `kwik.utils.files.find_file` | function | new | Awaited; the path of a stored file; since 2.9. Also importable as `kwik.utils.find_file`. |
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
| `identity_aware_client` | function | no | `kwik.testing.IdentityAwareTestClient` | new | The client of the client fixture, to send requests as a user; since 2.9 |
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

[tool]: https://github.com/dmezzogori/kwik/blob/v2.9.0/tools/kwik-migrate/README.md#a-conversion-step-by-step
[tool-settings]: https://github.com/dmezzogori/kwik/blob/v2.9.0/tools/kwik-migrate/README.md#settings
[tool-codes]: https://github.com/dmezzogori/kwik/blob/v2.9.0/tools/kwik-migrate/README.md#report-codes
[tool-limits]: https://github.com/dmezzogori/kwik/blob/v2.9.0/tools/kwik-migrate/README.md#limits
[changelog]: https://github.com/dmezzogori/kwik/blob/main/CHANGELOG.md
