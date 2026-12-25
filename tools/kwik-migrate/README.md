# kwik-migrate

Helps applications move from kwik 1.x (synchronous SQLAlchemy) to kwik 2.0 (asynchronous).

The tool has no dependency on kwik and runs against a kwik 1.x project.

It is not on PyPI, so do not install a package of this name from there. `uvx` builds it from the kwik repository, at the
tag of kwik 2.0. This alias for bash and zsh gives the command that the text below uses:

```bash
alias kwik-migrate='uvx --from "git+https://github.com/dmezzogori/kwik@v2.0.0#subdirectory=tools/kwik-migrate" kwik-migrate'
kwik-migrate --help
```

With a checkout of the repository, as for work on the tool itself, the command is this one, with the path of the
checkout before `tools`:

```bash
uv run --project tools/kwik-migrate kwik-migrate --help
```

## Commands

- `prepare`: work on a 1.x project before the move.
  - `prepare lazy-loads` is read-only: it reports the relationships that load lazily and the code that reads them.
  - `prepare query` **rewrites files in place** unless `--dry-run` is given.
- `convert`: **rewrites a project in place** to the asynchronous API of 2.0, unless `--dry-run` is given.

Every `prepare` subcommand takes `--root DIR`. By default the root is the nearest directory at or above the first `PATH`
that contains a `pyproject.toml`, otherwise the first `PATH`. Reports give paths relative to the root, posix-style;
paths outside it stay absolute. The root must be the import root of the application (the directory holding the `src/`
layout or the top-level package): module names, and so the match between static names and recorded classes, are computed
from it.

## A conversion, step by step

The tool changes what it can prove right and lists the rest. Whatever you correct in the 1.x code, before the
conversion, it converts together with everything that depends on it; after the conversion that is work by hand. So most
of the time goes into steps 1 and 2, which leave the application on kwik 1.x with its tests passing. Work on a branch,
in the directory of the application, with the alias from above.

