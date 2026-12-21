# kwik-migrate

Helps applications move from kwik 1.x (synchronous SQLAlchemy) to kwik 2.0 (asynchronous).

The tool has no dependency on kwik and runs against a kwik 1.x project.

```bash
uv run --project tools/kwik-migrate kwik-migrate --help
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
