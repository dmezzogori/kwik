# Kwik

<div align="center">
<img src="https://raw.githubusercontent.com/dmezzogori/kwik/main/docs/handbook/docs/img/logo.png" alt="Kwik Logo" width="400">
</div>

> **Production Ready**
> 
> Kwik is ready for production use. The internal APIs, data structures, and framework interfaces are now stable. While not guaranteed, we strive to maintain backward compatibility following semantic versioning principles.
>
> To move an application from kwik 1.x, read [Migrating to kwik 2.0](https://davide.mezzogori.com/kwik/migration-2.0/).
 
---

**Documentation**: https://davide.mezzogori.com/kwik/


[![codecov](https://codecov.io/github/dmezzogori/kwik/branch/main/graph/badge.svg?token=7WBOPGCSWS)](https://codecov.io/github/dmezzogori/kwik)
---

Fast, batteries-included, business-oriented, opinionated REST APIs framework

Kwik is async throughout: endpoints, dependencies and CRUD operations are coroutines on SQLAlchemy's `AsyncSession`, over PostgreSQL with psycopg 3. The [handbook](https://davide.mezzogori.com/kwik/) starts with a complete example.


## Acknowledgments

Python 3.12+

Kwik stands on the shoulder of a couple of giants:

* [FastAPI](https://fastapi.tiangolo.com/): for the underlying REST API server.
* [Pydantic](https://docs.pydantic.dev/): for the data validation and serialization.
* [SQLAlchemy](https://www.sqlalchemy.org/): for the ORM part.

## Installation

```console
$ pip install kwik
```

or

```console
$ uv add kwik
```

It will install Kwik and all its dependencies.

The test client, the fixtures and the other tools of `kwik.testing` need pytest, Testcontainers and more, which the extra `testing` installs. Add it to the development dependencies of your application:

```console
$ uv add --dev "kwik[testing]"
```

or, with pip, `pip install "kwik[testing]"`.

## Development

### Setup

```bash
# Clone the repository
git clone https://github.com/dmezzogori/kwik.git
cd kwik

# Install dependencies using uv
uv sync

# Start the development server with kwik's own routes
uv run kwik
```

### Testing

```bash
# Run all tests in parallel with coverage (testcontainers automatically manages PostgreSQL)
uv run pytest

# Run specific test file
uv run pytest tests/crud/test_crud_users.py

# Run without parallel execution (for debugging)
uv run pytest -n 0
```

**Note**: Tests use testcontainers to automatically manage the PostgreSQL database. No manual database setup required (just docker).

### Code Quality

```bash
# Run linter and formatter
uv run ruff check
uv run ruff format

# Find coroutines that are not awaited
uv run python scripts/check_coroutines.py
```

### Documentation

```bash
# Start documentation website locally
cd docs
docker compose up

# Access at http://localhost:8000
```

### Listing queries (DX)

- Unified dependency `kwik.dependencies.ListQuery` combines pagination, sorting, and filtering for list endpoints.
- Query params supported:
  - `skip` and `limit` for pagination (stable default ordering by primary key when no sort is provided)
  - `sorting` as comma-separated fields with optional direction, e.g. `?sorting=name:asc,id:desc`
  - `filter_key` and `value` for simple equality filters, e.g. `?filter_key=is_active&value=true`
- Example endpoint:

  ```python
  @router.get("/", response_model=Paginated[UserProfile])
  async def list_users(q: ListQuery, context: UserContext) -> Paginated[UserProfile]:
      total, data = await crud_users.get_multi(context=context, **q)
      return {"total": total, "data": data}
  ```

- Filter/sort fields that `list_allowed_fields` of the CRUD class does not name return HTTP 400 with a clear message.

### Contributing

1. Create a feature branch (`git checkout -b feature/your-feature-name`)
2. Make your changes following the existing code style
3. Add tests for new functionality
4. Run tests and ensure they pass
5. Run linting and fix any issues
6. Commit your changes (`git commit -am '<Your commit message>'`)
7. Push to the branch (`git push origin feature/your-feature-name`)
8. Create a Pull Request

## License

This project is licensed under the terms of the MIT license.
