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

An application can list the packages for tests itself instead of the extra `kwik[testing]`. The plugin refuses a run
with a version that is older than the extra asks for, whose errors would not name the cause.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, requires, version

import pytest
import pytest_asyncio

# pytest requires `packaging`.
from packaging.requirements import Requirement
from packaging.version import Version

_MODE_SETTING = "asyncio_mode"
_AUTO = "auto"
_LOOP_SCOPE_SETTING = "asyncio_default_fixture_loop_scope"
_SESSION = "session"
_ASYNCIO = "asyncio"
# The plugins of pytest that turn the warning about a coroutine that was never awaited into a failure.
_WARNING_PLUGINS = ("warnings", "unraisableexception")
_LOOP_SCOPE_KEYWORDS = ("loop_scope", "scope")
_NEVER_AWAITED = "coroutine '.*' was never awaited"


def _unsuitable_packages() -> list[str]:
    """
    Name each package whose installed version is not one that the extra `testing` asks for.

    What has no metadata is left out: a package that was imported all the same, and all of them when kwik itself is a
    source tree that is not installed.
    """
    try:
        requirements = [Requirement(line) for line in requires("kwik") or []]
    except PackageNotFoundError:
        return []
    found = []
    for requirement in requirements:
        marker = requirement.marker
        if marker is None or marker.evaluate({"extra": ""}) or not marker.evaluate({"extra": "testing"}):
            continue
        try:
            installed = version(requirement.name)
        except PackageNotFoundError:
            continue
        # The base version, since 1.2rc1 counts as older than 1.2, and whoever installed it has chosen it.
        if not requirement.specifier.contains(Version(installed).base_version):
            found.append(f"{requirement.name}{requirement.specifier}, not {installed}")
    return found


def pytest_configure(config: pytest.Config) -> None:
    """Require what the plugin cannot do without, register `real_bcrypt` and fail tests on never-awaited coroutines."""
    # Before the settings, which an older pytest-asyncio does not know.
    if unsuitable := _unsuitable_packages():
        msg = f'kwik.testing needs {"; ".join(unsuitable)}: pip install "kwik[testing]"'
        raise pytest.UsageError(msg)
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
        if not pytest_asyncio.is_async_test(item):
            continue
        marker = item.get_closest_marker(_ASYNCIO)
        if marker is not None and any(keyword in marker.kwargs for keyword in _LOOP_SCOPE_KEYWORDS):
            continue
        item.add_marker(pytest.mark.asyncio(loop_scope=_SESSION), append=False)
