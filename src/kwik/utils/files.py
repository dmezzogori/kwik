"""File handling and storage utilities."""

from pathlib import Path
from uuid import uuid4

import aiofiles
from fastapi import UploadFile

from kwik.exceptions.base import BadRequestError, FileTooLargeError
from kwik.settings import UploadSettings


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

    # Base uploads directory from settings
    base_uploads_dir = Path(settings.UPLOADS_DIR).resolve()

    # Ensure base uploads directory exists
    base_uploads_dir.mkdir(parents=True, exist_ok=True)

    # Handle optional subdirectory path with security validation
    target_dir = base_uploads_dir
    relative_subpath = ""

    if path is not None:
        # Clean the path and ensure it's relative
        clean_path = path.strip("/").strip("\\")
        if not clean_path:
            msg = "Invalid path: empty after cleaning"
            raise BadRequestError(msg)

        # Construct the target path using pathlib
        potential_path = base_uploads_dir / clean_path

        try:
            # Resolve the path and check it's within the base directory
            resolved_path = potential_path.resolve()
            resolved_path.relative_to(base_uploads_dir.resolve())
            target_dir = resolved_path
            relative_subpath = clean_path
        except ValueError as e:
            msg = "Invalid path: directory traversal detected"
            raise BadRequestError(msg) from e

        # Create subdirectory structure if it doesn't exist
        target_dir.mkdir(parents=True, exist_ok=True)

    # Random filename: unique, and not guessable (uuid1 would embed the host MAC and the time)
    file_name = str(uuid4())
    out_file_path = target_dir / file_name

    # Build relative path for return value
    relative_file_path = f"{relative_subpath}/{file_name}" if relative_subpath else file_name

    # Track file size during streaming
    file_size = 0

    # Stream file content in 64KB chunks to handle large files efficiently
    chunk_size = 65536  # 64KB
    too_large = False
    async with aiofiles.open(out_file_path, "wb") as out_file:
        # Read first chunk
        content = await in_file.read(chunk_size)
        file_size += len(content)

        # Continue reading and writing chunks until file is complete
        while content:
            if max_size and file_size > max_size:
                too_large = True
                break
            await out_file.write(content)
            content = await in_file.read(chunk_size)
            file_size += len(content)

    if too_large:
        out_file_path.unlink(missing_ok=True)
        raise FileTooLargeError(detail=f"File exceeds the maximum size of {max_size} bytes")

    return relative_file_path, file_size
