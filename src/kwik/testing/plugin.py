"""
The pytest hooks of the kwik testing plugin.

Every coroutine test runs on one event loop per test session, the loop the session-scoped async fixtures (the engine
among them) run on, so their connections are never used from another loop. The plugin therefore requires
`asyncio_mode = "auto"`, without which pytest-asyncio leaves its fixtures and those of the application alone, and
`asyncio_default_fixture_loop_scope = "session"`, and moves each coroutine test whose `asyncio` marker names no loop
scope onto the session loop.

It also turns a coroutine that is never awaited into a test failure. Those warning filters are appended after the
project's ini `filterwarnings`, so no ini filter can relax them: a test opts out only with a `filterwarnings` mark (a
`-W` option on the command line also overrides them, for the whole run). The plugins of pytest that see the warning are
required too: a run with `-p no:warnings` is refused, while `--disable-warnings` only hides the summary.
"""

from __future__ import annotations

import pytest
from pytest_asyncio import is_async_test

_MODE_SETTING = "asyncio_mode"
_AUTO = "auto"
_LOOP_SCOPE_SETTING = "asyncio_default_fixture_loop_scope"
_SESSION = "session"
_ASYNCIO = "asyncio"
# The plugins of pytest that turn the warning about a coroutine that was never awaited into a failure.
_WARNING_PLUGINS = ("warnings", "unraisableexception")
_LOOP_SCOPE_KEYWORDS = ("loop_scope", "scope")
_NEVER_AWAITED = "coroutine '.*' was never awaited"


def pytest_configure(config: pytest.Config) -> None:
    """Require what the plugin cannot do without, register `real_bcrypt` and fail tests on never-awaited coroutines."""
    # The option of the command line, `--asyncio-mode`, wins over the setting.
    mode = config.getoption(_MODE_SETTING) or config.getini(_MODE_SETTING)
    if mode != _AUTO or config.getini(_LOOP_SCOPE_SETTING) != _SESSION:
        msg = (
            "kwik's testing plugin runs every async fixture and coroutine test on one event loop per session: "
            f'set {_MODE_SETTING} = "{_AUTO}" and {_LOOP_SCOPE_SETTING} = "{_SESSION}" in the pytest configuration'
        )
        raise pytest.UsageError(msg)
    for name in _WARNING_PLUGINS:
        if config.pluginmanager.is_blocked(name):
            msg = (
                "kwik's testing plugin fails a test that forgets an await, which it cannot see without pytest's "
                f"{name} plugin: remove -p no:{name}; --disable-warnings hides the summary of the warnings"
            )
            raise pytest.UsageError(msg)
    config.addinivalue_line(
        "markers",
        "real_bcrypt: run with the real bcrypt functions, bypassing the memo of salts, hashes and checks",
    )
    # The warning is raised while the coroutine is destroyed, so as an error it reaches pytest as an unraisable
    # exception, which pytest reports with a warning of its own carrying the original message.
    config.addinivalue_line("filterwarnings", f"error:{_NEVER_AWAITED}:RuntimeWarning")
    config.addinivalue_line("filterwarnings", f"error:(?s).*{_NEVER_AWAITED}:pytest.PytestUnraisableExceptionWarning")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Move each coroutine test whose `asyncio` marker names no loop scope onto the session loop."""
    for item in items:
        if not is_async_test(item):
            continue
        marker = item.get_closest_marker(_ASYNCIO)
        if marker is not None and any(keyword in marker.kwargs for keyword in _LOOP_SCOPE_KEYWORDS):
            continue
        item.add_marker(pytest.mark.asyncio(loop_scope=_SESSION), append=False)
