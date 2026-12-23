"""The 1.x module of the test client: it has no names in 2.0, and an import from it says what to use instead."""

from __future__ import annotations

from typing import TYPE_CHECKING

from kwik._removed_names import removed_names
from kwik.testing import fixtures as _package

if not TYPE_CHECKING:
    __getattr__ = removed_names(
        __name__,
        {name: f"{_package.__name__}.{name}" for name in _package.__all__}
        | dict.fromkeys(("WorkerClient", "WorkerClientRegistry", "_kwik_worker_clients")),
    )
    # For `import *`, which asks for each of these names and so gets the error. Without it, it would import nothing.
    __all__ = _package.__all__
