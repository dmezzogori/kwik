# Kwik - Claude Code Context

## Project Overview

Kwik is a web framework for building modern, batteries-included, RESTful backends with Python 3.14+. It's based on FastAPI, async throughout, and delivers an opinionated, concise, business-oriented API.

**Key Technologies:**
- Python 3.14+
- FastAPI for web framework
- SQLAlchemy 2.1 for ORM, with asyncio sessions
- Pydantic for data validation
- PostgreSQL support

## Project Structure

```
src/kwik/
├── api/           # FastAPI routes and endpoints
├── auth/          # Auth sessions: record, store protocol, refresh and revocation
├── core/          # Enums and password policy
├── crud/          # Database operations (Create, Read, Update, Delete)
├── dependencies/  # Dependency injection and management
├── exceptions/    # Custom exceptions and error handling
├── models/        # SQLAlchemy models
├── schemas/       # Pydantic schemas for API validation
├── testing/       # Testing utilities and the pytest plugin
├── utils/         # Utility functions
├── applications/  # Application factory and runners (uvicorn, gunicorn)
├── bridge.py      # Async API for libraries that call back synchronously
├── concurrency.py # run_blocking: blocking calls in a worker thread; watch_loop: what blocks the event loop
├── database.py    # Engines, sessions and after_commit
├── logging.py     # Logging configuration, request ids, one log with the standard library
├── mail.py        # E-mail over SMTP
├── routers.py     # API route class definitions
├── runner.py      # AsyncRunner: tasks and scripts
├── security.py    # Security utilities and authentication
└── settings.py    # Application settings and configuration
```

`tools/kwik-migrate` has its own `pyproject.toml` and its own tests. It is not published: users run it from the repository at kwik's tag. A change of kwik's public API also needs a change of its table, `tools/kwik-migrate/src/kwik_migrate/data/kwik_3_0.toml`, which `tests/test_api_table.py` checks.

## Common Commands

### Development
```bash
# Install dependencies (using uv)
uv sync

# Run development server
kwik
```

### Testing

#### Local Testing Setup
```bash
# Run all tests in parallel with coverage (default behavior - fast!)
uv run pytest

# Run tests without parallel execution (for debugging)
uv run pytest -n 0

# Run tests with detailed coverage report  
uv run pytest --cov=src/kwik --cov-report=term-missing

# Run specific test file
uv run pytest tests/crud/test_crud_users.py

# Run specific test method
uv run pytest tests/crud/test_crud_users.py::TestUserCRUD::test_create_user

# Run all tests with the classes of an application for kwik's tables, as CI does after the plain ones
KWIK_TEST_MODELS=own uv run pytest

# Run the proxies of the handbook's page, which are left out by default (needs Docker)
uv run pytest -m proxies -n 0 --no-cov

# Disable coverage for even faster execution during development
uv run pytest --no-cov --disable-warnings --tb=short
```

#### Test Database
- **PostgreSQL Test Database**: Automatically managed by testcontainers
- **One server for all workers** (`kwik_shared_postgres`), with a database for each: `kwik_test_gw0` and so on, and `kwik_test` with `-n 0`. What a test creates on the server, as a role or a database, needs a name of its own
- **Credentials**: postgres/root (test-only, safe to use)
- **Container Management**: Automatic startup, readiness checks, and cleanup

- **Event Loop**: Every coroutine test and async fixture runs on one loop per test session; tests are `async def` without a marker
- **Isolation**: `session` and `client` share one connection that is rolled back after the test; `concurrent_client` works on a clone of the database with real commits

#### Test Structure
```
tests/
├── conftest.py    # The testing plugin and fixtures of this suite
├── app_models.py  # The classes for kwik's tables, from which every test imports User, Role, Permission and ApiKey
├── shared.py      # marker_name() and other helpers that tests import
├── support.py     # Helpers for applications and sessions in tests
├── api/           # Endpoints of the built-in routers
├── applications/  # Application factory, runners, time zone check
├── auth/          # Auth sessions and stores
├── crud/          # AutoCRUD and the CRUD classes of users, roles, permissions
├── dependencies/  # Sessions, commits, bearer and API key authentication, list queries
├── models/        # Models
├── own_models/    # Declaring classes for kwik's tables, and kwik with those of an application
├── proxies/       # The configurations of the handbook's proxy.md, with nginx, Caddy and Traefik in containers
├── security/      # Tokens and passwords
├── testing/       # The testing plugin, clients, scenarios and factories
├── utils/         # Utility functions
└── test_*.py      # Database, runner, bridge, concurrency, API table and the repository's scripts
```

#### Continuous Integration
- **GitHub Actions**: Automatically runs tests on every push and pull request
- **Test Workflow**: `.github/workflows/test.yml`
- **Database**: Uses testcontainers for automatic PostgreSQL management
- **Coverage**: Uploads coverage reports to Codecov
- **Linting**: Runs ruff checks and formatting validation

### Code Quality & Common Commands
```bash
# Run linter and formatter
uv run ruff check
uv run ruff format

# Fix auto-fixable issues
uv run ruff check --fix

# Find coroutines that are not awaited
uv run python scripts/check_coroutines.py src tests

# Apply unsafe fixes (use carefully)
uv run ruff check --fix --unsafe-fixes

# Update dependencies (after testing)
# Update pyproject.toml manually, then:
uv sync

# Run tests to check current status
uv run pytest
```

### Documentation

#### Local Development
```bash
# Start documentation website locally
cd docs
docker compose up

# Access at http://localhost:8000 using curl or playwright MCP
```

