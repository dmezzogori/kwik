"""Find, serve and delete what `store_file` has written, and undo it when its row does not come to exist."""

from __future__ import annotations

import asyncio
import io
import os
import threading
from contextlib import suppress
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import APIRouter, FastAPI, UploadFile
from fastapi.responses import FileResponse  # noqa: TC002 - FastAPI resolves endpoint annotations at runtime
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from kwik.applications import Kwik
from kwik.database import async_session_scope, create_async_engine, create_async_session
from kwik.dependencies import Session  # noqa: TC001 - FastAPI resolves endpoint annotations at runtime
from kwik.exceptions import AccessDeniedError, BadRequestError, StoredFileNotFoundError
from kwik.settings import UploadSettings
from kwik.testing.client import KwikClient
from kwik.utils import delete_file, file_response, find_file, store_file
from tests.support import running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from httpx2 import Response

    from kwik.database import KwikAsyncSession
    from kwik.settings import BaseKwikSettings

CONTENT = b"0123456789"
OTHER_CONTENT = b"of another file"
DIRECTORY = "documents"
OCTETS = "application/octet-stream"
FILE_NOT_FOUND = {"detail": "File not found"}
# Statements that make the commit after them fail in PostgreSQL.
REFUSED_AT_THE_COMMIT = [
    "CREATE TEMPORARY TABLE shelves (id int PRIMARY KEY) ON COMMIT DROP",
    "CREATE TEMPORARY TABLE books (shelf_id int REFERENCES shelves DEFERRABLE INITIALLY DEFERRED) ON COMMIT DROP",
    "INSERT INTO books VALUES (1)",
]


@pytest.fixture
def uploads(tmp_path: Path) -> UploadSettings:
    """Return settings with a directory for files, beside which there is another file."""
    (tmp_path / "secret").write_bytes(OTHER_CONTENT)
    (tmp_path / "uploads").mkdir()
    return UploadSettings(UPLOADS_DIR=str(tmp_path / "uploads"))


@pytest.fixture
async def real_session(settings: BaseKwikSettings) -> AsyncGenerator[KwikAsyncSession, None]:
    """Return a session with an engine of its own, whose commits are commits."""
    engine = create_async_engine(settings, poolclass=NullPool)
    try:
        async with create_async_session(engine) as session:
            yield session
    finally:
        await engine.dispose()


def upload() -> UploadFile:
    """Return an upload with the content."""
    return UploadFile(io.BytesIO(CONTENT))


async def store(uploads: UploadSettings, session: AsyncSession | None = None) -> str:
    """Store a file and return its name."""
    name, size = await store_file(in_file=upload(), path=DIRECTORY, settings=uploads, session=session)
    assert size == len(CONTENT)
    return name


def files_in(uploads: UploadSettings) -> list[str]:
    """Return the names of all files there are."""
    base = Path(uploads.UPLOADS_DIR)
    return sorted(str(path.relative_to(base)) for path in base.rglob("*") if not path.is_dir())


@pytest.mark.parametrize("path", [None, DIRECTORY, "documents/2027"])
async def test_the_name_that_was_returned_finds_the_file(uploads: UploadSettings, path: str | None) -> None:
    """With and without a directory of its own."""
    name, _ = await store_file(in_file=upload(), path=path, settings=uploads)

    found = await find_file(name, settings=uploads)

    assert found.read_bytes() == CONTENT
    await delete_file(name, settings=uploads)
    assert not found.exists()
    await delete_file(name, settings=uploads)


async def test_the_settings_come_from_the_environment(uploads: UploadSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    """As those of `store_file` do."""
    monkeypatch.setenv("KWIK_UPLOADS_DIR", uploads.UPLOADS_DIR)
    name, _ = await store_file(in_file=upload())

    assert (await find_file(name)).read_bytes() == CONTENT
    assert (await file_response(name, filename="a.txt")).media_type == "text/plain"
    await delete_file(name)
    assert files_in(uploads) == []


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "../secret",
        "documents/../../secret",
        "documents/../documents/kept",
        "/etc/passwd",
        "a\0b",
        "out/x",
    ],
)
async def test_a_name_that_leads_out_is_refused(uploads: UploadSettings, tmp_path: Path, name: str) -> None:
    """Also one that leads out and back in, and one that a link leads out."""
    (tmp_path / "uploads" / DIRECTORY).mkdir()
    (tmp_path / "uploads" / DIRECTORY / "kept").write_bytes(CONTENT)
    (tmp_path / "uploads" / "out").symlink_to(tmp_path)

    for refused in (
        find_file(name, settings=uploads),
        file_response(name, filename="x", settings=uploads),
        delete_file(name, settings=uploads),
    ):
        with pytest.raises(BadRequestError, match=r"^Invalid path$"):
            await refused
    assert (tmp_path / "secret").exists()
    assert (tmp_path / "uploads" / DIRECTORY / "kept").exists()


