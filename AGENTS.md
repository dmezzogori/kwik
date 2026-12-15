# Kwik - Claude Code Context

## Project Overview

Kwik is a web framework for building modern, batteries-included, RESTful backends with Python 3.12+. It's based on FastAPI and delivers an opinionated, concise, business-oriented API.

**Key Technologies:**
- Python 3.12+
- FastAPI for web framework
- SQLAlchemy 2.1 for ORM
- Pydantic for data validation
- PostgreSQL support

## Project Structure

```
src/kwik/
├── api/           # FastAPI routes and endpoints
├── core/          # Configuration and security
├── crud/          # Database operations (Create, Read, Update, Delete)
├── dependencies/  # Dependency injection and management
├── exceptions/    # Custom exceptions and error handling
├── models/        # SQLAlchemy models
├── schemas/       # Pydantic schemas for API validation
├── testing/       # Testing utilities and fixtures
├── utils/         # Utility functions
├── applications/  # Application runners (uvicorn, gunicorn)
├── database.py    # Database connection and session management
├── logging.py     # Logging configuration
├── routers.py     # API route class definitions
├── security.py    # Security utilities and authentication
└── settings.py    # Application settings and configuration
```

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

# Disable coverage for even faster execution during development
uv run pytest --disable-warnings --tb=short
```

#### Test Database
- **PostgreSQL Test Database**: Automatically managed by testcontainers
- **Database Name**: kwik_test
- **Credentials**: postgres/root (test-only, safe to use)
- **Container Management**: Automatic startup, readiness checks, and cleanup

#### Test Structure
```
tests/
├── conftest.py                          # Pytest configuration and fixtures
├── api/                                 # API endpoint tests
│   ├── conftest.py                      # API-specific fixtures
│   ├── test_login_router.py            # Authentication endpoint tests
│   ├── test_permissions_router.py      # Permissions API tests
│   ├── test_roles_router.py            # Roles API tests
│   └── test_users_router.py            # Users API tests
├── applications/                        # Application runner tests
│   └── test_kwik.py                     # Main application tests
├── crud/                                # CRUD operation tests
│   ├── test_autocrud_validation.py     # AutoCRUD validation tests
│   ├── test_crud_permissions.py        # Permission CRUD tests
│   ├── test_crud_roles.py              # Role CRUD tests
│   └── test_crud_users.py              # User CRUD tests
├── dependencies/                        # Dependency injection tests
│   ├── test_filter_query.py            # Filter query dependency tests
│   ├── test_session.py                 # Database session dependency tests
│   └── test_sorting_query.py           # Sorting query dependency tests
├── security/                            # Security module tests
│   └── test_security.py                # Security utilities tests
├── testing/                             # Testing framework tests
│   ├── conftest.py                      # Testing-specific fixtures
│   ├── test_client_auth.py             # Test client authentication tests
│   ├── test_client.py                  # Test client tests
│   ├── test_factories.py               # Test factory tests
│   └── test_scenario.py                # Test scenario tests
└── utils/                               # Test utilities
    ├── helpers.py                       # Helper functions for tests
    └── test_files.py                    # File utility tests
```

#### Continuous Integration
- **GitHub Actions**: Automatically runs tests on PRs and pushes to main/develop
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
- **Python version**: 3.12+
- **Indentation**: 4 spaces
- **Linting**: Ruff with "ALL" rules enabled
- **Type hints**: Use type annotations throughout

## Database

- **ORM**: SQLAlchemy 2.1
- **Database**: PostgreSQL (via psycopg 3, synchronous sessions)
- **Migrations**: Alembic
- **Connection**: Async connection pooling

## API Patterns

- Follow FastAPI conventions for route definitions
- Use Pydantic v2 schemas for request/response validation
- Implement CRUD operations in `crud/` directory
- Database models in `models/`
- API schemas in `schemas/`

## Development Workflow

1. **Setup**: Install dependencies with `uv sync`
2. **Development**: Run `kwik` for hot-reload server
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

3. **Tag and push** a signed, annotated tag (earlier releases use this form):
   ```bash
   git tag -s vX.Y.Z -m "kwik X.Y.Z"
   git push origin vX.Y.Z
   ```

4. **Publishing** is automatic: `.github/workflows/publish.yml` runs on the tag push, re-runs tests, lint and format checks, builds the package and publishes it to PyPI with trusted publishing. Watch it with `gh run list --workflow publish.yml`.

### Post-Release
- Confirm the version on PyPI: https://pypi.org/project/kwik/
- Note follow-up work for dependent projects (Teban pins an exact kwik version and upgrades separately).

## Repository Context

- **Status**: Pre-release, active development
- **License**: MIT
- **Documentation**: https://davide.mezzogori.com/kwik/
- **Repository**: https://github.com/dmezzogori/kwik

## Notes for Claude Code

- This is a Python web framework project using FastAPI
- Focus on maintaining consistency with existing patterns
- Pay attention to async/await patterns throughout the codebase
- Database operations should use the established CRUD patterns
- All new endpoints should include proper Pydantic schemas
- Follow the existing project structure when adding new features
- Always run tests to validate changes and that everything works correctly
- Run linting and formatting checks
- Run tests and linting and formatting until everything is green
- You cannot skip any of the steps related to running tests and linting and formatting
- You cannot commit if there are any linting or formatting errors, there are pre-commit hooks in place to enforce this.

## Remaining Planned Migrations

### Critical Dependencies
- **Alembic**: Currently v1.8.1, update to latest stable planned

## Testing Recommendations

- Remember that in pytest you must not use magic numbers or magic constants. this will trigger "ruff check". avoid the use of magic numbers/constants in tests.