#### Documentation Hosting & Deployment
- **Technology**: MkDocs Material
- **Source files**: Located in `docs/handbook/` 
- **GitHub Pages**: Hosted at `https://davide.mezzogori.com/kwik/`
- **Auto-deployment**: GitHub Actions workflow `.github/workflows/mkdocs.yml`

#### Documentation Update Workflow
1. Make changes to documentation files in `docs/handbook/`
2. Commit and push to feature branch
3. Merge or push changes to `main` branch (required for deployment)
4. GitHub Actions automatically builds and deploys to `gh-pages` branch
5. Documentation updates live at `https://davide.mezzogori.com/kwik/`

**Note**: Documentation only rebuilds when changes reach the `main` branch, not from feature branches. Manual deployment possible via GitHub Actions `workflow_dispatch`.

## Code Style Guidelines

- **Line length**: 120 characters
- **Python version**: 3.14+
- **Indentation**: 4 spaces
- **Linting**: Ruff with "ALL" rules enabled
- **Type hints**: Use type annotations throughout

## Database

- **ORM**: SQLAlchemy 2.1, `AsyncSession` (`KwikAsyncSession`)
- **Database**: PostgreSQL (via psycopg 3)
- **Loading**: Nothing is loaded on access; name relationships in `select_options` or a loader option
- **Timestamps**: Naive UTC; the database time zone is assumed to be UTC

## API Patterns

- Follow FastAPI conventions for route definitions
- Endpoints, dependencies and CRUD methods are `async def`; await every call that reaches the database
- No blocking call on the event loop: use `kwik.concurrency.run_blocking`
- Use Pydantic v2 schemas for request/response validation
- Implement CRUD operations in `crud/` directory
- Database models in `models/`
- API schemas in `schemas/`

## Development Workflow

1. **Setup**: Install dependencies with `uv sync`
2. **Development**: Run `kwik` for a server with kwik's own routes
3. **Git Workflow**: Use feature branches (`feature/your-feature-name`)
4. **Before starting work**: Run `uv run pytest` to have a reference for existing tests results and coverage
5. **After changes**: Run `uv run pytest` to ensure tests pass
6. **Linting**: Run `uv run ruff check` and fix issues
7. **Format**: Run `uv run ruff format` to apply code style

## Release Workflow

Kwik releases through GitHub Actions and PyPI trusted publishing: pushing a `vX.Y.Z` tag publishes the package.

### Release Preparation
1. **Bump the version** in `pyproject.toml` to the release version (tag `v1.16.0` means `version = "1.16.0"`), then run `uv lock` so the lock file records it.
2. **Update `CHANGELOG.md`**: move the [Unreleased] content into a new `## [X.Y.Z] - YYYY-MM-DD` section, and document breaking changes with migration steps.
3. **Validate**:
   ```bash
   uv run pytest
   uv run ruff check
   uv run ruff format --check
   uv run pre-commit run --all-files
   ```
4. **Commit** the preparation (commits are signed by the host's git config):
   ```bash
   git add pyproject.toml uv.lock CHANGELOG.md
   git commit -m "docs: prepare vX.Y.Z release"
   ```

### Release Execution
1. **Open a pull request** from the feature branch:
   ```bash
   git push -u origin feature/your-feature-name
   gh pr create --title "Release vX.Y.Z" --body-file <notes>
   ```
   Wait for CI to pass (`gh pr checks <number>`).

2. **Merge by fast-forwarding `main`**, which keeps the signed commits:
   ```bash
   git checkout main
   git pull --ff-only origin main
   git merge --ff-only origin/feature/your-feature-name
   git push origin main
   ```
   GitHub marks the pull request as merged. Do not use `gh pr merge`: GitHub cannot sign the rebased commits.
   The `main` ruleset requires changes to come through a pull request. A commit that is in no pull request is rejected on push, even a one-line fix after the merge, so open a pull request for it first.

3. **Tag and push** a signed, annotated tag (earlier releases use this form). When the handbook names the new tag, as in the command for `kwik-migrate`, do it directly after pushing `main`: that publishes the handbook, and the command fails until the tag is there.
   ```bash
   git tag -s vX.Y.Z -m "kwik X.Y.Z"
   git push origin vX.Y.Z
   ```

4. **Publishing** is automatic: `.github/workflows/publish.yml` runs on the tag push, re-runs tests, lint and format checks, builds the package and publishes it to PyPI with trusted publishing. The workflow stops if the tag and the version in `pyproject.toml` differ. Watch it with `gh run list --workflow publish.yml`.

### Post-Release
- Confirm the version on PyPI: https://pypi.org/project/kwik/
- Note follow-up work for applications that pin an exact kwik version.

## Repository Context

- **Status**: Stable, active development
- **License**: MIT
- **Documentation**: https://davide.mezzogori.com/kwik/
- **Repository**: https://github.com/dmezzogori/kwik

## Notes for Claude Code

- This is a Python web framework project using FastAPI
- Focus on maintaining consistency with existing patterns
- Database operations should use the established CRUD patterns
- All new endpoints should include proper Pydantic schemas
- Follow the existing project structure when adding new features
- Always run tests to validate changes and that everything works correctly
- Run linting and formatting checks
- Run tests and linting and formatting until everything is green
- You cannot skip any of the steps related to running tests and linting and formatting
- You cannot commit if there are any linting or formatting errors, there are pre-commit hooks in place to enforce this.

## Testing Recommendations

- Remember that in pytest you must not use magic numbers or magic constants. this will trigger "ruff check". avoid the use of magic numbers/constants in tests.