1. **Prepare.** The first command lists the relationships that load when they are read, which an async session cannot
   do: load them with the object, as with `lazy="selectin"`. It lists the deferred columns too, as a `review`: one that
   nothing reads may stay deferred, and for the others write `undefer(...)` in the statements whose objects they are read
   from. The second rewrites `session.query(...)` and lists what it leaves. Do what is an `edit`:
   [the table of codes](#report-codes) has the severities, and so has `--format json`.

   Run the tests after each relationship that you change, since `lazy="selectin"` also changes what 1.x code gets,
   without an exception. `session.refresh(shelf)`, which `AutoCRUD.create` does, loads `shelf.books` then, while it is
   empty. Rows that are added by their foreign key afterwards, as `Book(shelf_id=shelf.id)`, are missing in it, also
   after a query with `selectinload`. Load it explicitly there: `session.refresh(shelf, ["books"])`.

   `selectin` also reads the collection together with its object, and so before a `FOR UPDATE` that comes later, where
   the lazy load came after it: the lines of an order that is locked then may be old ones. Read them again once the lock
   is held, with the same `refresh`.

   Then commit. The tests have queries too, so both directories are named; for a project without `src`, write `.` in
   their place.

   ```bash
   kwik-migrate prepare lazy-loads src tests
   kwik-migrate prepare query src tests --diff-out query.diff > query.txt
   ```

   `LZ001` names a relationship without a fix, since the loading that suits it depends on the code that reads it;
   `lazy="selectin"` is the usual one. It sends another query for the relationship after a statement that loads such
   objects, also where nothing reads it. A test that counts queries can fail for that reason alone: give it the new
   number.

2. **Look at the conversion without making it,** and repeat this while the 1.x code can still take a correction.

   ```bash
   kwik-migrate convert . --dry-run --diff-out dry.diff > dry.txt
   ```

   In this order, because each can change what comes after it:

   - files that cannot be read (`PARSE`), and names in the settings that the tool does not find;
   - what [the settings](#settings) decide: which code stays synchronous and which the event loop runs (`CV020`,
     `CV022`). The fix for a dispatch table has two halves. Its functions that use a session go into `async_roots` now,
     so that they are converted. The rest, such as the `await` where the table is used, is for step 4.
     Before you add a function to `async_roots`, note the place that its `CV011` or `CV022` names: the setting says that
     code which the tool cannot see awaits the function, and this can take the entry away. It stays where a call in
     sight drops the coroutine, or may do so, as `args.run(args)` in a command line, but not when a helper of the
     project registers the function, as in `command(commands, "count", count)`. The noted places are for step 4 too.
     Steps that `|` puts together, as in `intake = Pipeline(load) | store`, are such a table too. Where `__or__` makes a
     new object, the tool does not see that the pipeline calls those after the first: they have no entry, or a `CV021`
     which says that nothing in sight runs them in the event loop. Look for them yourself, add them to `async_roots`,
     and in step 4 await each step where the pipeline calls it;
   - the Celery tasks. They need a runner (`CV043`), in a module of its own that the setting `runner` names, such as
     `src/app/jobs/runner.py`. It takes the class or function that gives the tasks their settings:

     ```python
     from kwik.runner import AsyncRunner

     from app.settings import Settings

     runner = AsyncRunner(Settings)
     ```

     The tool only reads this module. Nothing may import it before step 3, because kwik 1.x has no `kwik.runner`. A
     plain task with its own `with session_scope(...)` is split completely. A bound task (`CV040`) and one whose session
     is made in a helper (`CV042`) are left to you;
   - annotations. Many `CV022` ask for one and for no setting: "nothing in the function shows that it is an async one".
     With `db: Session` in the 1.x code the function is converted, and so is what calls it, unless a table or a registry
     has it: such a function goes into `async_roots`, as above;
   - what can be written in another way in 1.x too: a list comprehension in place of a generator expression (`CV034`;
     ruff's `C419` objects to it until step 3), a type annotation where the tool does not know an object (`CV010`), and
     the entries of the family `prepare`.

   Run the tests, and commit.

3. **Convert,** and commit the report and the diff with the code.

   ```bash
   kwik-migrate convert . --diff-out convert.diff > convert.txt
   ```

   Raise the kwik dependency to 2.0 and put `kwik[testing]` into the development dependencies, since pytest and
   Testcontainers no longer come with kwik alone. Run the import sorter and the formatter of the project (the tool does
   not sort the imports that it adds), and set `asyncio_mode = "auto"` and
   `asyncio_default_fixture_loop_scope = "session"` in the pytest configuration, which the tests need on 2.0. Take
   `-p no:warnings` out of it: kwik's plugin refuses to run with that, since it could not see a forgotten `await`.

4. **Go through the `edit` entries of the first report.** This shows each of them with its fix:

   ```bash
   grep -A1 '\[edit\]' convert.txt
   ```

   The report is in the order of the files, not of the work. Begin with what other entries wait for: context managers
   that make a session (`CV030`), and functions that return a function (`CV011`, a `review`, which `grep` leaves out).
   Then do the rest of the application, from the functions that are called to those that call them, then the calls that
   block the event loop (`CV070`, `CV071`), then the tests. There too, begin with what the others use: each
   `conftest.py` and the modules with helpers, which come after some of the tests in the report, and then the tests
   themselves. The line numbers are those before the conversion: look for the function that the entry names.

   Before all of these comes a module of the application with an engine and a `get_db` of its own, which other entries
   name as the source of a sync session. Make its session an async one, and go to step 5 right after it: that converts
   much of what gets the session, which you would correct by hand here.

   A test that fails may have only a `review`, as for a mock (`CV050`) or for an object that it reads after
   `session.expire_all()` (`CV037`). This shows them for the tests:

   ```bash
   grep -A1 '^tests/.*\[review\]' convert.txt
   ```

   A class that is found any other way than in a table has no entry when its `__init__` does not say that it gets a
   session: one that a function gives, as in `find(kind)(session).export()`, that a decorator registers, that a
   parameter has, or that `getattr(module, name)` or `__subclasses__()` finds. Annotate that parameter yourself, as in
   `db: AsyncSession`. Of a class in a table, as in `EXPORTERS[kind](session)`, the report says so, but not of one with
   a class method that gets the session, as in `EXPORTERS[kind].run(session)`.

   When you make a function `async def`, write the type of its session too, as in `db: AsyncSession`, which shows step 5
   what the function awaits. Await it wherever you see it called: step 5 names the calls that you missed.
   When you await what a table or a registry gives, every function in it has to be `async def`. A plain one raises
   `TypeError` when it is awaited there, and only has an entry when its code shows that it gives nothing to await.
   For a context manager that you made async, step 5 writes `async with` where the `with` has

   - a call of a function with `@asynccontextmanager`,
   - an object of a class with `__aenter__` and without `__enter__`, also one that a helper or an attribute gives, or
   - a variable that only ever gets one of these,

   and lists the code that cannot await. A `with` that gets such an object another way, as from a parameter, one of two
   values (`a() if x else b()`), or a helper that returns what a function with `@asynccontextmanager` gives, has a
   `CV022` in the report of step 5 where that step does not change it. No report lists some others, such as a `with` on
   an object of a class with a base from another package, or on what the state of the application gives
   (`request.app.state.scope()`). So search the project for the name of each context manager that you made async, and
   write `async with` wherever a plain `with` still enters it.

   A context manager that stays sync keeps its plain `with`, also when it gives an async session: `async with` raises
   for it. Where the tool cannot tell it from the session itself, as for a function under a decorator that it does not
   know, the `with` stays as well and has a `CV022` that is a `review`.

5. **Convert again,** into other files, since the first report is still needed.

   ```bash
   kwik-migrate convert . --diff-out second.diff > second.txt
   ```

   This changes only what is still written for 1.x: code that was merged meanwhile, and what waited for a correction,
   as a function with a `with` for a context manager that is async now. The second report names what is left to edit in
   the code of now, often with another code than in the first one: a call that nothing awaits is a `CV010` with "a
   coroutine already, and nothing in sight awaits it". It leads from each function that you corrected to those that call
   it. Where the tool cannot tell whether somebody did what the first report asked for, as in a lambda, or for a function
   that code out of sight gets, the entry is a `review` now (`CV010`, `CV011`). So go through this report as in step 4,
   with its `review` entries, commit, and convert again, until each entry that is left is right as it is. The conversion
   is not finished then: the tests of step 6 find what no report names.

   It does not say again

   - what the first report only asked to look at, such as a function that is given to code out of sight (`CV011`), and
     what may be right by now, such as a transaction that goes to such code before it is ended (`CV032`);
   - mocks and patches in the tests that the first report only asked to check (`CV050`), and other functions of a test
     that nothing awaits, which the test shows when it runs;
   - the calls of a function that you made `async def` and that uses neither a session nor kwik, when all of them only
     hand on or keep what they get: `return fetch(code)` in a function that nothing in sight calls or in a dependency,
     `self.text = fetch(code)`, `texts[code] = fetch(code)`, `log.info("%s", fetch(code))`, or a variable that gets
     another value too. Such code may be right, so look at these calls yourself;
   - where a function goes that the first conversion made a coroutine only because it called `asyncio.run`, and that
     uses neither a session nor kwik: nothing shows by then that it was a plain function, unless a call in sight drops
     what it gives, as `main()` under `if __name__ == "__main__":` does, or uses it as a plain value. A call there that
     hands it on, as `sys.exit(main())` or `print(main())` (`CV022`), a table that has it (`CV022`), and a property or an
     `__init__` that hands on or keeps what it gives (`CV030`), have their entry in the first report alone, unless the
     function is in `async_roots` by its own name;
   - that a coroutine is lost on a way that the tool cannot follow, such as a scheduler of another package
     (`scheduler.add_job(load)`), when the function is in `async_roots`, which says that what calls it awaits it. A
     registry of the application is followed, whether a decorator fills it or a call such as `bus.on("name", load)`: its
     entry stays until the code that calls its functions awaits them, and then those that call that code have one.

   No report names a mock that a test gives to a function which you made `async def` yourself. The test fails with a
   `TypeError` at the `await`: what the function awaits has to be an `AsyncMock`, as in
   `session.scalar = AsyncMock(return_value=3)`.

   It may ask one thing that the first report did not: a function that was `async def` in 1.x already, and that a
   library gets, as in `Scheduler(on_tick=count_books)`, has a `CV011` now, since the tool cannot tell it from those
   that it converted. When the library awaits it, there is nothing to do; with the function in `async_roots`, the entry
   is gone.

6. **Run the tests.** With the testing plugin of kwik 2.0 a coroutine that nobody awaits fails the test. It can be a
   later test than the one that lost it: look for what calls the function that the warning names, as `load` in
   `coroutine 'load' was never awaited`, and not for a fault in the test that failed. When a test
   fails, look for its `review` entries first, then at the others of the first report, and start the application, its
   tasks and its scripts once.

   A report without an `edit` is where the tests begin. It does not say that the application works.

   kwik 2.0 gives its types to type checkers, which kwik 1.x did not. In functions with annotations,
   `mypy --enable-error-code truthy-bool src` names the calls of kwik whose `await` is missing, also in code that no test
   runs, and in an `if`, where a coroutine is always true.

   Two errors do not name their cause. FastAPI raises a `ResponseValidationError` with `get_attribute_error` when the
   response model of a route reads what is not loaded, and gives the name of the field alone: look for it in the list of
   `prepare lazy-loads`, which also has the properties of a model that read a relationship. When `model_validate` does
   that in the code of the route, nothing is raised: the response has the status 400 and says "Invalid request".

   No report lists this one: an object that a test added and flushed comes back from `session.get` without a query, and
   so without its relationships, whatever their `lazy` says. The function of the application that reads them is right,
   and the test gives it an object that has them: `await session.refresh(shelf, ["books"])` before the call, or
   `session.expunge(shelf)`, after which the function loads it with a query.

   The new objects of the application have no relationships either. The report names a function that reads one of an
   object in a variable, and not of one that a dictionary or an attribute holds: after `self.shelf = Shelf()`,
   `session.add(self.shelf)` and a flush, `self.shelf.books` raises `MissingGreenlet`. Load it there, with
   `await session.refresh(self.shelf, ["books"])`.

   Nor does a report name what a function reads of an object that another one has expired. The usual case is an import
   that goes on after an error: `session.rollback()` in its `except` removes the values of every object that was loaded
   before, those of `context.user` too, and the next `crud.create(..., context=context)` raises `MissingGreenlet` where
   it reads `context.user.id`. Write `await session.refresh(context.user)` after the rollback.

   Nor what the code reads of an object that it takes out of a dictionary then: with
   `shelves = {shelf.name: shelf for shelf in ...}`, `shelves[name].id` raises after a rollback. Put the values there
   that the code needs, as in `{shelf.name: shelf.id for shelf in ...}`, or refresh each object after the rollback.

When the first conversion went wrong in many places, go back to the commit before it, correct the settings or the 1.x
code, and convert again. The page *Migrating to kwik 2.0* of the kwik handbook lists what changes for each public name.

## `prepare lazy-loads`

`kwik-migrate prepare lazy-loads PATH... [--root DIR] [--format text|json] [--recorded GLOB]` lists the relationships
and the deferred columns that load on first access, which fail with asynchronous sessions, and the model methods that
read them.
`--recorded GLOB` merges the loads the recorder plugin saw while the application's tests ran.

### Recorder

Install the recorder extra in the application's development dependencies. It needs SQLAlchemy 2.1:

```bash
uv add --dev "kwik-migrate[recorder] @ git+https://github.com/dmezzogori/kwik@v2.0.0#subdirectory=tools/kwik-migrate"
```

Run the application's tests with the plugin loaded, then merge the records:

```bash
uv run pytest -p kwik_migrate.recorder
uv run kwik-migrate prepare lazy-loads src --recorded ".kwik-migrate/lazy-loads.json*"
```

Options of the plugin:

- `--kwik-recorder-out PATH`: file the records are written to, relative to the directory pytest runs from (default
  `.kwik-migrate/lazy-loads.json`). Under pytest-xdist each worker writes `PATH.<workerid>`, so merge with a glob
  ending in `*`. Files of an earlier run are removed when the tests start. A run that executes no test
  (`--collect-only`, `--help`, `--fixtures`, `--markers`, `--setup-plan`) leaves them alone and writes nothing.
- `--kwik-recorder-identity-map`: after each Starlette `TestClient` request, record how many objects the test itself
  holds in its sessions (summarised as `LZ013`). Off by default.

Records hold absolute call sites; the merge renders them relative to `--root`, so they line up with the static
entries even when pytest's root directory is another one.

## `prepare query`

`kwik-migrate prepare query PATH... [--root DIR] [--dry-run] [--format text|json] [--diff-out FILE]
[--allow-query-hooks]` rewrites `session.query(...)` chains into `select(...)` statements where the translation can
be proven right, and reports the rest. **It writes the files in place** unless `--dry-run` is given. The report goes
to standard output; the diff goes to `--diff-out FILE` or standard error. The files are written last, all or none, as
by `convert`. A second run changes nothing.

Run the project's formatter and import sorter after a rewrite: translated lines can exceed the line length, and an
added `from sqlalchemy import …` line goes after the last import at the top of the file, unsorted.

Legacy `Query` hooks (`QY017`) do not apply to translated queries. Every file is scanned for them before anything is
written; when one is found, no file is written (as with `--dry-run`), the `QY017` entries are `edit` and standard
error says why. Move the hooks first, or pass `--allow-query-hooks` to write anyway (the entries are then `review`).

## `convert`

`kwik-migrate convert ROOT [--dry-run] [--format text|json] [--diff-out FILE] [--keep-sync X ...] [--async-root X ...]
[--store X ...] [--manifest-overlay PATH ...] [--runner MOD:ATTR] [--tests-path DIR]` makes the functions of a project
that reach kwik or a session `async def`, awaits their calls, and changes sessions, fixtures, tests and Celery tasks to
match. It rewrites only what it can prove right; the rest is in the report. **It writes the files in place** unless
`--dry-run` is given, so commit first. What to do before and after it is [above](#a-conversion-step-by-step).

A dependency or a route that gets the session of the request, a context or the auth session store becomes `async def`
also when it only hands it on, since an application does not start on kwik 2.0 with a plain one that gets it from kwik
directly. When other code of the project uses such a function too, a decorator that the tool does not know changes it, or
it works on a second database with a sync engine, it stays as it is, and has a `CV021` that is an `edit`. One that also
queries the session of the request, or calls the store, becomes `async def` all the same: put its work on the other
database in `run_blocking` yourself.

A function that becomes `async def` loses the thread that FastAPI gave it: a call in it that blocks then stops all
requests. The report names such calls of the libraries that the tool knows (`CV070`). Before the conversion, name others
that block, such as the client of a file storage, in `blocking_modules` of [the settings](#settings).

A project of 200 files takes about a minute, more on a busy machine, and nothing is printed before the end.

`ROOT` is the directory of the project, with its `pyproject.toml`, which may be empty. It has to be the directory that
Python imports the code from, or the one whose `src` is that: `backend`, and not the directory above it, for
`backend/app` or `backend/src/app` with `from app.books import count`. The tool does not follow an import that starts
from any other directory: what calls `count` gets no `await` then, and no entry. A line on standard error names the
directory to give.

The tool reads `ROOT/src` (all of `ROOT` without a `src` directory) and the tests, without the migrations of Alembic: a
directory `alembic`, or one below it, with an `env.py` or a directory `versions`. Another directory of that name is
read, such as `tests/alembic` with tests of the migrations. Functions with a parameter of the type
`sqlalchemy.Connection` stay as they are, without an entry.

A link to a file is followed: when it leads out of `ROOT`, that file is rewritten too, and a line on standard error names
it. A link to a directory is only followed for `src` and the directory of the tests. Any other is named in the line about
what is left out: calls of the code there are not awaited, and have no entry.

A file that cannot be parsed or rewritten has a `PARSE` entry and stays as it is, while the others are converted and
expect its functions to be converted too. The last lines on standard error name these files, and `not_converted` counts
them: correct them, restore the others, and convert the project again, or leave them out with `exclude`. In a file that
is written for a later Python than the one that the tool runs on, there is nothing to correct: its entry says so. Run the
tool on the Python of the project then, as with `UV_PYTHON=3.14 kwik-migrate convert .`.

When a part of the report fails, which is an error of the tool, the conversion goes on without its entries. The report
is not complete then, however short it is: a `REPORT` entry names the codes that it lacks, `failed_reports` is not 0,
and the last line on standard error says so. Look by hand for what these codes are about.

The files are written last, once the diff and the report are out. When one of them cannot be written, or was saved by
somebody else while the command ran, none is changed; the message names any file that could not get its old content
back. Ctrl-C changes none either, unless the files are being written: then the command writes them all, and says so.

### Settings

They are in the project's `pyproject.toml`, all of them optional. A list on the command line extends that of the file,
and a single value replaces it. A name has to be the place where something is defined, not one that a module imports it
under; one that the tool finds nowhere is told on standard error. For what is in `src`, both `app.tools` and
`src.app.tools` are right, whichever of them the imports of the project have; the report has that one.

```toml
[tool.kwik-migrate]
keep_sync = ["app.tools", "app.export:main"]  # --keep-sync: modules and module:function that stay synchronous
async_roots = ["app.handlers"]                # --async-root: what the event loop runs, where the tool cannot see it
stores = ["app.auth.Store"]                   # --store: classes that hold a session
runner = "app.jobs.runner:runner"             # --runner: the AsyncRunner for the Celery tasks
tests_path = "tests"                          # --tests-path: relative to ROOT
manifest_overlays = ["kwik-migrate.toml"]     # --manifest-overlay: more rows for the API table
exclude = ["src/app/generated/**"]            # more paths to leave out, relative to ROOT
blocking_modules = ["app_sdk.client"]         # more calls that block the event loop
```

A path in the file is relative to `ROOT`, and `--manifest-overlay` to the current directory. An overlay tells the tool
of names that its table of the kwik API lacks, such as functions of another package of yours that become coroutines too.
Each row needs all the keys:

```toml
[[symbol]]
name = "app_sdk.fetch"  # where it is defined
kind = "function"       # function, method, class, instance, attribute or module
fate = "coroutine"      # coroutine, unchanged, renamed, retyped or removed
aliases = []            # other paths it is imported from
instance_of = ""        # the class of an instance
bases = []              # the bases of a class
added_params = []       # parameters that a call has to give from now on
replacement = ""        # the new name, for renamed and removed
context_manager = false
blocking = false        # whether it blocks the event loop
note = ""
```

### Output

The report goes to standard output and the diff to `--diff-out FILE` or standard error. The text has the severity and
the suggested fix of each entry:

```text
src/app/jobs.py:21: CV022 [edit] `app.jobs.hourly` uses `AsyncSession.execute` without awaiting: in a function that stays sync
    fix: await it in the event loop, or add the function that calls it to `async_roots`
```

Entries are in the order of the files, but the `CV010` and `CV070` entries of the tests come last in the text.
`--format json` prints one object:

| Field | What it holds |
|-------|---------------|
| `entries` | one object for each entry, all of them in the order of the files |
| `entries[].code` | the code, one of those [below](#report-codes) |
| `entries[].path` | the file, relative to `ROOT`; absolute when it is outside, and `.` for the project in a `REPORT` |
| `entries[].line` | the line in the file as it was before the conversion, from 1 |
| `entries[].message` | what was found |
| `entries[].fix` | what to do about it, or null |
| `entries[].severity` | `edit`, `review` or `info` |
| `entries[].family` | `conversion` (the application), `prepare` (better solved before the move, with the `prepare` commands), `blocking` (calls that block the event loop) or `test`; null for `PARSE` and `REPORT` |
| `counts` | the number of entries of each code |
| `counts_by_severity` | the number of entries of each severity |
| `counts_by_family` | the same for each family, where `none` is for the entries without one |
| `counts_by_family_src` | the same without the tests |
| `summary` | the numbers of the run, each by its name: |
| `summary.functions_converted` | functions that became `async def`, those of the tests included |
| `summary.awaits_inserted_src` | `await`s written into the application |
| `summary.cv010` | `CV010` entries of the application |
| `summary.conversion_edit_src`, `summary.conversion_edit_tests` | `edit` entries of the family `conversion`: in the application, and in the tests, as for a call there that nothing awaits |
| `summary.prepare_edit`, `summary.blocking_edit`, `summary.test_edit` | `edit` entries of the three other families |
| `summary.review`, `summary.info` | entries of these severities |
| `summary.uncalled` | converted functions that nothing in the project calls or names, such as those that only a script outside it runs; they have no entry |
| `summary.not_converted` | files that were not converted: those with a `PARSE` |
| `summary.failed_reports` | parts of the report that are missing: the `REPORT` entries |

The `prepare` commands print `entries`, `counts` and `counts_by_severity` alone, and every `family` is null. The entries
about the recording as a whole (`LZ013`, `LZ014`) have the line 0.

Standard error ends with the numbers of `summary` in one line, with how many files of these directories the migrations of
Alembic and each pattern of `exclude` leave out, and which links are not followed, with the files outside `ROOT` that a
link leads to, with what to run next when files change, with the files that were not converted, and with a line when the
report is not complete:

```text
functions_converted=18 awaits_inserted_src=11 cv010=0 conversion_edit_src=9 conversion_edit_tests=2 prepare_edit=0
blocking_edit=0 test_edit=0 review=11 info=0 uncalled=0 not_converted=0 failed_reports=0
```

Nothing is left to edit when the five numbers with `edit` in their name and the last two are 0. The first three show how
much the tool resolved: few edits together with few conversions mean that it did little, not that little is left to do;
look at `async_roots` and `stores` then.

The exit status is 0 when the command ran, whatever it reports, and also when there was nothing to do; 2 for an error of
use, such as an invalid configuration, and when the report, the diff or a file cannot be written; 130 after Ctrl-C.

## Report codes

Severities: `edit` needs a change by hand, `review` needs a look, `info` needs nothing. For the `prepare` commands the
change comes before the move, for `convert` after the conversion and before the application runs on 2.0.

Of `convert`; each entry says what it found and, where it can, what to do about it:

<!-- code-table:start -->

| Code | Severity | Family | One entry | Meaning |
|------|----------|--------|-----------|---------|
| `CV001` | info | conversion | per function | sync dependency made `async def` (pure) |
| `CV010` | review | conversion | per call | unresolved receiver; method name of a converted function, or `.dependency` of what may be a `Depends(...)`; signature binds |
| `CV011` | review | conversion | per registration | route, dependency, callback, test or fixture the tool could not follow to its registration |
| `CV020` | edit | conversion | per function | reached from an async root and a keep-sync root; split by hand |
| `CV021` | review | conversion | per function | kept sync and uses `Session`; an edit when kwik gives it the one of the request, or the auth session store, since the application does not start then, and when code gives it an async one, or may do so, or needs one of it |
| `CV022` | edit | conversion | per calling function; per call for a guard | sync caller of a coroutine (`__main__` block, dispatch table, unrooted caller) |
| `CV023` | edit | conversion | per call | call misses a parameter added in 2.0 |
| `CV024` | edit | conversion | per block | `with Session(...)`/`sessionmaker()()` in converted code |
| `CV025` | edit | conversion | per call | `AsyncSession` method not in the manifest |
| `CV026` | edit | conversion | per method | override lacks a parameter added in 2.0 |
| `CV027` | edit | conversion | per function | makes a `Context` with a sync session, which it refuses |
| `CV028` | edit | conversion | per class | auth session store lacks a method that 2.0 requires |
| `CV029` | review | conversion | per class | CRUD class without `list_allowed_fields` |
| `CV030` | edit | conversion | per site | sync-only context reaches a coroutine |
| `CV031` | edit | conversion | per method | override of an external base reaches a coroutine |
| `CV032` | edit | conversion | per call | async context manager held in a variable |
| `CV033` | review | conversion | per branch | branch on converted code: `iscoroutinefunction`, or the class of a session |
| `CV034` | edit | conversion | per expression | generator expression that would await, consumed by a builtin |
| `CV035` | edit | conversion | per call | `object_session` / `inspect(obj).session` |
| `CV036` | review | conversion | per read | `app.state.SessionLocal` read |
| `CV037` | review | conversion | per read | attribute read after `flush()`/`expire()` |
| `CV038` | review | prepare | per access | relationship access without loader option, receiver class unproven |
| `CV039` | edit | prepare | per call | `.query(` on a session that became async |
| `CV040` | edit | conversion | per task | bound Celery task |
| `CV041` | edit | conversion | per task | task already uses `asyncio.run` |
| `CV042` | edit | conversion | per task | non-plain engine/session use in a task |
| `CV043` | edit | conversion | per runner, or per task without one | no runner configured, one whose settings cannot be read, or one with other settings than the tasks |
| `CV044` | edit | test | per test | test patches engine/session factories on a task module |
| `CV045` | edit | prepare | per access | relationship access without loader option, receiver class proven |
| `CV046` | review | conversion | per handler | `except IntegrityError` around a method of `crud_users` that raises `DuplicatedEntityError` for a taken email |
| `CV050` | review | test | per patch | patch target unresolvable or a string path |
| `CV051` | edit | test | per patch | `monkeypatch.setattr` of a coroutine with a lambda |
| `CV052` | edit | test | per call | `getfixturevalue` of a fixture that became async |
| `CV053` | review | test | per read | relationship/deferred read on a held object after a request |
| `CV054` | edit | test | per test | test of keep-sync code requests an async session |
| `CV055` | edit | test | per site | async session in the place of a sync one; `dependency_overrides[_get_session]` |
| `CV056` | review | test | per annotation | `httpx.Response` annotation on client results |
| `CV061` | edit | test | per site | hand-built `TestClient` not converted |
| `CV070` | edit | blocking | per call | blocking call reachable from async code |
| `CV071` | edit | blocking | per handler | event handler doing blocking I/O |
| `CV072` | edit | conversion | per call | hand-rolled after-commit listener; use `kwik.database.after_commit` |
| `CV073` | edit | blocking | per block | a lock of `threading` is held around an `await` |
| `CV074` | edit | blocking | per variable | a value per thread (`threading.local`) is used by a coroutine |
| `CV080` | edit | conversion | per import | import of a removed name |
| `CV081` | edit | test | per fixture | override of a retyped kwik fixture |
| `CV082` | review | test | per fixture | override of another kwik fixture |
| `CV083` | review | test | per function | gets kwik's `engine` alone, which no longer creates the tables |

<!-- code-table:end -->

Two codes of `convert` have no family, and are always an `edit`: `PARSE`, for a file that was not converted, and
`REPORT`, for a part of the report that failed. A `CV010` is an `edit` when the function is known to be a coroutine
already, unless code that the tool does not see may await it: in a lambda, in a function that is annotated to return an
`Awaitable` or a `Coroutine`, and as an argument of a call that is awaited.

Of the `prepare` commands:

| Code | Severity | Meaning |
|------|----------|---------|
| `PARSE` | review | a file that cannot be read or parsed, skipped; the run continues. `prepare lazy-loads` also reports a file whose module name is already taken by another file (`duplicate module name`), and skips it |
| `LZ001` | edit | relationship loaded lazily: the default `lazy="select"`, `lazy=True`, an unrecognised or non-literal `lazy` value, or options passed with `**` |
| `LZ002` | edit | relationship with `lazy="dynamic"` or `lazy="write_only"` (or annotated `DynamicMapped`/`WriteOnlyMapped`), unusable implicitly with asynchronous sessions |
| `LZ003` | review | a method of the model or of a subclass reads a lazy relationship or a deferred column through `self` |
| `LZ004` | review | deferred column: made with `deferred(...)`, or with `deferred=True` or `deferred_group=...`, also by a function of the project that returns it. It may stay deferred: what changes is each statement whose objects it is read from |
| `LZ010` | info | a listed lazy relationship the tests loaded lazily: count and first call site |
| `LZ011` | edit | a relationship the tests loaded lazily that is not in the static list, at its first call site |
| `LZ012` | review | a column attribute (expired or deferred) loaded from the database when read during the tests |
| `LZ013` | info | identity-map probe: classes and objects the tests held per request (median, p95) |
| `LZ014` | review | the recorder failed while recording; loads may be missing from the recording |
| `QY001` | info | chain translated |
| `QY010` | edit | query not terminated in the same expression (stored, passed, returned or extended) |
| `QY011` | edit | unsupported method or argument, slicing, a needed name bound to something else, a comment the translation would drop, or a translation that cannot be built |
| `QY012` | edit | cannot tell entities from columns in the query arguments |
| `QY013` | review | `.query(...)` on a receiver not recognised as a session |
| `QY014` | edit | `Query[...]` annotation |
| `QY016` | edit | `filter_by` after a join or on a query of several entities or columns |
| `QY017` | edit, or review with `--allow-query-hooks` | legacy `Query` hook: `before_compile*`, `after_bulk_update`/`after_bulk_delete` listeners, `query_cls=`, or `query_cls` set on `Session` or in a class body |

`LZ013` and `LZ014` describe the whole recording and are reported at `<recorded>:0`.

## Limits

- `CV046` is for an `except` that names `IntegrityError`, alone, in a tuple or through variables that assignments give
  such a tuple, also with `*` and `+`, when the body of its `try` calls the method itself. There is no entry for a `try`
  around a function of yours that calls the method, for `contextlib.suppress(IntegrityError)` and
  `pytest.raises(IntegrityError)`, for a handler of a wider class, such as `SQLAlchemyError`, or for errors that a call
  gives, as in `except errors_of(db):`. Look for these yourself.
- A guard that a function of yours makes, as `limit("user")` that returns `Depends(check)`, becomes a coroutine
  function. `convert` awaits the calls that your own code makes of it, as `limit("user").dependency(request, session)`,
  also when a variable, a parameter, an attribute or a property has the guard. It leaves the call as it is and reports
  it when another function may run there too, when the guard comes out of a list, a dictionary or a loop, and when
  `limit` gives `check` itself, as in `limit("user")(request, session)` (`CV022`); when the function of the guard goes
  to other code, as in `run_in_threadpool(limit("user").dependency, ...)` (`CV011`); and when nothing shows what `x` is
  in `x.dependency(...)`, where the arguments fit one of your dependencies (`CV010`). Until you add the `await`, such a
  guard refuses nothing. The same holds for what kwik gives: `has_permission("read").dependency(user)`, and the function
  in one of its annotated names, as in `current_user.__metadata__[0].dependency(...)`. Five of these take other
  arguments in 2.0, and a call without them has a `CV023` besides the `await`: those of `has_permission(...)`,
  `AuthSessions`, `current_token`, `current_user` and `resolved_user`. There is neither an `await` nor an entry where
  `dependency` is no attribute in the code, as in `vars(limit("user"))["dependency"](...)` and
  `attrgetter("dependency")(limit("user"))(...)`, nor where `limit` gives `check` itself and you hand that on, as in
  `register(limit("user"))`, also from a variable or a table: look for these yourself. Calls of such a `check`, as in
  `limit("user")(request, session)`, may share one `CV022`, which has the line of the first in the function. Correct all
  of them at once: a later run names those that are left, but not `functools.partial(limit("user"), request)(session)`.
- A dependency that you name yourself, as in `Depends(check)`, becomes a coroutine function too. There is no entry where
  your code hands `check` on by its name to code that is not followed, as in `register(check)`, `register({"a": check})`
  or `registry.check = check`, nor where it calls `check` through a decorator, as in `logged(check)(request, session)`.
  Look for these yourself: nothing awaits the coroutine there, unless the other code does.
- The static list does not see relationships declared with `backref=` (the reverse side), relationships declared
  under `@declared_attr` on mixins, assignments to several targets (`a = b = relationship(...)`), or a relationship that
  a statement after the class gives it (`Shelf.books = relationship(...)`). The recorder finds them only when the tests
  exercise them (`LZ011`). Neither does it see deferred columns that are made in the first three ways, in the type of an
  `Annotated`, by a method, or by a function that gives the column a name before it returns it. One that a statement
  after the class gives it is in the list when both are in one module, and `convert` has no entry for what reads it.
- CapWords names that are imported or not defined in the module are assumed to be mapped classes, unless `prepare query`
  also gets the file that defines the name and finds something else there, as an enum of models or `Title = Book.title`:
  those are undecidable (`QY012`), as `BOOKS = Table(...)` is. An imported name in capitals (`ISBN`) is a mapped class
  only when that file shows it: a class with a base, a metaclass or a decorator that may map it, or another name for one.
  So give the command all of `src`. An attribute of a mapped class (`Book.Id`, `Book.Shelf_ID`) is a column whatever
  its capitalisation; what a plain class assigns itself (`class Models: BOOK = Book`) is `QY012`. An attribute of a
  module is decided as an imported name is (`models.Book`, `models.ISBN`). A name counts as a module only when it is
  imported or not bound at all: a parameter (including `self` and `cls`), a loop target or a name assigned from
  anything but a class is not (`obj.Id`, `self.Model`, `Book = get_model(); Book.Id` are `QY012`).
- `--root` must be the import root of the application; otherwise the static names and the recorded classes do not
  match and every recorded relationship is reported as `LZ011`.
