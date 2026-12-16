# kwik.testing speed and isolation (kwik#46) — design

Date: 2026-12-16. Source: [kwik#46](https://github.com/dmezzogori/kwik/issues/46) (zbolo-wd, items K1–K6), measured on kwik `ee28ac2`; re-checked on `main` `6fc276d` (1.17.0), where every item still applies.

## Intent

Teban (kheperer-labs/teban) has built, inside its own `backend/tests/`, test infrastructure that kwik should own: a bcrypt memo, a rolled-back session, a per-worker test client, and one shared Postgres server per run. This work moves it into `kwik.testing` so that:

1. kwik's own suite gets faster (655+ tests, 73 s in the issue's profile; bcrypt is 60% of test time, container start-up 54% of setup);
2. Teban deletes its copies and uses the kwik fixtures;
3. a new kwik project gets fast, isolated tests by enabling the plugin, without writing the fixtures itself.

It is the first of several Teban developments Davide wants to port back into kwik, so the shape it sets (Teban's proven code, generalised behind kwik fixtures and hooks) is meant to be reused.

## Goals

- Port K1, K3, K4, K5, K6 in kwik 1.18.0, and K2 in kwik 1.19.0.
- Each release lets Teban delete specific files or fixtures (listed per item below) without losing behaviour Teban relies on.
- kwik's own conftests stop re-implementing what the plugin ships (`tests/api/conftest.py::_rolled_back_client`, the four overrides in `tests/auth/conftest.py`).

## Non-goals

- Teban's domain-specific test helpers (scenario snapshots, access-profile users, notification/Celery guards, upload directory redirection). They stay in Teban.
- A separate `pytest-kwik` package. `kwik.testing` already ships with kwik and its test dependencies.
- Changing production password hashing cost or policy.

## Anti-goals

- A kwik fixture that Teban cannot adopt and so has to keep its own copy (for example a bcrypt speed-up that only works by lowering the cost; see K1).
- Tests that pass with the memo or the rolled-back session but hide a real bug: the `real_bcrypt` opt-out and genuine commit semantics inside the SAVEPOINT must keep working.
- Any change that makes production code slower or less safe to speed up tests.

## Constraints

- Teban is the only consumer of `kwik.testing`, so defaults may change in a MINOR release with migration notes in `CHANGELOG.md`, as 1.16.0 and 1.17.0 did. Teban pins an exact kwik version (currently 1.16.0) and upgrades separately.
- Teban's `verify_login_password` (`backend/src/teban/api/auth.py:333`) only checks a hash already at the expected cost (12) and treats any other cost as a failed login. A lower test cost would break Teban's login tests, so the default memo must keep the real cost.
- kwik's 1.17 login-timing protection (`burn_password_check`) and its timing test need real bcrypt.
- Python 3.12+, ruff "ALL", no magic numbers in tests, pre-commit clean, conventional signed commits.
- kwik's suite runs with `-n auto` (pytest-xdist is a dev dependency of kwik and of Teban). The fixtures must also work without xdist.

## Approaches

| | Approach | Trade-off |
|---|---|---|
| A | Everything in 1.18.0 | One migration for Teban, but the shared-Postgres work (controller hooks, template cloning, schema hook) is larger and riskier than the rest and would hold the simple items back. |
| **B (chosen)** | **1.18.0: K5, K1, K4, K3, K6. 1.19.0: K2.** | Two Teban adoptions, but each release is small enough to verify against Teban's full suite, and a shared-Postgres problem cannot delay the fixture work. |
| C | Separate `pytest-kwik` package | Dropped: extra release pipeline for no gain, since `kwik.testing` already ships with kwik. |

For K2, Teban's design (the xdist controller starts the server in `pytest_configure_node` and hands each worker its database through `workerinput`) is kept over the file-lock pattern from the pytest-xdist docs: it is proven in Teban and the controller stops the container deterministically.

Davide picked B on 2026-12-16.

## Release 1.18.0: the fixtures

### K5. Lazy settings dump on lifespan start

`applications/kwik.py` builds `f"... {pformat(redacted_settings_dump(settings))}"` on every lifespan start, even with DEBUG off. Guard it with a level check on `kwik.logging.logger` (or use its lazy formatting) so the dump is built only when it will be logged. Behaviour with DEBUG on is unchanged. `create_engine` per lifespan (11% of Teban's client setup) goes away for tests through the per-worker client below; production keeps one engine per lifespan.

### K1. bcrypt memo with a `real_bcrypt` opt-out

Port Teban's `_bcrypt_memo` and `_bcrypt_memo_scope` (`backend/tests/conftest.py`, around line 823) into the plugin:

- Session-scoped autouse fixture that replaces `bcrypt.gensalt`, `bcrypt.hashpw` and `bcrypt.checkpw` with memoizing wrappers and restores them at teardown. `gensalt` returns one fixed salt per `(rounds, prefix)`, so equal passwords hash to equal values and repeats come from memory. Every value is a real bcrypt result at the requested cost.
- Function-scoped autouse fixture that switches the memo off for tests marked `@pytest.mark.real_bcrypt`.
- The plugin registers the `real_bcrypt` marker itself (`config.addinivalue_line("markers", ...)` in `pytest_configure`), so consumers need no ini entry.
- kwik's `burn_password_check` caches `_dummy_password_hash` in a module global. Tests marked `real_bcrypt` must still exercise real timing; the builder checks whether that global needs resetting between memo and real modes.
- Mark kwik's own tests that measure timing or hash policy with `real_bcrypt`.

Not in this work (my call): a lower-cost hashing option. Its only motivating case, Teban's demo loads with random passwords, cannot use it because Teban's cost check rejects non-12 hashes. Revisit if a project needs it.

Teban then deletes: `_BCRYPT_*` globals, `_bcrypt_memo`, `_bcrypt_memo_scope`, and its `real_bcrypt` marker line in `pyproject.toml` (the plugin registers it).

### K4. Rolled-back `session` and a per-worker `client`

**`session`.** Replace the current fixture (a plain session rolled back by `session_scope`, which lets a test's `commit()` persist in the worker database) with Teban's pattern (`backend/tests/conftest.py`, `session` fixture): a dedicated connection holds an outer transaction the session does not own, and the session runs inside a SAVEPOINT that an `after_transaction_end` listener restarts. A `session.commit()` in a test or in application code only releases the SAVEPOINT; teardown rolls back the outer transaction. Teban's scenario-snapshot listener stays in Teban (it can add its own listener on top of the kwik fixture).

**`kwik_app`.** New session-scoped fixture returning the `Kwik` application under test. Default (my call): the session-aware app, `Kwik(settings=settings, api_router=kwik.api.api.api_router, auth_session_store=auth_store)`, with a shipped session-scoped `auth_store` fixture returning an `InMemoryAuthSessionStore`; this matches kwik's current `tests/api/conftest.py::kwik_app`. The store-less `legacy_kwik_app`/`legacy_client` stay in kwik's own conftest. Projects override `kwik_app` with their application (Teban's `teban_app`) and `auth_store` with their store.

The per-worker client machinery is a public helper parameterised by the app (my call), so kwik's conftest can build `legacy_client` from it and projects can build extra clients.

**`client`.** Port Teban's two-level client (`backend/tests/api/conftest.py`, `_worker_test_client` and `client`):

- A session-scoped `TestClient(app)` entered once per worker, so the lifespan runs once.
- A function-scoped `client` that overrides `_get_session` to yield the test's `session`, and at teardown restores the client configuration (base URL, headers, cookies, auth, params, event hooks, redirects, timeout), `app.state`, `dependency_overrides` and the middleware stack to their baselines.
- Teban's thread-leak assertions come along, with the thread-name allowlist made a module constant (Teban's `cimd-dns_` prefix is Teban-specific; the builder decides whether the allowlist is configurable or Teban keeps that check).

Because the API request and the test share one `session`, a write through the API is visible to the test's assertions without a commit, and both are discarded at teardown. The override yields the test session as Teban's does, so production's per-request rollback on error is not reproduced: writes flushed by an endpoint before it raises stay visible to the test. This matches kwik's current `_rolled_back_client` and Teban (my call to keep it; a per-request nested SAVEPOINT is a possible follow-up).

kwik's `tests/api/conftest.py` then uses the shipped `client` (with its `auth_store` and `legacy_kwik_app` variants built on the same helper). Teban deletes its `session`, `_worker_test_client`, `client` and their helpers, keeping its `teban_app` as the `kwik_app` override.

### K3. No autouse database fixtures

`engine`, `admin_user` and `regular_user` lose `autouse=True`. Pure unit tests then start no container and hash nothing. Consequences, documented as migration steps:

- A test that relied on the seeded admin or regular user without requesting the fixture must request it (`admin_user`, `regular_user`), or request `client`, which depends on `admin_user` so API tests that log in as `FIRST_SUPERUSER` keep working.
- `engine` becomes a dependency of `session`, which it already is.
- kwik's `tests/auth/conftest.py` drops its `engine`, `admin_user` and `regular_user` overrides and keeps its `settings` override, because the plugin's `settings` depends on `postgres` (my call; decoupling `settings` from the container is a possible follow-up).

The builder confirms the full kwik suite and Teban's suite pass after the change, and checks Teban's own autouse fixtures that request `engine` or `session` (they will keep starting the database for every Teban test, which is expected there).

### K6. Bulk permission insert for `admin_user`

`admin_user` creates and assigns each `Permissions` member one at a time (33.5 statements per worker). Insert the permissions and role links in bulk. Teban overrides `admin_user`, so this only speeds kwik and new projects. Keep the idempotent "already exists" branch.

### 1.18.0 release

- CHANGELOG entry with a "Breaking changes" section: rolled-back `session` semantics, no autouse, new `kwik_app`/`client` fixtures, the memo and the `real_bcrypt` marker.
- Verified against Teban before tagging: a real Teban branch that points at the unreleased kwik branch (editable kwik, as for 1.13.0), deletes Teban's copies, and passes Teban's backend suite. That branch becomes Teban's adoption pull request once the release is tagged.
- Prerequisite, done by Davide in a separate Teban session (after the Teban session currently in progress ends): Teban moves to the latest released kwik, so the pre-release check only sees this work's changes. The same applies to 1.19.0: Teban is on 1.18.0 before the 1.19.0 pre-release check.
- Expected effect on kwik's suite: most of the 69 s of bcrypt time and the per-test `TestClient` cost disappear. The builder records before and after timings (`-n 2 --no-cov`, as in the issue) in the PR.

## Release 1.19.0: one Postgres server per run (K2)

Port `backend/tests/shared_postgres.py` into the plugin:

- Under xdist, the controller's `pytest_configure_node` starts one container on first call, builds a template database once, and creates one database per worker with `CREATE DATABASE ... TEMPLATE`. Workers read host, port and database name from `workerinput`. The controller stops the container in `pytest_unconfigure`; testcontainers' reaper covers a killed controller. The hook is registered only when xdist is loaded.
- Without xdist, the `postgres` fixture starts its own container and `engine` builds the schema, as today.
- Server settings for speed: `fsync=off`, `synchronous_commit=off`, `full_page_writes=off`, raised `max_connections`.
- **Configurable image** through a pytest option with an environment-variable fallback (names left to the builder, prefixed `kwik`/`KWIK_TEST_`). The default moves from the hardcoded `postgres:15-alpine`; Teban uses `postgres:18-alpine`.
- **No external-server option** (Davide's decision, 2026-12-16): the plugin always starts its own throwaway container. The module docstring's claim of "no hard dependency on Testcontainers" is corrected instead.
- **Schema hook.** The template is built in the controller, where fixtures are not available, so the project's schema step is a pytest hook the plugin declares (for example `pytest_kwik_create_schema(engine)`), with a default implementation that runs `kwik.models.Base.metadata.create_all`. Teban implements it with its own metadata. Whether the hook should also allow running Alembic migrations is left to the builder.
- Worker database names stay safe to put in SQL unquoted (Teban validates `gw\d+`).

Teban then deletes `tests/shared_postgres.py`, its `postgres`, `settings` and `engine` overrides, and the `pytest_plugins` entry, implementing the schema hook instead.

## Left to the builder

- Exact fixture and hook names, option and environment variable names.
- How the plugin modules are split inside `kwik.testing.fixtures`. Both `pytest_plugins = ("kwik.testing.fixtures",)` and Teban's direct entries (`kwik.testing.fixtures.core_fixtures`, `kwik.testing.fixtures.factories`) must keep working, or the Teban adoption changes its `pytest_plugins` (my call: keep both paths working).
- 1.19.0 exports a public equivalent of Teban's `worker_database_name`, which Teban's `tests/alembic/test_autogenerate_drift.py` and `test_comment_association_primary_keys.py` import (my call).
- Whether `client` exposes a hook for extra per-test reset (Teban-specific state).
- Test layout and sizing, following kwik's existing `tests/testing/` tests.
- Whether zbolo-wd (who offered) opens some of the PRs; the design does not depend on who writes them.