@pytest.mark.parametrize("name", ["gone", "documents", "documents/gone", "x" * 5000, "loop", "loop/x", "a file/x"])
async def test_what_is_no_file(uploads: UploadSettings, tmp_path: Path, name: str, loguru_messages: list[str]) -> None:
    """A directory and what the file system refuses are not found either, and `delete_file` leaves them."""
    base = tmp_path / "uploads"
    (base / DIRECTORY).mkdir()
    (base / "a file").write_bytes(CONTENT)
    (base / "loop").symlink_to(base / "loop")

    with pytest.raises(StoredFileNotFoundError):
        await find_file(name, settings=uploads)
    assert not loguru_messages
    with pytest.raises(StoredFileNotFoundError):
        await file_response(name, filename="x", settings=uploads)
    assert len([message for message in loguru_messages if "WARNING" in message and name[:20] in message]) == 1
    if name != "loop":
        await delete_file(name, settings=uploads)
        assert (base / DIRECTORY).is_dir()


async def test_links_inside_of_the_directory(uploads: UploadSettings, tmp_path: Path) -> None:
    """They are followed, as `store_file` does. Deleting removes the link, and not what it leads to."""
    base = tmp_path / "uploads"
    (base / "kept").write_bytes(CONTENT)
    (base / "link").symlink_to(base / "kept")
    (tmp_path / "way").symlink_to(base)
    by_a_link = UploadSettings(UPLOADS_DIR=str(tmp_path / "way"))

    assert (await find_file("link", settings=by_a_link)).read_bytes() == CONTENT
    await delete_file("link", settings=by_a_link)

    assert files_in(uploads) == ["kept"]


