"""Database fixtures of the kwik testing plugin."""

from __future__ import annotations

# The ports of the test databases the fixtures run against; test-side listeners act only on sessions bound to them.
_TEST_DATABASE_PORTS: set[int] = set()
