"""Store the files that clients upload, and find, serve and delete them by the name that they got."""

from __future__ import annotations

import errno
import os
import re
import stat
from dataclasses import dataclass
from mimetypes import guess_type
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Final
from uuid import uuid4

import aiofiles
import anyio
from fastapi.responses import FileResponse

from kwik.concurrency import run_blocking
from kwik.database import _kwik_session, after_commit, after_rollback
from kwik.exceptions.base import BadRequestError, FileTooLargeError, StoredFileNotFoundError
from kwik.logging import logger
from kwik.settings import UploadSettings

if TYPE_CHECKING:
    from fastapi import UploadFile
    from sqlalchemy.ext.asyncio import AsyncSession

# Large enough for few reads, and small enough to keep many uploads at once out of memory.
_CHUNK_BYTES = 65536
# How the file system says that there is no file of a name: none, a file as a directory, a loop of links, a long name.
_NO_FILE: Final = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG})
# A media type with its parameters, in the characters that a header can have (RFC 9110).
_MEDIA_TYPE: Final = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+/[!#$%&'*+.^_`|~0-9A-Za-z-]+[ \t]*(;[ -~]*)?")
_UNKNOWN_TYPE: Final = "application/octet-stream"
# The longest name of a download, in characters: a proxy refuses an answer whose headers are too long.
_LONGEST_NAME: Final = 255
_LONGEST_SUFFIX: Final = 20
# What a browser shows without running a script of the file, or loading what it names.
_SHOWN: Final = frozenset(
    {
        *(f"image/{kind}" for kind in ("avif", "gif", "jpeg", "png", "webp")),
        *(f"audio/{kind}" for kind in ("aac", "flac", "mp4", "mpeg", "ogg", "wav", "webm", "x-wav")),
        *(f"video/{kind}" for kind in ("mp4", "ogg", "quicktime", "webm")),
        "application/pdf",
        "text/plain",
    }
)


@dataclass(frozen=True, slots=True)
class _Removal:
    """The removal of a file, for a callback of a session: `subject` is what a warning says of it."""

    path: Path
    subject: str

    def __call__(self) -> None:
        """Remove the file, or the link to one. What is gone, a directory and a link to one are left alone."""
        try:
            if not self.path.is_dir():
                self.path.unlink()
        except OSError as error:
            if error.errno not in _NO_FILE:
                raise


async def store_file(
    *,
    in_file: UploadFile,
    path: str | None = None,
    settings: UploadSettings | None = None,
    max_size: int | None = None,
    session: AsyncSession | None = None,
) -> tuple[str, int]:
    """
    Store uploaded file to filesystem and return relative path and size.

    Stores an uploaded file to the filesystem under a random (UUID4) filename, which prevents
    conflicts and cannot be guessed. Files are read and written in 64KB chunks to handle large
    files efficiently without loading them entirely into memory. A file larger than the limit
    is removed again and refused.

    Args:
        in_file: The uploaded file object from FastAPI
        path: Optional subdirectory path within uploads dir (e.g., "images" creates uploads/images)
        settings: Optional upload settings; a ``BaseKwikSettings`` is one. Defaults to
            ``UploadSettings()`` read from the environment, which needs no secret key.
        max_size: Largest accepted size in bytes; defaults to ``settings.UPLOADS_MAX_BYTES``.
            ``0`` accepts any size.
        session: The session that writes the row of the file. The file is removed again when the transaction of the
            session ends without a commit, as `kwik.database.after_rollback` says.

    Returns:
        tuple: (relative_file_path, file_size_in_bytes)

    Example:
        >>> rel_path, size = await store_file(in_file=upload, path="documents")
        >>> # File stored at {UPLOADS_DIR}/documents/{uuid}
        >>> # Returns: ("documents/{uuid}", file_size)

    Raises:
        BadRequestError: If path contains directory traversal attempts or is invalid
        FileTooLargeError: If the file is larger than the limit (HTTP 413)
        TypeError: If the session is not a ``KwikAsyncSession``

    """
    if session is not None:
        _kwik_session(session, needed_by="store_file")
    # Read only the upload settings: the full BaseKwikSettings would require the secret key.
    if settings is None:
        settings = UploadSettings()

    if max_size is None:
        max_size = settings.UPLOADS_MAX_BYTES

    target_dir, relative_subpath = await run_blocking(_make_target_directory, settings.UPLOADS_DIR, path)

    # Random filename: unique, and not guessable (uuid1 would embed the host MAC and the time)
    file_name = str(uuid4())
    out_file_path = target_dir / file_name
    # The file gets its name when it is whole
    unfinished = target_dir / f"{file_name}.part"
    name = f"{relative_subpath}/{file_name}" if relative_subpath else file_name

    try:
        file_size = await _write(in_file, unfinished, max_size)
        if session is not None:
            # Before the file has its name: a cancellation would otherwise come between the two.
            after_rollback(session, _Removal(out_file_path, name))
        await run_blocking(unfinished.rename, out_file_path)
    except BaseException:
        # Nobody learns the name, so nobody else could remove it. Shielded: a cancelled scope would end this too.
        with anyio.CancelScope(shield=True):
            await run_blocking(unfinished.unlink, missing_ok=True)
            await run_blocking(out_file_path.unlink, missing_ok=True)
        raise

    return name, file_size


def _make_target_directory(uploads_dir: str, path: str | None) -> tuple[Path, str]:
    """
    Make the directory for a file, and return it with its path in the uploads directory, empty for that one itself.

    Raises:
        BadRequestError: If `path` is empty or leads out of the uploads directory.

    """
    base_uploads_dir = Path(uploads_dir).resolve()
    target_dir = base_uploads_dir
    if path is not None:
        clean_path = path.strip("/").strip("\\")
        if not clean_path:
            msg = "Invalid path: empty after cleaning"
            raise BadRequestError(msg)
        target_dir = (base_uploads_dir / clean_path).resolve()
        if not target_dir.is_relative_to(base_uploads_dir):
            msg = "Invalid path: directory traversal detected"
            raise BadRequestError(msg)
    target_dir.mkdir(parents=True, exist_ok=True)
    relative = target_dir.relative_to(base_uploads_dir)
    return target_dir, "" if relative == Path() else relative.as_posix()


async def _write(in_file: UploadFile, target: Path, max_size: int) -> int:
    """
    Copy an upload to `target` in chunks, and return its size.

    Raises:
        FileTooLargeError: If the file is larger than `max_size`, unless that is 0.

    """
    file_size = 0
    async with aiofiles.open(target, "wb") as out_file:
        while content := await in_file.read(_CHUNK_BYTES):
            file_size += len(content)
            if max_size and file_size > max_size:
                raise FileTooLargeError(detail=f"File exceeds the maximum size of {max_size} bytes")
            await out_file.write(content)
    return file_size


async def find_file(name: str, *, settings: UploadSettings | None = None) -> Path:
    """
    Return the path of a file that `store_file` has stored, by the name that it returned.

    Links inside of the uploads directory are followed, and may not lead out of it, as for `store_file`. Whether whoever
    asks may have the file is for the caller to say.

    Raises:
        BadRequestError: If the name is empty or leads out of the uploads directory
        StoredFileNotFoundError: If there is no such file (HTTP 404); a directory is none
        PermissionError: If the process may not read it

    """
    path, _ = await run_blocking(_look_up, settings or UploadSettings(), name)
    return path


async def file_response(
    name: str,
    *,
    filename: str,
    media_type: str | None = None,
    inline: bool = False,
    settings: UploadSettings | None = None,
) -> FileResponse:
    """
    Return the response that sends a stored file to be saved as `filename`.

    For example::

        @manuals_router.get("/{manual_id}/file")
        async def download_manual(manual_id: int, context: UserContext) -> FileResponse:
            manual = await crud_manuals.get_if_exist(entity_id=manual_id, context=context)
            return await file_response(manual.path, filename=manual.title)

    The browser gets the type as it is said, looks for no other in the content (``nosniff``), and keeps no copy
    (``Cache-Control: no-store``). For another ``Cache-Control`` set the header of the response.

    Args:
        name: The name that `store_file` returned
        filename: What the file is called for the client. It may be the name that the uploader gave: the part after the
            last slash counts, up to 255 characters with its ending.
        media_type: The type of the file, by default the one that `filename` suggests. It may be what the uploader said:
            one that is no media type becomes ``application/octet-stream``.
        inline: Let the browser show the file, if it is an image, a PDF, a plain text, a sound or a video. A file that
            could run a script in your origin, such as HTML or SVG, is saved all the same.
        settings: As for `store_file`

    Raises:
        BadRequestError: As `find_file`
        StoredFileNotFoundError: As `find_file`; the log gets a warning with the name

    """
    try:
        path, status = await run_blocking(_look_up, settings or UploadSettings(), name)
    except StoredFileNotFoundError:
        logger.warning("The stored file {!r} is missing. Answered with 404", name)
        raise
    # A lone surrogate, which no header can have, becomes a question mark.
    filename = re.split(r"[/\\]", filename)[-1].encode(errors="replace").decode() or "file"
    if len(filename) > _LONGEST_NAME:
        suffix = PurePath(filename).suffix
        # The ending says what the file is. A longer one is none, but a point in the name.
        suffix = suffix if len(suffix) <= _LONGEST_SUFFIX else ""
        filename = filename[: _LONGEST_NAME - len(suffix)] + suffix
    if media_type is None:
        media_type = guess_type(filename)[0] or _UNKNOWN_TYPE
    if _MEDIA_TYPE.fullmatch(media_type) is None:
        media_type = _UNKNOWN_TYPE
    is_shown = inline and media_type.partition(";")[0].strip().lower() in _SHOWN
    return FileResponse(
        path,
        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
        media_type=media_type,
        filename=filename,
        stat_result=status,
        content_disposition_type="inline" if is_shown else "attachment",
    )


async def delete_file(
    name: str, *, session: AsyncSession | None = None, settings: UploadSettings | None = None
) -> None:
    """
    Delete a file that `store_file` has stored. One that is gone already is no error.

    With the session that deletes the row of the file, the file goes once that has committed, and stays when it is
    rolled back. Without a session it goes at once.

    Raises:
        BadRequestError: If the name is empty or leads out of the uploads directory, with a session too
        TypeError: If the session is not a ``KwikAsyncSession``

    """
    if session is not None:
        _kwik_session(session, needed_by="delete_file")
    try:
        path = await run_blocking(_path_of, settings or UploadSettings(), name)
    except StoredFileNotFoundError:
        return
    removal = _Removal(path, name)
    if session is None:
        await run_blocking(removal)
    else:
        after_commit(session, removal)


def _path_of(settings: UploadSettings, name: str) -> Path:
    """
    Return the path of a name in the uploads directory, whether there is a file or not.

    Raises:
        BadRequestError: If the name is empty or leads out, by itself or by a link
        StoredFileNotFoundError: If it leads into a loop of links

    """
    base = Path(settings.UPLOADS_DIR).resolve()
    path = base / name
    msg = "Invalid path"
    # Not even one that leads back in: a route may allow a name by what it begins with.
    if ".." in PurePath(name).parts:
        raise BadRequestError(msg)
    try:
        resolved = path.resolve()
    except ValueError:
        raise BadRequestError(msg) from None
    except (OSError, RuntimeError):
        # A name that is too long, or a loop, for which Python 3.12 has a RuntimeError.
        raise StoredFileNotFoundError from None
    if base not in resolved.parents:
        raise BadRequestError(msg)
    return path


def _look_up(settings: UploadSettings, name: str) -> tuple[Path, os.stat_result]:
    """
    Return the path and the status of a stored file.

    Raises:
        BadRequestError: As `_path_of`
        StoredFileNotFoundError: If there is no file
        PermissionError: If the process may not read it, for whoever runs the application to put right

    """
    path = _path_of(settings, name)
    try:
        status = path.stat()
    except OSError as error:
        if error.errno not in _NO_FILE:
            raise
        raise StoredFileNotFoundError from None
    if not stat.S_ISREG(status.st_mode):
        raise StoredFileNotFoundError
    if not os.access(path, os.R_OK):
        # Now, and not when a response has begun: the client would take a part of it for the file.
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
    return path, status
