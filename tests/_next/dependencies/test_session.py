"""Tests for session dependency injection."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, Mock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from kwik._next.dependencies.session import _get_session

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


class TestGetSession:
    """Test cases for the _get_session function."""

    async def test_get_session_happy_path(self) -> None:
        """Test successful session creation and yielding."""
        # Arrange
        mock_session = MagicMock(spec=AsyncSession)
        mock_session_local = Mock(return_value=mock_session)
        mock_request = Mock()
        mock_request.app.state.SessionLocal = mock_session_local

        # Create a mock async_session_scope that yields the session
        @asynccontextmanager
        async def mock_session_scope(
            *,
            session: AsyncSession,
            commit: bool = False,  # noqa: ARG001
        ) -> AsyncGenerator[AsyncSession, None]:
            yield session

        with patch("kwik._next.dependencies.session.async_session_scope", side_effect=mock_session_scope):
            # Act
            generator = _get_session(mock_request)
            result = await anext(generator)

            # Assert
            assert result is mock_session
            mock_session_local.assert_called_once()
            await generator.aclose()

    async def test_get_session_calls_session_scope_with_commit_true(self) -> None:
        """Test that async_session_scope is called with commit=True."""
        # Arrange
        mock_session = MagicMock(spec=AsyncSession)
        mock_session_local = Mock(return_value=mock_session)
        mock_request = Mock()
        mock_request.app.state.SessionLocal = mock_session_local

        with patch("kwik._next.dependencies.session.async_session_scope") as mock_session_scope:
            # Create a mock context manager
            @asynccontextmanager
            async def mock_context_manager(
                *,
                session: AsyncSession,
                commit: bool = False,  # noqa: ARG001
            ) -> AsyncGenerator[AsyncSession, None]:
                yield session

            mock_session_scope.side_effect = mock_context_manager

            # Act
            generator = _get_session(mock_request)
            await anext(generator)

            # Assert
            mock_session_scope.assert_called_once_with(session=mock_session, commit=True)
            await generator.aclose()

    async def test_get_session_accesses_request_app_state(self) -> None:
        """Test that the function accesses request.app.state.SessionLocal."""
        # Arrange
        mock_session = MagicMock(spec=AsyncSession)
        mock_session_local = Mock(return_value=mock_session)
        mock_request = Mock()
        mock_request.app.state.SessionLocal = mock_session_local

        @asynccontextmanager
        async def mock_session_scope(
            *,
            session: AsyncSession,
            commit: bool = False,  # noqa: ARG001
        ) -> AsyncGenerator[AsyncSession, None]:
            yield session

        with patch("kwik._next.dependencies.session.async_session_scope", side_effect=mock_session_scope):
            # Act
            generator = _get_session(mock_request)
            await anext(generator)

            # Assert - verify that SessionLocal was accessed and called
            assert mock_request.app.state.SessionLocal is mock_session_local
            mock_session_local.assert_called_once()
            await generator.aclose()

    async def test_get_session_missing_session_local_attribute_error(self) -> None:
        """Test behavior when request.app.state.SessionLocal is missing."""
        # Arrange
        mock_request = Mock()
        del mock_request.app.state.SessionLocal  # Remove the attribute

        # Act & Assert
        with pytest.raises(AttributeError):
            _ = [session async for session in _get_session(mock_request)]

    async def test_get_session_session_local_call_raises_exception(self) -> None:
        """Test behavior when SessionLocal() call raises an exception."""
        # Arrange
        mock_session_local = Mock(side_effect=RuntimeError("Database connection failed"))
        mock_request = Mock()
        mock_request.app.state.SessionLocal = mock_session_local

        # Act & Assert
        with pytest.raises(RuntimeError, match="Database connection failed"):
            _ = [session async for session in _get_session(mock_request)]

    async def test_get_session_session_scope_exception_propagates(self) -> None:
        """Test that exceptions from async_session_scope are propagated."""
        # Arrange
        mock_session = MagicMock(spec=AsyncSession)
        mock_session_local = Mock(return_value=mock_session)
        mock_request = Mock()
        mock_request.app.state.SessionLocal = mock_session_local

        @asynccontextmanager
        async def failing_session_scope(
            *,
            session: AsyncSession,  # noqa: ARG001
            commit: bool = False,  # noqa: ARG001
        ) -> AsyncGenerator[AsyncSession, None]:
            msg = "Session scope failed"
            raise RuntimeError(msg)
            yield  # pragma: no cover - unreachable after raise

        with (
            patch("kwik._next.dependencies.session.async_session_scope", side_effect=failing_session_scope),
            pytest.raises(RuntimeError, match="Session scope failed"),
        ):
            _ = [session async for session in _get_session(mock_request)]

    async def test_get_session_is_generator(self) -> None:
        """Test that _get_session returns an async generator."""
        # Arrange
        mock_session = MagicMock(spec=AsyncSession)
        mock_session_local = Mock(return_value=mock_session)
        mock_request = Mock()
        mock_request.app.state.SessionLocal = mock_session_local

        @asynccontextmanager
        async def mock_session_scope(
            *,
            session: AsyncSession,
            commit: bool = False,  # noqa: ARG001
        ) -> AsyncGenerator[AsyncSession, None]:
            yield session

        with patch("kwik._next.dependencies.session.async_session_scope", side_effect=mock_session_scope):
            # Act
            result = _get_session(mock_request)

            # Assert
            assert hasattr(result, "__anext__")
            assert hasattr(result, "__aiter__")
            await result.aclose()

    async def test_get_session_generator_single_yield(self) -> None:
        """Test that the generator yields exactly once."""
        # Arrange
        mock_session = MagicMock(spec=AsyncSession)
        mock_session_local = Mock(return_value=mock_session)
        mock_request = Mock()
        mock_request.app.state.SessionLocal = mock_session_local

        @asynccontextmanager
        async def mock_session_scope(
            *,
            session: AsyncSession,
            commit: bool = False,  # noqa: ARG001
        ) -> AsyncGenerator[AsyncSession, None]:
            yield session

        with patch("kwik._next.dependencies.session.async_session_scope", side_effect=mock_session_scope):
            # Act
            generator = _get_session(mock_request)
            first_yield = await anext(generator)

            # Assert first yield works
            assert first_yield is mock_session

            # Assert second call raises StopAsyncIteration
            with pytest.raises(StopAsyncIteration):
                await anext(generator)
