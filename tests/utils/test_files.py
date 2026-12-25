"""Test suite for kwik.utils.files."""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import anyio
import pytest
from fastapi import UploadFile

from kwik.exceptions import BadRequestError, FileTooLargeError
from kwik.settings import BaseKwikSettings, UploadSettings
from kwik.utils.files import store_file

TEST_CONTENT = b"test content"
TEST_CONTENT_SIZE = len(TEST_CONTENT)
CHUNK = b"x" * 10
MAX_SIZE = 15
DEADLINE_SECONDS = 0.05
UUID_RANDOM_VERSION = 4


@pytest.mark.asyncio
async def test_store_file_default_path() -> None:
    """Test storing a file in the default path."""
    with tempfile.TemporaryDirectory() as temp_dir:
        # Arrange
        settings = BaseKwikSettings(UPLOADS_DIR=temp_dir)
        mock_file = MagicMock(spec=UploadFile)
        mock_file.read = AsyncMock(side_effect=[TEST_CONTENT, b""])
        mock_file.filename = "test.txt"

        # Act
        relative_path, file_size = await store_file(in_file=mock_file, settings=settings)

        # Assert
        assert isinstance(relative_path, str)
        assert file_size == TEST_CONTENT_SIZE
        # Should be just the UUID filename since no subpath
        assert "/" not in relative_path

        # Verify file exists and has correct content
        full_path = Path(temp_dir) / relative_path
        assert full_path.exists()
        assert full_path.read_bytes() == TEST_CONTENT


@pytest.mark.asyncio
async def test_store_file_with_subdirectory() -> None:
    """Test storing a file in a subdirectory."""
    with tempfile.TemporaryDirectory() as temp_dir:
        # Arrange
        settings = BaseKwikSettings(UPLOADS_DIR=temp_dir)
        sub_path = "images"
        mock_file = MagicMock(spec=UploadFile)
        mock_file.read = AsyncMock(side_effect=[TEST_CONTENT, b""])
        mock_file.filename = "test.txt"

        # Act
        relative_path, file_size = await store_file(in_file=mock_file, path=sub_path, settings=settings)

        # Assert
        assert isinstance(relative_path, str)
        assert file_size == TEST_CONTENT_SIZE
        assert relative_path.startswith(f"{sub_path}/")

        # Verify subdirectory was created and file exists
        full_path = Path(temp_dir) / relative_path
        assert full_path.exists()
        assert full_path.parent.name == sub_path
        assert full_path.read_bytes() == TEST_CONTENT


@pytest.mark.asyncio
async def test_store_file_with_nested_subdirectory() -> None:
    """Test storing a file in a nested subdirectory."""
    with tempfile.TemporaryDirectory() as temp_dir:
        # Arrange
        settings = BaseKwikSettings(UPLOADS_DIR=temp_dir)
        sub_path = "images/avatars"
        mock_file = MagicMock(spec=UploadFile)
        mock_file.read = AsyncMock(side_effect=[TEST_CONTENT, b""])
        mock_file.filename = "test.txt"

        # Act
        relative_path, file_size = await store_file(in_file=mock_file, path=sub_path, settings=settings)

        # Assert
        assert isinstance(relative_path, str)
        assert file_size == TEST_CONTENT_SIZE
        assert relative_path.startswith(f"{sub_path}/")

        # Verify nested subdirectory was created and file exists
        full_path = Path(temp_dir) / relative_path
        assert full_path.exists()
        assert str(full_path.parent).endswith("images/avatars")
        assert full_path.read_bytes() == TEST_CONTENT


@pytest.mark.asyncio
async def test_store_file_invalid_path_empty() -> None:
    """Test that an empty path raises a BadRequestError."""
    with tempfile.TemporaryDirectory() as temp_dir:
        settings = BaseKwikSettings(UPLOADS_DIR=temp_dir)
        mock_file = MagicMock(spec=UploadFile)
        with pytest.raises(BadRequestError, match="Invalid path: empty after cleaning"):
            await store_file(in_file=mock_file, path="/", settings=settings)


@pytest.mark.asyncio
async def test_store_file_directory_traversal() -> None:
    """Test that directory traversal is prevented."""
    with tempfile.TemporaryDirectory() as temp_dir:
        settings = BaseKwikSettings(UPLOADS_DIR=temp_dir)
        mock_file = MagicMock(spec=UploadFile)

        # Act & Assert - test various traversal attempts
        with pytest.raises(BadRequestError, match="Invalid path: directory traversal detected"):
            await store_file(in_file=mock_file, path="../../etc", settings=settings)


