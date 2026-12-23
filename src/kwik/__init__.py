"""
Kwik - A modern, batteries-included web framework for building RESTful backends with Python.

Kwik is built on FastAPI and provides an opinionated, business-oriented API for rapid development.
It is asynchronous: endpoints, dependencies and CRUD operations are coroutines.

The testing module provides enhanced testing utilities for Kwik applications. It needs `pip install "kwik[testing]"`:
    from kwik.testing import Scenario, IdentityAwareTestClient
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

from .api.api import api_router
from .applications import Kwik, run

if TYPE_CHECKING:
    from types import ModuleType

    from . import testing as testing
else:
    # Not for type checkers, which would take every other name for one that the module has.
    def __getattr__(name: str) -> ModuleType:
        """Import the testing module on first use: it needs the packages of the extra `testing`."""
        if name == "testing":
            return import_module(f"{__name__}.testing")
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)


# Without `testing`: `from kwik import *` works in an installation without the extra.
__all__ = ["Kwik", "api_router", "run"]
