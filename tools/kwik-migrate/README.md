# kwik-migrate

Helps applications move from kwik 1.x (synchronous SQLAlchemy) to kwik 2.0 (asynchronous).

The tool has no dependency on kwik and runs against a kwik 1.x project.

From a checkout of the kwik repository:

```bash
uv run --project tools/kwik-migrate kwik-migrate --help
```

Released versions run without a checkout:

```bash
uvx kwik-migrate --help
```

## Commands

- `prepare`: work on a 1.x project before the move.
  - `prepare lazy-loads` is read-only: it reports the relationships that load lazily and the code that reads them.
  - `prepare query` **rewrites files in place** unless `--dry-run` is given.
- `convert`: rewrites a project to the 2.0 API. Not yet available: this version has no `convert` subcommands.

Every subcommand takes `--root DIR`. By default the root is the nearest directory at or above the first `PATH`
that contains a `pyproject.toml`, otherwise the first `PATH`. Reports give paths relative to the root, posix-style;
paths outside it stay absolute. The root must be the import root of the application (the directory holding the
`src/` layout or the top-level package): module names, and so the match between static names and recorded classes,
are computed from it.

## `prepare lazy-loads`

`kwik-migrate prepare lazy-loads PATH... [--root DIR] [--format text|json] [--recorded GLOB]` lists the relationships
that load on first access, which fail with asynchronous sessions, and the model methods that read them.
`--recorded GLOB` merges the loads the recorder plugin saw while the application's tests ran.

### Recorder

Install the recorder extra in the application's development dependencies. It needs SQLAlchemy 2.1:

```bash
uv add --dev "kwik-migrate[recorder]"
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

If the application sets a dependency cooldown with `exclude-newer`, exempt the package so a fresh release can be
installed, in the application's `pyproject.toml`:

```toml
[tool.uv]
exclude-newer-package = { kwik-migrate = false }
```

## `prepare query`

`kwik-migrate prepare query PATH... [--root DIR] [--dry-run] [--format text|json] [--diff-out FILE]
[--allow-query-hooks]` rewrites `session.query(...)` chains into `select(...)` statements where the translation can
be proven right, and reports the rest. **It writes the files in place** unless `--dry-run` is given. The report goes
to standard output; the diff goes to `--diff-out FILE` or standard error. A second run changes nothing.

Run the project's formatter and import sorter after a rewrite: translated lines can exceed the line length, and an
added `from sqlalchemy import …` line goes after the last import at the top of the file, unsorted.

Legacy `Query` hooks (`QY017`) do not apply to translated queries. Every file is scanned for them before anything is
written; when one is found, no file is written (as with `--dry-run`), the `QY017` entries are `edit` and standard
error says why. Move the hooks first, or pass `--allow-query-hooks` to write anyway (the entries are then `review`).

## Report codes

Severities: `edit` needs a change before the move, `review` needs a look, `info` needs nothing.

| Code | Severity | Meaning |
|------|----------|---------|
| `PARSE` | review | a file that cannot be read or parsed, skipped; the run continues. `prepare lazy-loads` also reports a file whose module name is already taken by another file (`duplicate module name`), and skips it |
| `LZ001` | edit | relationship loaded lazily: the default `lazy="select"`, `lazy=True`, an unrecognised or non-literal `lazy` value, or options passed with `**` |
| `LZ002` | edit | relationship with `lazy="dynamic"` or `lazy="write_only"` (or annotated `DynamicMapped`/`WriteOnlyMapped`), unusable implicitly with asynchronous sessions |
| `LZ003` | review | a method of the model or of a subclass reads a lazy relationship through `self` |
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

- The static list does not see relationships declared with `backref=` (the reverse side), relationships declared
  under `@declared_attr` on mixins, or assignments to several targets (`a = b = relationship(...)`). The recorder
  finds them only when the tests exercise them (`LZ011`).
- CapWords names that are imported or not defined in the module are assumed to be mapped classes; CONSTANT_STYLE names
  are undecidable (`QY012`). An attribute of a mapped class (`Book.Id`, `Book.Shelf_ID`) is a column whatever its
  capitalisation; a CapWords attribute of a module (`models.Book`) is a mapped class, any other attribute of a
  module (`models.BOOKS`) is undecidable. A name counts as a module only when it is imported or not bound at all:
  a parameter (including `self` and `cls`), a loop target or a name assigned from anything but a class is not
  (`obj.Id`, `self.Model`, `Book = get_model(); Book.Id` are `QY012`).
- `--root` must be the import root of the application; otherwise the static names and the recorded classes do not
  match and every recorded relationship is reported as `LZ011`.