@pytest.mark.asyncio
async def test_store_file_directory_traversal_with_dots() -> None:
    """Test that directory traversal with different patterns is prevented."""
    with tempfile.TemporaryDirectory() as temp_dir:
        settings = BaseKwikSettings(UPLOADS_DIR=temp_dir)

        # Test various traversal patterns that should be blocked
        dangerous_paths = [
            "../../../etc/passwd",
            "images/../../../etc",
            "valid/../../etc/passwd",
        ]

        for path_attempt in dangerous_paths:
            # Create a fresh mock for each attempt
            mock_file = MagicMock(spec=UploadFile)
            mock_file.read = AsyncMock(side_effect=[TEST_CONTENT, b""])
            with pytest.raises(BadRequestError, match="Invalid path: directory traversal detected"):
                await store_file(in_file=mock_file, path=path_attempt, settings=settings)


@pytest.mark.asyncio
async def test_store_file_safe_paths_allowed() -> None:
    """Test that safe paths with dots are allowed."""
    with tempfile.TemporaryDirectory() as temp_dir:
        settings = BaseKwikSettings(UPLOADS_DIR=temp_dir)

        # These paths should be safe and allowed
        safe_paths = [
            "images/..valid",  # backslash literal in filename is safe on Unix
            "docs/file.name",  # normal path
            "images/icons",  # normal nested path
        ]

        for safe_path in safe_paths:
            mock_file = MagicMock(spec=UploadFile)
            mock_file.read = AsyncMock(side_effect=[TEST_CONTENT, b""])

            # Should not raise an exception
            relative_path, file_size = await store_file(in_file=mock_file, path=safe_path, settings=settings)
            assert file_size == TEST_CONTENT_SIZE
            assert relative_path.startswith(f"{safe_path}/")


@pytest.mark.asyncio
async def test_store_file_backward_compatibility() -> None:
    """Test that the function works without explicit settings parameter."""
    # This creates the default settings internally
    mock_file = MagicMock(spec=UploadFile)
    mock_file.read = AsyncMock(side_effect=[TEST_CONTENT, b""])
    mock_file.filename = "test.txt"

    # Should work without settings parameter (creates default ./uploads)
    relative_path, file_size = await store_file(in_file=mock_file)

    assert isinstance(relative_path, str)
    assert file_size == TEST_CONTENT_SIZE
    assert "/" not in relative_path  # No subpath, just filename

    # Clean up the created ./uploads directory
    uploads_dir = Path("./uploads")
    if uploads_dir.exists():
        shutil.rmtree(uploads_dir)


