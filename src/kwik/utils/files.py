"""File handling and storage utilities."""

from pathlib import Path
from uuid import uuid4

import aiofiles
import anyio
from fastapi import UploadFile

from kwik.concurrency import run_blocking
from kwik.exceptions.base import BadRequestError, FileTooLargeError
from kwik.settings import UploadSettings

# Large enough for few reads, and small enough to keep many uploads at once out of memory.
_CHUNK_BYTES = 65536


async def store_file(
    *,
    in_file: UploadFile,
    path: str | None = None,
    settings: UploadSettings | None = None,
    max_size: int | None = None,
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

    Returns:
        tuple: (relative_file_path, file_size_in_bytes)

    Example:
        >>> rel_path, size = await store_file(in_file=upload, path="documents")
        >>> # File stored at {UPLOADS_DIR}/documents/{uuid}
        >>> # Returns: ("documents/{uuid}", file_size)

    Raises:
        BadRequestError: If path contains directory traversal attempts or is invalid
        FileTooLargeError: If the file is larger than the limit (HTTP 413)

    """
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

    try:
        file_size = await _write(in_file, unfinished, max_size)
        await run_blocking(unfinished.rename, out_file_path)
    except BaseException:
        # Nobody learns the name, so nobody else could remove it. Shielded: a cancelled scope would end this too.
        with anyio.CancelScope(shield=True):
            await run_blocking(unfinished.unlink, missing_ok=True)
        raise

    return f"{relative_subpath}/{file_name}" if relative_subpath else file_name, file_size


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