async def test_the_file_system_is_touched_in_a_thread(uploads: UploadSettings, monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow volume does not stop the event loop."""
    name = await store(uploads)
    seen: list[int] = []
    of_the_system = os.stat

    def watched(path: str, **given: Any) -> os.stat_result:  # noqa: ANN401 - whatever it was called with
        if name in str(path):
            seen.append(threading.get_ident())
        return of_the_system(path, **given)

    monkeypatch.setattr(os, "stat", watched)
    await find_file(name, settings=uploads)
    await file_response(name, filename="x", settings=uploads)
    await delete_file(name, settings=uploads)

    assert seen
    assert threading.get_ident() not in seen


async def served(
    uploads: UploadSettings,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    **given: Any,  # noqa: ANN401 - the arguments of `file_response`
) -> Response:
    """Store a file, and return the response of a route that serves it."""
    name = await store(uploads)
    app = FastAPI()

    @app.api_route("/file", methods=["GET", "HEAD"])
    async def serve() -> FileResponse:
        return await file_response(name, settings=uploads, **given)

    async with KwikClient(app) as client:
        return await client.request(method, "/file", headers=headers)


async def test_a_download(uploads: UploadSettings) -> None:
    """The browser saves it, looks for no other type in it, and keeps no copy."""
    response = await served(uploads, filename="report.pdf")

    assert response.content == CONTENT
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == 'attachment; filename="report.pdf"'
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-length"] == str(len(CONTENT))


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read every file")
async def test_a_file_that_the_process_may_not_read(uploads: UploadSettings) -> None:
    """The error comes before the response has begun, so the client gets no 200 with a part of the file."""
    name = await store(uploads)
    (Path(uploads.UPLOADS_DIR) / name).chmod(0)

    with pytest.raises(PermissionError, match=name):
        await file_response(name, filename="a.txt", settings=uploads)


@pytest.mark.skipif(os.geteuid() == 0, reason="root may do everything")
@pytest.mark.parametrize(("function", "mode"), [(find_file, 0o600), (delete_file, 0o500)])
async def test_a_directory_that_is_closed_to_the_process(
    uploads: UploadSettings, function: Callable[..., Awaitable[object]], mode: int
) -> None:
    """Only a file that is gone is taken for one: another error of the file system is an error."""
    name = await store(uploads)
    directory = Path(uploads.UPLOADS_DIR) / DIRECTORY
    directory.chmod(mode)
    try:
        with pytest.raises(PermissionError):
            await function(name, settings=uploads)
    finally:
        directory.chmod(0o700)

    assert files_in(uploads) == [name]


async def test_a_part_and_the_headers_of_a_file(uploads: UploadSettings) -> None:
    """As Starlette's response has them."""
    part = await served(uploads, headers={"Range": "bytes=2-4"}, filename="a.mp4")
    head = await served(uploads, method="HEAD", filename="a.mp4")

    assert (part.status_code, part.content) == (HTTPStatus.PARTIAL_CONTENT, CONTENT[2:5])
    assert (head.status_code, head.content) == (HTTPStatus.OK, b"")
    assert head.headers["content-length"] == str(len(CONTENT))


@pytest.mark.parametrize(
    ("media_type", "sent", "is_shown"),
    [
        ("image/png", "image/png", True),
        ("IMAGE/JPEG", "IMAGE/JPEG", True),
        ("application/pdf", "application/pdf", True),
        ("text/plain; charset=latin-1", "text/plain; charset=latin-1", True),
        ("video/mp4", "video/mp4", True),
        ("audio/mpeg", "audio/mpeg", True),
        ("audio/x-wav", "audio/x-wav", True),
        (None, "image/webp", True),
        ("text/html", "text/html; charset=utf-8", False),
        ("text/html; charset=x", "text/html; charset=x", False),
        ("image/svg+xml", "image/svg+xml", False),
        ("application/xhtml+xml", "application/xhtml+xml", False),
        ("audio/x-mpegurl", "audio/x-mpegurl", False),
        ("image/png\r\nSet-Cookie: a=b", OCTETS, False),
        ("image/png;\nX: y", OCTETS, False),
        ("image/png, text/html", OCTETS, False),
        ("image", OCTETS, False),
        ("", OCTETS, False),
        ("bild/größe", OCTETS, False),
    ],
)
async def test_what_a_browser_may_show(
    uploads: UploadSettings,
    media_type: str | None,
    sent: str,
    is_shown: bool,  # noqa: FBT001 - what the case expects
) -> None:
    """What can run a script in a page is a download, whatever the route asks for: the type is often the uploader's."""
    response = await served(uploads, filename="a.webp", media_type=media_type, inline=True)

    assert response.status_code == HTTPStatus.OK
    assert response.headers["content-type"] == sent
    assert response.headers["content-disposition"].split(";")[0] == ("inline" if is_shown else "attachment")
    assert "set-cookie" not in response.headers
    assert "x" not in response.headers


@pytest.mark.parametrize(
    ("filename", "sent"),
    [
        ("../../etc/passwd", 'filename="passwd"'),
        ("C:\\Users\\me\\a.txt", 'filename="a.txt"'),
        ("documents/", 'filename="file"'),
        ("", 'filename="file"'),
        ('a"b.txt', "filename*=utf-8''a%22b.txt"),
        ("a\r\nSet-Cookie: a=b", "filename*=utf-8''a%0D%0ASet-Cookie%3A%20a%3Db"),
        ("报告.pdf", "filename*=utf-8''%E6%8A%A5%E5%91%8A.pdf"),
        ("a\ud800.pdf", "filename*=utf-8''a%3F.pdf"),
        (300 * "a" + ".pdf", f'filename="{251 * "a"}.pdf"'),
        ("a." + 300 * "b", f'filename="a.{253 * "b"}"'),
    ],
)
async def test_the_name_of_a_download(uploads: UploadSettings, filename: str, sent: str) -> None:
    """It is often that of the uploader too: its last part counts, and it cannot leave its header."""
    response = await served(uploads, filename=filename)

    assert response.headers["content-disposition"] == f"attachment; {sent}"
    assert "set-cookie" not in response.headers


async def end(how: str, session: AsyncSession) -> None:
    """End a request that has sent something, in one of several ways."""
    await session.execute(text("SELECT 1"))
    if how == "refused":
        raise AccessDeniedError
    if how == "at the commit":
        for statement in REFUSED_AT_THE_COMMIT:
            await session.execute(text(statement))
    if how == "ignored":
        with suppress(DBAPIError):
            await session.execute(text("SELECT 1 / 0"))


def application(settings: BaseKwikSettings, uploads: UploadSettings, kept: str, **update: object) -> Kwik:
    """Return an application with routes that store, delete and serve a file."""
    router = APIRouter()

    @router.post("/store/{how}")
    async def store_one(how: str, session: Session) -> str:
        name = await store(uploads, session)
        if how == "early":
            raise AccessDeniedError
        await end(how, session)
        return name

    @router.post("/delete/{how}")
    async def delete_one(how: str, session: Session) -> None:
        await delete_file(kept, session=session, settings=uploads)
        if how == "early":
            raise AccessDeniedError
        await end(how, session)

    @router.get("/file/{name:path}")
    async def serve(name: str) -> FileResponse:
        return await file_response(name, filename="a.txt", settings=uploads)

    changed = settings.model_copy(update={"API_V1_STR": "/api", **update})
    return Kwik(settings=changed, api_router=router)


@pytest.mark.parametrize("how", ["well", "early", "refused", "at the commit", "ignored"])
async def test_a_file_goes_the_way_of_its_row(settings: BaseKwikSettings, uploads: UploadSettings, how: str) -> None:
    """One that is stored stays only with the commit, and one that is deleted goes only with it."""
    kept = await store(uploads)
    app = application(settings, uploads, kept).app

    async with running(app), KwikClient(app) as client:
        deleted = await client.post(f"/api/delete/{how}")
        assert (kept in files_in(uploads)) == (how != "well")
        before = files_in(uploads)
        stored = await client.post(f"/api/store/{how}")

    is_good = how in {"well", "ignored"}
    assert [deleted.is_success, stored.is_success] == [is_good, is_good]
    assert files_in(uploads) == sorted([*before, stored.json()] if how == "well" else before)


async def test_a_file_that_is_missing_is_not_found(settings: BaseKwikSettings, uploads: UploadSettings) -> None:
    """With the code of the error. The header of the download is there with that of the application too."""
    kept = await store(uploads)
    app = application(settings, uploads, kept, ERROR_CODES=True, API_CACHE_CONTROL="no-cache").app

    async with running(app), KwikClient(app) as client:
        found = await client.get(f"/api/file/{kept}")
        missing = await client.get("/api/file/documents/gone")
        refused = await client.get("/api/file/documents/%2e%2e/%2e%2e/secret")

    assert (found.content, found.headers["cache-control"]) == (CONTENT, "no-store")
    assert missing.status_code == HTTPStatus.NOT_FOUND
    assert missing.json() == FILE_NOT_FOUND | {"code": "stored_file_not_found"}
    assert refused.status_code == HTTPStatus.BAD_REQUEST


async def test_a_file_of_a_savepoint(uploads: UploadSettings, real_session: KwikAsyncSession) -> None:
    """The one that was stored in a savepoint that is rolled back goes, and the other stays."""
    first = await store(uploads, real_session)
    savepoint = await real_session.begin_nested()
    await store(uploads, real_session)
    await savepoint.rollback()
    await real_session.commit()

    assert files_in(uploads) == [first]


async def test_nobody_knows_the_end_of_the_commit(
    uploads: UploadSettings, real_session: KwikAsyncSession, loguru_messages: list[str]
) -> None:
    """Both files stay, and the log names them."""
    kept = await store(uploads)
    stored = await store(uploads, real_session)
    await delete_file(kept, session=real_session, settings=uploads)
    backend = await real_session.scalar(text("SELECT pg_backend_pid()"))
    async with real_session.bind.connect() as other:  # type: ignore[union-attr] - the engine
        await other.execute(text("SELECT pg_terminate_backend(:backend, 5000)"), {"backend": backend})

    with pytest.raises(DBAPIError):
        await real_session.commit()
    await real_session.close()

    assert files_in(uploads) == sorted([kept, stored])
    (line,) = [message for message in loguru_messages if "nobody knows whether" in message]
    assert kept in line
    assert stored in line


async def test_a_request_that_is_cancelled(uploads: UploadSettings, real_session: KwikAsyncSession) -> None:
    """Before its commit, whatever it does at that moment: the file goes."""

    async def work(started: asyncio.Event) -> None:
        async with async_session_scope(session=real_session, commit=True) as session:
            await store(uploads, session)
            started.set()
            await session.execute(text("SELECT pg_sleep(5)"))

    started = asyncio.Event()
    request = asyncio.create_task(work(started))
    await started.wait()
    request.cancel()
    with suppress(asyncio.CancelledError):
        await request

    assert files_in(uploads) == []


@pytest.mark.parametrize("has_session", [True, False])
async def test_a_cancellation_while_the_file_gets_its_name(
    uploads: UploadSettings, real_session: KwikAsyncSession, monkeypatch: pytest.MonkeyPatch, *, has_session: bool
) -> None:
    """The thread that renames it goes on, and nobody has the name."""
    request: asyncio.Task[str]
    loop = asyncio.get_running_loop()
    rename = Path.rename

    def cancel_and_rename(path: Path, target: Path) -> Path:
        loop.call_soon_threadsafe(request.cancel)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result()
        return rename(path, target)

    monkeypatch.setattr(Path, "rename", cancel_and_rename)

    async def work() -> str:
        async with async_session_scope(session=real_session) as session:
            return await store(uploads, session if has_session else None)

    request = asyncio.create_task(work())
    with suppress(asyncio.CancelledError):
        await request

    assert files_in(uploads) == []


async def test_a_session_that_is_not_of_kwik(uploads: UploadSettings, real_session: KwikAsyncSession) -> None:
    """Nothing would run the callback, so nothing is written and nothing is deleted."""
    kept = await store(uploads)
    async with AsyncSession(real_session.bind) as other:
        with pytest.raises(TypeError, match="store_file needs a KwikAsyncSession"):
            await store(uploads, other)
        with pytest.raises(TypeError, match="delete_file needs a KwikAsyncSession"):
            await delete_file(kept, session=other, settings=uploads)

    assert files_in(uploads) == [kept]
