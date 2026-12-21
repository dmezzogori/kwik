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

## Recorder

`prepare lazy-loads` can merge lazy loads recorded while an application's own test suite runs. Install the recorder
extra in the application's development dependencies:

```bash
uv add --dev "kwik-migrate[recorder]"
```

Run the application's tests with the plugin loaded, then merge the records:

```bash
uv run pytest -p kwik_migrate.recorder --kwik-recorder-out recorded.json
uv run kwik-migrate prepare lazy-loads src --recorded "recorded.json*"
```

If the application sets a dependency cooldown with `exclude-newer`, exempt the package so a fresh release can be
installed, in the application's `pyproject.toml`:

```toml
[tool.uv]
exclude-newer-package = { kwik-migrate = false }
```

Subcommand groups:

- `prepare`: read-only analysis of a 1.x project that reports what needs attention before the move.
- `convert`: rewrites a project to the 2.0 API.

Every subcommand takes `--root DIR`. By default the root is the nearest directory at or above the first `PATH`
that contains a `pyproject.toml`, otherwise the first `PATH`.

## `prepare query`

`kwik-migrate prepare query PATH... [--root DIR] [--dry-run] [--format text|json] [--diff-out FILE]` rewrites
`session.query(...)` chains into `select(...)` statements where the translation can be proven right, and reports
the rest. The report goes to standard output; the diff goes to `--diff-out FILE` or standard error. A second run
changes nothing.

| Code | Severity | Meaning |
|------|----------|---------|
| `QY001` | info | chain translated |
| `QY010` | edit | query not terminated in the same expression |
| `QY011` | edit | unsupported method or argument, a needed name bound to something else, or a comment the translation would drop |
| `QY012` | edit | cannot tell entities from columns in the query arguments |
| `QY013` | review | `.query(...)` on a receiver not recognised as a session |
| `QY014` | edit | `Query[...]` annotation |
| `QY016` | edit | `filter_by` after a join or on a query of several entities or columns |
| `QY017` | review | legacy `Query` hook (`before_compile*`, `after_bulk_update`/`after_bulk_delete` listeners, `query_cls=`): translated queries no longer pass through it |
