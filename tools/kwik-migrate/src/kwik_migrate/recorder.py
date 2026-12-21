"""
Pytest plugin that records the lazy loads an application's test suite triggers.

Load it with ``-p kwik_migrate.recorder``.  On kwik 2.0 the implicit loads it records fail: a relationship loaded
on first access, or a column attribute (expired or deferred) loaded from the database when read.  The records go
to ``--kwik-recorder-out`` (one file per xdist worker) and ``kwik-migrate prepare lazy-loads --recorded`` merges
them into the static report.

The plugin reaches into SQLAlchemy internals (the lazy loader strategy and the compile options of a column load),
behind a version guard: on an unknown SQLAlchemy version it warns and records column loads only.  Every patch and
listener is removed in ``pytest_unconfigure``.
"""

from __future__ import annotations

import functools
import inspect
import json
import re
import sys
import weakref
from pathlib import Path
from types import FunctionType, MethodType
from typing import TYPE_CHECKING, Any

import pytest
import sqlalchemy
from sqlalchemy import event
from sqlalchemy.orm import ColumnProperty, Session, mapperlib, strategies
from sqlalchemy.orm.base import PassiveFlag

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from types import FrameType

    from sqlalchemy.orm import ORMExecuteState
    from sqlalchemy.orm.state import InstanceState

DEFAULT_OUT = ".kwik-migrate/lazy-loads.json"
SUPPORTED_VERSIONS = frozenset({(2, 0), (2, 1)})
SKIPPED_PACKAGES = frozenset({"sqlalchemy", "kwik_migrate", "pluggy", "_pytest"})
WORKER_ID = re.compile(r"gw\d+")
OUT_PATH_INPUT = "kwik_recorder_out"
UNKNOWN = "?"
ORIGINAL_MARK = "__kwik_migrate_original__"
# runs that list tests, fixtures, markers or the options but run no test: earlier recordings are kept
INFORMATIONAL_OPTIONS = (
    "collectonly",
    "help",
    "showfixtures",
    "show_fixtures_per_test",
    "markers",
    "setupplan",
    "setuponly",
    "version",
)
INACTIVE = "inactive"


class KwikMigrateRecorderWarning(UserWarning):
    """The recorder cannot record everything with the installed SQLAlchemy."""


def _version_supported() -> bool:
    parts = sqlalchemy.__version__.split(".")[:2]
    return all(p.isdigit() for p in parts) and (int(parts[0]), int(parts[1])) in SUPPORTED_VERSIONS


_SUPPORTED = _version_supported()
_STRATEGY: type | None = (
    (getattr(strategies, "_LazyLoader", None) or getattr(strategies, "LazyLoader", None)) if _SUPPORTED else None
)
_IMMEDIATE: type | None = (
    (getattr(strategies, "_ImmediateLoader", None) or getattr(strategies, "ImmediateLoader", None))
    if _SUPPORTED
    else None
)
_REFRESH_CODE = inspect.unwrap(Session.refresh).__code__


def _original_load() -> Callable[..., Any] | None:
    """Return the unpatched ``_load_for_state``, also when an earlier import of this module patched it."""
    if _STRATEGY is None:
        return None
    current = _STRATEGY.__dict__.get("_load_for_state")
    return getattr(current, ORIGINAL_MARK, current)


_ORIGINAL_LOAD = _original_load()
_IMMEDIATE_CODES = (
    frozenset(f.__code__ for f in vars(_IMMEDIATE).values() if isinstance(f, FunctionType))
    if _IMMEDIATE is not None
    else frozenset()
)
_ORIGINAL_REQUEST: Callable[..., Any] | None = None
_TEST_CLIENT: type | None = None