@pytest.mark.asyncio
async def test_store_file_without_settings_in_production_needs_no_secret_key(
    production_env: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Without settings, store_file reads only the upload settings, so production needs no key (kwik 1.17.0)."""
    production_env.setenv("KWIK_UPLOADS_DIR", str(tmp_path))
    mock_file = MagicMock(spec=UploadFile)
    mock_file.read = AsyncMock(side_effect=[TEST_CONTENT, b""])

    relative_path, file_size = await store_file(in_file=mock_file)

    assert file_size == TEST_CONTENT_SIZE
    assert (tmp_path / relative_path).read_bytes() == TEST_CONTENT


@pytest.mark.asyncio
async def test_store_file_chunk_size_performance() -> None:
    """Test that large files are handled with 64KB chunks."""
    # Create a larger test content to verify chunking behavior
    large_content = b"x" * (128 * 1024)  # 128KB content
    expected_size = len(large_content)

    with tempfile.TemporaryDirectory() as temp_dir:
        settings = BaseKwikSettings(UPLOADS_DIR=temp_dir)
        mock_file = MagicMock(spec=UploadFile)

        # Simulate chunked reading: 64KB + 64KB + empty
        chunk_size = 65536  # 64KB
        mock_file.read = AsyncMock(side_effect=[large_content[:chunk_size], large_content[chunk_size:], b""])
        mock_file.filename = "large_test.bin"

        # Act
        relative_path, file_size = await store_file(in_file=mock_file, settings=settings)

        # Assert
        assert file_size == expected_size
        full_path = Path(temp_dir) / relative_path
        assert full_path.exists()
        assert full_path.stat().st_size == expected_size


class TestStoreFile:
    """Uploads get random names and a size limit."""

    @staticmethod
    def _upload(*chunks: bytes) -> MagicMock:
        """Build an upload that yields ``chunks`` and then ends."""
        upload = MagicMock(spec=UploadFile)
        upload.read = AsyncMock(side_effect=[*chunks, b""])
        return upload

    @pytest.mark.asyncio
    async def test_file_name_is_a_random_uuid(self) -> None:
        """The stored name is a UUID4, which reveals neither the host nor the time."""
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = BaseKwikSettings(UPLOADS_DIR=temp_dir)

            relative_path, _ = await store_file(in_file=self._upload(CHUNK), settings=settings)

            assert UUID(relative_path).version == UUID_RANDOM_VERSION

    @pytest.mark.asyncio
    async def test_oversized_file_is_refused_and_removed(self) -> None:
        """A file over the limit raises a 413 error and leaves nothing behind."""
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = BaseKwikSettings(UPLOADS_DIR=temp_dir, UPLOADS_MAX_BYTES=MAX_SIZE)

            with pytest.raises(FileTooLargeError):
                await store_file(in_file=self._upload(CHUNK, CHUNK), settings=settings)

            assert list(Path(temp_dir).iterdir()) == []

    @pytest.mark.asyncio
    async def test_limit_zero_accepts_any_size(self) -> None:
        """A limit of zero switches the check off."""
        with tempfile.TemporaryDirectory() as temp_dir:
            settings = BaseKwikSettings(UPLOADS_DIR=temp_dir)

            _, size = await store_file(in_file=self._upload(CHUNK, CHUNK), settings=settings, max_size=0)

            assert size == len(CHUNK) * 2


def failing_upload(error: BaseException) -> MagicMock:
    """Build an upload whose connection ends after the first chunk."""
    upload = MagicMock(spec=UploadFile)
    upload.read = AsyncMock(side_effect=[CHUNK, error])
    return upload


@pytest.mark.parametrize("error", [OSError("the disk is full"), asyncio.CancelledError()], ids=["error", "cancelled"])
async def test_an_upload_that_ends_early_leaves_nothing(tmp_path: Path, error: BaseException) -> None:
    """Nobody learns the name of what was written, so nobody could remove it."""
    settings = UploadSettings(UPLOADS_DIR=str(tmp_path))

    with pytest.raises(type(error)):
        await store_file(in_file=failing_upload(error), path="documents", settings=settings)

    assert [found for found in tmp_path.rglob("*") if found.is_file()] == []


async def test_a_deadline_during_an_upload_leaves_nothing(tmp_path: Path) -> None:
    """The file goes also when AnyIO cancels everything that follows."""
    chunks = iter([CHUNK])
    upload = MagicMock(spec=UploadFile)

    async def read(_: int) -> bytes:
        for chunk in chunks:
            return chunk
        await anyio.sleep_forever()
        return b""

    upload.read = read

    with anyio.move_on_after(DEADLINE_SECONDS) as scope:
        await store_file(in_file=upload, settings=UploadSettings(UPLOADS_DIR=str(tmp_path)))

    assert scope.cancelled_caught
    assert list(tmp_path.iterdir()) == []


async def test_a_file_has_its_name_only_when_it_is_whole(tmp_path: Path) -> None:
    """Whoever looks into the directory meanwhile can tell an unfinished one."""
    seen: list[list[str]] = []
    upload = MagicMock(spec=UploadFile)

    async def read(_: int) -> bytes:
        seen.append([found.suffix for found in tmp_path.iterdir()])
        return CHUNK if len(seen) == 1 else b""

    upload.read = read

    name, _ = await store_file(in_file=upload, settings=UploadSettings(UPLOADS_DIR=str(tmp_path)))

    assert seen == [[".part"]] * 2
    assert [found.name for found in tmp_path.iterdir()] == [name]


@pytest.mark.parametrize(
    ("path", "directory"),
    [("a/../b", "b/"), (".", ""), ("a//b", "a/b/"), ("./a", "a/"), ("/a/b/", "a/b/"), ("a/b/..", "a/")],
)
async def test_the_path_that_is_returned_finds_the_file(tmp_path: Path, path: str, directory: str) -> None:
    """It is that of the place, whatever way the caller has described it."""
    upload = MagicMock(spec=UploadFile)
    upload.read = AsyncMock(side_effect=[CHUNK, b""])

    stored, _ = await store_file(in_file=upload, path=path, settings=UploadSettings(UPLOADS_DIR=str(tmp_path)))

    assert (tmp_path / stored).read_bytes() == CHUNK
    assert stored.removesuffix(Path(stored).name) == directory


async def test_the_file_system_is_not_touched_on_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow disk holds up the request, and not every other one."""
    threads: set[int] = set()
    make_directory = Path.mkdir

    def mkdir(self: Path, *args: object, **kwargs: object) -> None:
        threads.add(threading.get_ident())
        make_directory(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    upload = MagicMock(spec=UploadFile)
    upload.read = AsyncMock(side_effect=[CHUNK, b""])

    await store_file(in_file=upload, path="a", settings=UploadSettings(UPLOADS_DIR=str(tmp_path / "uploads")))

    assert threads
    assert threading.get_ident() not in threads
