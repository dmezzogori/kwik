"""
Wire the 2.0 suite into the run while it is built next to the 1.x suite; the swap drops this file.

The 1.x plugin, loaded by the 1.x root conftest, provides sync fixtures under the names of the 2.0 plugin's. The
imports below replace them for the 2.0 suite.
"""

from __future__ import annotations

from kwik._next.testing.fixtures import *  # noqa: F403
from kwik._next.testing.fixtures import _kwik_lifespans, _kwik_shared_users, engine_registry  # noqa: F401
from tests._next.support import *  # noqa: F403
