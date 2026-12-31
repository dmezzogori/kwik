"""The thread-name prefixes that the leak check of the testing client allows."""

DEFAULT_ALLOWED_THREAD_PREFIXES = ("AnyIO worker thread", "asyncio_")
"""Threads the async runtime starts on demand and keeps alive between requests."""
