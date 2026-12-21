"""The thread-name prefixes the testing client's leak check allows, shared by every version of the fixtures."""

from __future__ import annotations

DEFAULT_ALLOWED_THREAD_PREFIXES = ("AnyIO worker thread", "asyncio_")
"""Threads the async runtime starts on demand and keeps alive between requests."""