def _qualified(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def _in_refresh(frame: FrameType | None) -> bool:
    """Return whether ``Session.refresh`` is on the stack: an explicit refresh is not a lazy load."""
    while frame is not None:
        if frame.f_code is _REFRESH_CODE:
            return True
        frame = frame.f_back
    return False


@functools.cache
def _absolute(filename: str) -> str:
    """Return the resolved absolute path of a code object's file, so it lines up with the static analysis."""
    return str(Path(filename).resolve())


def _call_site(frame: FrameType | None) -> tuple[str, int]:
    """Return the absolute path and line of the first frame outside SQLAlchemy, this package, pluggy and pytest."""
    while frame is not None:
        module = frame.f_globals.get("__name__") or ""
        if module.partition(".")[0] not in SKIPPED_PACKAGES:
            return _absolute(frame.f_code.co_filename), frame.f_lineno
        frame = frame.f_back
    return UNKNOWN, 0


def _only_load_props(state: ORMExecuteState) -> list[str]:
    """Return the attribute names a column load fetches, or ``["?"]`` when SQLAlchemy does not expose them."""
    if not _SUPPORTED:
        return [UNKNOWN]
    try:
        names = state._orm_compile_options()._only_load_props
    except AttributeError:
        return [UNKNOWN]
    return sorted(str(n) for n in names) if names else [UNKNOWN]


class _Recorder:
    """The records of one test process, and the per-test state of the identity-map probe."""

    def __init__(self, *, identity_map: bool) -> None:
        self.identity_map = identity_map
        self.records: list[dict[str, Any]] = []
        self.errors: list[str] = []
        self.nodeid = ""
        self.sessions: weakref.WeakSet[Session] = weakref.WeakSet()
        self.test_keys: set[tuple[int, Any]] = set()
        self.app_keys: set[tuple[int, Any]] = set()
        self.request_depth = 0

    def safely(self, record: Callable[..., Any], *args: Any) -> Any:  # noqa: ANN401
        """Run ``record`` without letting a recorder failure change the outcome of the test."""
        try:
            return record(*args)
        except Exception as exc:  # noqa: BLE001
            message = f"{type(exc).__name__}: {exc}"
            self.errors.append(message)
            self.records.append({"kind": "error", "message": message, "nodeid": self.nodeid})
            return None

    def start_test(self, nodeid: str) -> None:
        """Attribute the following records to ``nodeid`` and reset the identity-map probe."""
        self.nodeid = nodeid
        self.test_keys = set()
        self.app_keys = set()

    def relationship(self, strategy: Any, state: InstanceState[Any], frame: FrameType | None) -> None:  # noqa: ANN401
        """Record a lazy relationship load on the instance of ``state``."""
        path, line = _call_site(frame)
        self.records.append(
            {
                "kind": "relationship",
                "model": _qualified(state.class_),
                "owner": _qualified(strategy.parent_property.parent.class_),
                "attribute": strategy.key,
                "path": path,
                "line": line,
                "nodeid": self.nodeid,
            }
        )

    def column(self, state: ORMExecuteState, frame: FrameType | None) -> None:
        """Record a column load, one record per attribute it fetches."""
        path, line = _call_site(frame)
        refresh_state = getattr(state.load_options, "_refresh_state", None)
        mapper = refresh_state.mapper if refresh_state is not None else state.bind_mapper
        model = _qualified(refresh_state.class_ if refresh_state is not None else mapper.class_) if mapper else UNKNOWN
        props = {name: mapper.attrs.get(name) if mapper is not None else None for name in _only_load_props(state)}
        columns = {name: prop for name, prop in props.items() if isinstance(prop, ColumnProperty)}
        for name, prop in columns.items() or [(UNKNOWN, None)]:
            self.records.append(
                {
                    "kind": "column",
                    "model": model,
                    "owner": _qualified(prop.parent.class_) if prop is not None else model,
                    "attribute": name,
                    "path": path,
                    "line": line,
                    "nodeid": self.nodeid,
                }
            )

    def _identity_keys(self) -> set[tuple[int, Any]]:
        return {(id(session), key) for session in list(self.sessions) for key in list(session.identity_map)}

    def before_request(self) -> set[tuple[int, Any]]:
        """Claim for the test every key present outside a request that the application did not add."""
        present = self._identity_keys()
        self.test_keys |= present - self.app_keys
        return present

    def after_request(self, before: set[tuple[int, Any]]) -> None:
        """Give the keys added during the request to the application and record what the test added."""
        present = self._identity_keys()
        self.app_keys |= present - before
        owned = (present & self.test_keys) - self.app_keys
        self.records.append(
            {
                "kind": "identity_map",
                "classes": len({key[0] for _, key in owned}),
                "objects": len(owned),
                "nodeid": self.nodeid,
            }
        )


_ACTIVE: _Recorder | None = None
_OUT_KEY = pytest.StashKey[Path]()
_ROLE_KEY = pytest.StashKey[str]()


def _recording_load_for_state(
    self: object, state: InstanceState[Any], passive: PassiveFlag, *args: object, **kwargs: object
) -> Any:  # noqa: ANN401
    """Record the call, then run the original lazy loader."""
    recorder = _ACTIVE
    if recorder is not None and passive & PassiveFlag.SQL_OK and _may_load(self, state):
        caller = sys._getframe(1)  # the caller only: binding this frame in a local would create a reference cycle
        if caller.f_code not in _IMMEDIATE_CODES and not _in_refresh(caller):
            recorder.safely(recorder.relationship, self, state, caller)
    return _ORIGINAL_LOAD(self, state, passive, *args, **kwargs)  # type: ignore[misc]


setattr(_recording_load_for_state, ORIGINAL_MARK, _ORIGINAL_LOAD)


def _may_load(strategy: Any, state: InstanceState[Any]) -> bool:  # noqa: ANN401
    """Mirror the lazy loader's own guard: a pending object loads only with ``load_on_pending`` in a session."""
    if state.key is not None:
        return True
    return bool(strategy.parent_property.load_on_pending or state._load_pending) and bool(state.session_id)


def _on_execute(orm_execute_state: ORMExecuteState) -> None:
    """Record column loads (``do_orm_execute`` listener on ``Session``)."""
    recorder = _ACTIVE
    if recorder is None or not orm_execute_state.is_column_load:
        return
    caller = sys._getframe(1)  # the caller only: binding this frame in a local would create a reference cycle
    if not _in_refresh(caller):
        recorder.safely(recorder.column, orm_execute_state, caller)


def _on_begin(session: Session, *_: Any) -> None:  # noqa: ANN401
    """Track the sessions alive in the tests (``after_begin`` listener on ``Session``)."""
    recorder = _ACTIVE
    if recorder is not None:
        recorder.sessions.add(session)


def _recording_request(self: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
    """Run ``TestClient.request`` and record the identity map once the request is over."""
    recorder = _ACTIVE
    if recorder is None or not recorder.identity_map or recorder.request_depth:
        return _ORIGINAL_REQUEST(self, *args, **kwargs)  # type: ignore[misc]
    before = recorder.safely(recorder.before_request)
    recorder.request_depth += 1
    try:
        return _ORIGINAL_REQUEST(self, *args, **kwargs)  # type: ignore[misc]
    finally:
        recorder.request_depth -= 1
        if before is not None:
            recorder.safely(recorder.after_request, before)


def _install_class_patch() -> None:
    if _STRATEGY is not None and _ORIGINAL_LOAD is not None:
        _STRATEGY._load_for_state = _recording_load_for_state  # type: ignore[attr-defined]


def _repoint(target: Callable[..., Any] | None) -> None:
    """Point the lazy loader callable bound into each configured mapper's attributes at ``target``."""
    if _STRATEGY is None or target is None:
        return
    for registry in mapperlib._all_registries():
        for mapper in registry.mappers:
            if not mapper.configured:
                continue
            for attribute in list(mapper.class_manager.values()):
                impl = getattr(attribute, "impl", None)
                bound = getattr(impl, "callable_", None)
                if not isinstance(bound, MethodType) or not isinstance(bound.__self__, _STRATEGY):
                    continue
                func = bound.__func__
                if func is not target and getattr(func, ORIGINAL_MARK, func) is _ORIGINAL_LOAD:
                    impl.callable_ = MethodType(target, bound.__self__)  # type: ignore[union-attr]


def _install_request_patch() -> bool:
    global _ORIGINAL_REQUEST, _TEST_CLIENT  # noqa: PLW0603
    try:
        from starlette.testclient import TestClient  # noqa: PLC0415
    except (ImportError, RuntimeError):  # RuntimeError: starlette without its HTTP client package
        return False
    current = TestClient.__dict__["request"]
    _ORIGINAL_REQUEST = getattr(current, ORIGINAL_MARK, current)
    _TEST_CLIENT = TestClient
    wrapper = functools.wraps(_ORIGINAL_REQUEST)(_recording_request)
    setattr(wrapper, ORIGINAL_MARK, _ORIGINAL_REQUEST)
    TestClient.request = wrapper  # type: ignore[method-assign]
    return True


def _uninstall() -> None:
    """Remove every patch and listener."""
    global _ORIGINAL_REQUEST, _TEST_CLIENT  # noqa: PLW0603
    if _STRATEGY is not None and _ORIGINAL_LOAD is not None:
        _STRATEGY._load_for_state = _ORIGINAL_LOAD  # type: ignore[attr-defined]
        _repoint(_ORIGINAL_LOAD)
    for name, listener in (("do_orm_execute", _on_execute), ("after_begin", _on_begin)):
        if event.contains(Session, name, listener):
            event.remove(Session, name, listener)
    if _TEST_CLIENT is not None and _ORIGINAL_REQUEST is not None:
        _TEST_CLIENT.request = _ORIGINAL_REQUEST  # type: ignore[attr-defined]
    _ORIGINAL_REQUEST = None
    _TEST_CLIENT = None


# Mappers configured after this import bind the patched method; the ones configured before are re-pointed
# in pytest_configure and pytest_collection_finish.
_install_class_patch()


def _role(config: pytest.Config) -> str:
    """Return ``worker`` or ``controller`` (xdist), ``inactive`` (a run without tests) or ``single``."""
    if any(getattr(config.option, name, False) for name in INFORMATIONAL_OPTIONS):
        return INACTIVE
    if hasattr(config, "workerinput"):
        return "worker"
    dist = getattr(config.option, "dist", "no")
    if dist != "no" and getattr(config.option, "tx", None):
        return "controller"
    return "single"


def _output_path(config: pytest.Config) -> Path:
    workerinput = getattr(config, "workerinput", {})
    if OUT_PATH_INPUT in workerinput:
        return Path(workerinput[OUT_PATH_INPUT])
    path = Path(config.getoption("kwik_recorder_out"))
    return path if path.is_absolute() else config.invocation_params.dir / path


def _remove_stale(out: Path) -> None:
    """Delete ``out`` and the ``out.<workerid>`` files of an earlier run."""
    out.unlink(missing_ok=True)
    if not out.parent.is_dir():
        return
    prefix = f"{out.name}."
    for candidate in out.parent.iterdir():
        name = candidate.name
        if name.startswith(prefix) and WORKER_ID.fullmatch(name[len(prefix) :]) and candidate.is_file():
            candidate.unlink(missing_ok=True)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add the recorder options."""
    group = parser.getgroup("kwik-migrate", "kwik-migrate lazy-load recorder")
    group.addoption(
        "--kwik-recorder-out",
        default=DEFAULT_OUT,
        metavar="PATH",
        help=f"file the lazy loads are written to; xdist workers append .<workerid> (default: {DEFAULT_OUT})",
    )
    group.addoption(
        "--kwik-recorder-identity-map",
        action="store_true",
        default=False,
        help="after each TestClient request, record how many objects the test itself holds in its sessions",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Clean stale output, then install the patches and listeners (not on the xdist controller nor without tests)."""
    global _ACTIVE  # noqa: PLW0603
    role = _role(config)
    config.stash[_ROLE_KEY] = role
    if role == INACTIVE:
        return
    out = _output_path(config)
    config.stash[_OUT_KEY] = out
    if role != "worker":
        _remove_stale(out)
    if role == "controller":
        return
    if _STRATEGY is None or _ORIGINAL_LOAD is None:
        message = (
            f"kwik-migrate recorder: lazy relationship loads cannot be recorded with SQLAlchemy "
            f"{sqlalchemy.__version__}; recording column loads only"
        )
        config.issue_config_time_warning(KwikMigrateRecorderWarning(message), stacklevel=2)
    _install_class_patch()
    _repoint(_recording_load_for_state)
    if not event.contains(Session, "do_orm_execute", _on_execute):
        event.listen(Session, "do_orm_execute", _on_execute)
    identity_map = bool(config.getoption("kwik_recorder_identity_map"))
    if identity_map:
        if not _install_request_patch():
            message = "kwik-migrate recorder: starlette is not installed; the identity-map probe is off"
            config.issue_config_time_warning(KwikMigrateRecorderWarning(message), stacklevel=2)
        if not event.contains(Session, "after_begin", _on_begin):
            event.listen(Session, "after_begin", _on_begin)
    _ACTIVE = _Recorder(identity_map=identity_map)


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:  # noqa: ANN401
    """Hand the controller's resolved output path to each xdist worker (nothing when the recorder is inactive)."""
    if _OUT_KEY not in node.config.stash:
        return
    node.workerinput[OUT_PATH_INPUT] = str(node.config.stash[_OUT_KEY])


def pytest_collection_finish(session: pytest.Session) -> None:  # noqa: ARG001
    """Re-point the mappers configured while the test modules were imported."""
    if _ACTIVE is not None:
        _repoint(_recording_load_for_state)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item) -> Generator[None]:
    """Attribute the loads during a test to its node id."""
    if _ACTIVE is not None:
        _ACTIVE.start_test(item.nodeid)
    try:
        yield
    finally:
        if _ACTIVE is not None:
            _ACTIVE.start_test("")


def pytest_terminal_summary(terminalreporter: Any) -> None:  # noqa: ANN401
    """Report recorder failures, which never fail a test."""
    if _ACTIVE is not None and _ACTIVE.errors:
        count = len(_ACTIVE.errors)
        terminalreporter.write_line(f"kwik-migrate recorder: {count} recording errors, first: {_ACTIVE.errors[0]}")


def pytest_unconfigure(config: pytest.Config) -> None:
    """Write the records (``PATH`` or, on an xdist worker, ``PATH.<workerid>``) and remove every patch."""
    global _ACTIVE
    recorder, _ACTIVE = _ACTIVE, None
    try:
        role = config.stash.get(_ROLE_KEY, "controller")
        if recorder is None or role in {"controller", INACTIVE}:
            return
        out = config.stash[_OUT_KEY]
        if role == "worker":
            out = out.with_name(f"{out.name}.{config.workerinput['workerid']}")  # type: ignore[attr-defined]
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(recorder.records, indent=2) + "\n", encoding="utf-8")
    finally:
        _uninstall()
