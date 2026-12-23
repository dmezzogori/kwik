"""The thread-name prefixes that the leak check of the testing client allows."""

from __future__ import annotations

DEFAULT_ALLOWED_THREAD_PREFIXES = ("AnyIO worker thread", "asyncio_")
"""Threads the async runtime starts on demand and keeps alive between requests."""
