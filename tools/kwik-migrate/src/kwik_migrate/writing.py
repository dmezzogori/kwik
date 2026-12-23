"""Writing the files that a command rewrites: all of them, or none."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING

from kwik_migrate.interrupts import signals_held

if TYPE_CHECKING:
    from pathlib import Path


class WriteError(Exception):
    """The files were not written; the message says why, and which of them are not as they were before."""


def _read(path: Path) -> bytes | None:
    """Return what a file holds, None when it cannot be read or is gone."""
    try:
        return path.read_bytes()
    except OSError:
        return None


@dataclass(frozen=True)
class Rewrites:
    """The new content of some files, of which nothing is written yet."""

    parsed: dict[Path, bytes]
    """What each of them held when it was read."""
    converted: dict[Path, bytes]
    """What each of them is to hold."""

    def write(self) -> None:
        """
        Write all the files, or none.

        Raises:
            WriteError: If a file is not as it was read, or cannot be written. Those written before it have their bytes
                back then, unless the message names them.

        """
        with signals_held():
            for path, data in self.parsed.items():
                if _read(path) != data:
                    msg = f"{path} changed while the command ran; no file was changed; run it again"
                    raise WriteError(msg)
            path = None
            try:
                for path, data in self.converted.items():
                    path.write_bytes(data)
            except BaseException as exc:
                left = self._restore()
                if not left and not isinstance(exc, OSError | KeyboardInterrupt):
                    raise
                reason = "interrupted" if isinstance(exc, KeyboardInterrupt) else repr(exc)
                if isinstance(exc, OSError) and exc.strerror:
                    reason = exc.strerror
                state = f"not restored: {', '.join(left)}" if left else "no file was changed"
                msg = f"cannot write {path}: {reason}; {state}"
                raise WriteError(msg) from exc

    def _restore(self) -> list[str]:
        """Give every file its bytes back, and return those that cannot have them, each with its state."""
        left = []
        for path, data in self.parsed.items():
            if _read(path) != data:
                with suppress(OSError):
                    path.write_bytes(data)
                found = _read(path)
                if found != data:
                    left.append(f"{path} ({'converted' if found == self.converted[path] else 'damaged'})")
        return left
