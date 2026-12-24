"""The codes of the findings of the conversion, and the only way to create their entries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, get_args

from kwik_migrate.report import Entry, Severity

if TYPE_CHECKING:
    from pathlib import Path

Family = Literal["conversion", "prepare", "test", "blocking"]

SEVERITIES: tuple[Severity, ...] = get_args(Severity)
FAMILIES: tuple[Family, ...] = get_args(Family)


@dataclass(frozen=True)
class CodeSpec:
    """What a report code means; ``unit`` says what one entry stands for. A rule may make a ``review`` an ``edit``."""

    severity: Severity
    family: Family
    unit: str
    summary: str


CODES: dict[str, CodeSpec] = {
    "CV001": CodeSpec("info", "conversion", "per function", "sync dependency made `async def` (pure)"),
    "CV010": CodeSpec(
        "review",
        "conversion",
        "per call",
        "unresolved receiver; method name of a converted function, or `.dependency` of what may be a `Depends(...)`; "
        "signature binds",
    ),
    "CV011": CodeSpec(
        "review",
        "conversion",
        "per registration",
        "route, dependency, callback, test or fixture the tool could not follow to its registration",
    ),
    "CV020": CodeSpec(
        "edit", "conversion", "per function", "reached from an async root and a keep-sync root; split by hand"
    ),
    "CV021": CodeSpec(
        "review",
        "conversion",
        "per function",
        "kept sync and uses `Session`; an edit when kwik gives it the one of the request, or the auth session store, "
        "since the application does not start then, and when code gives it an async one, or may do so, or needs one of "
        "it",
    ),
    "CV022": CodeSpec(
        "edit",
        "conversion",
        "per calling function; per call for a guard",
        "sync caller of a coroutine (`__main__` block, dispatch table, unrooted caller)",
    ),
    "CV023": CodeSpec("edit", "conversion", "per call", "call misses a parameter added in 2.0"),
    "CV024": CodeSpec("edit", "conversion", "per block", "`with Session(...)`/`sessionmaker()()` in converted code"),
    "CV025": CodeSpec("edit", "conversion", "per call", "`AsyncSession` method not in the manifest"),
    "CV026": CodeSpec("edit", "conversion", "per method", "override lacks a parameter added in 2.0"),
    "CV027": CodeSpec("edit", "conversion", "per function", "makes a `Context` with a sync session, which it refuses"),
    "CV028": CodeSpec("edit", "conversion", "per class", "auth session store lacks a method that 2.0 requires"),
    "CV029": CodeSpec("review", "conversion", "per class", "CRUD class without `list_allowed_fields`"),
    "CV030": CodeSpec("edit", "conversion", "per site", "sync-only context reaches a coroutine"),
    "CV031": CodeSpec("edit", "conversion", "per method", "override of an external base reaches a coroutine"),
    "CV032": CodeSpec("edit", "conversion", "per call", "async context manager held in a variable"),
    "CV033": CodeSpec(
        "review",
        "conversion",
        "per branch",
        "branch on converted code: `iscoroutinefunction`, or the class of a session",
    ),
    "CV034": CodeSpec(
        "edit", "conversion", "per expression", "generator expression that would await, consumed by a builtin"
    ),
    "CV035": CodeSpec("edit", "conversion", "per call", "`object_session` / `inspect(obj).session`"),
    "CV036": CodeSpec("review", "conversion", "per read", "`app.state.SessionLocal` read"),
    "CV037": CodeSpec("review", "conversion", "per read", "attribute read after `flush()`/`expire()`"),
    "CV038": CodeSpec(
        "review", "prepare", "per access", "relationship access without loader option, receiver class unproven"
    ),
    "CV039": CodeSpec("edit", "prepare", "per call", "`.query(` on a session that became async"),
    "CV040": CodeSpec("edit", "conversion", "per task", "bound Celery task"),
    "CV041": CodeSpec("edit", "conversion", "per task", "task already uses `asyncio.run`"),
    "CV042": CodeSpec("edit", "conversion", "per task", "non-plain engine/session use in a task"),
    "CV043": CodeSpec(
        "edit",
        "conversion",
        "per runner, or per task without one",
        "no runner configured, one whose settings cannot be read, or one with other settings than the tasks",
    ),
    "CV044": CodeSpec("edit", "test", "per test", "test patches engine/session factories on a task module"),
    "CV045": CodeSpec(
        "edit", "prepare", "per access", "relationship access without loader option, receiver class proven"
    ),
    "CV046": CodeSpec(
        "review",
        "conversion",
        "per handler",
        "`except IntegrityError` around a method of `crud_users` that raises `DuplicatedEntityError` for a taken email",
    ),
    "CV050": CodeSpec("review", "test", "per patch", "patch target unresolvable or a string path"),
    "CV051": CodeSpec("edit", "test", "per patch", "`monkeypatch.setattr` of a coroutine with a lambda"),
    "CV052": CodeSpec("edit", "test", "per call", "`getfixturevalue` of a fixture that became async"),
    "CV053": CodeSpec("review", "test", "per read", "relationship/deferred read on a held object after a request"),
    "CV054": CodeSpec("edit", "test", "per test", "test of keep-sync code requests an async session"),
    "CV055": CodeSpec(
        "edit", "test", "per site", "async session in the place of a sync one; `dependency_overrides[_get_session]`"
    ),
    "CV056": CodeSpec("review", "test", "per annotation", "`httpx.Response` annotation on client results"),
    "CV061": CodeSpec("edit", "test", "per site", "hand-built `TestClient` not converted"),
    "CV070": CodeSpec("edit", "blocking", "per call", "blocking call reachable from async code"),
    "CV071": CodeSpec("edit", "blocking", "per handler", "event handler doing blocking I/O"),
    "CV072": CodeSpec(
        "edit", "conversion", "per call", "hand-rolled after-commit listener; use `kwik.database.after_commit`"
    ),
    "CV073": CodeSpec("edit", "blocking", "per block", "a lock of `threading` is held around an `await`"),
    "CV074": CodeSpec(
        "edit", "blocking", "per variable", "a value per thread (`threading.local`) is used by a coroutine"
    ),
    "CV080": CodeSpec("edit", "conversion", "per import", "import of a removed name"),
    "CV081": CodeSpec("edit", "test", "per fixture", "override of a retyped kwik fixture"),
    "CV082": CodeSpec("review", "test", "per fixture", "override of another kwik fixture"),
    "CV083": CodeSpec(
        "review", "test", "per function", "gets kwik's `engine` alone, which no longer creates the tables"
    ),
}


def entry(code: str, path: Path, line: int, message: str, fix: str | None = None) -> Entry:
    """Return an entry of ``code``, with the severity and the family of the table."""
    spec = CODES[code]
    return Entry(code, path, line, message, fix, severity=spec.severity, family=spec.family)
