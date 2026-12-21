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
