"""
The API table as the tests read it: the table of 2.0 with the rows of 3.0 laid over it.

Both files are data of `kwik-migrate`, which a source distribution does not have. The table of 2.0 does not change any
more; what 3.0 adds, changes or removes is a row of the file of 3.0.
"""

import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TOOL_ROOT = ROOT / "tools" / "kwik-migrate"
DATA = TOOL_ROOT / "src" / "kwik_migrate" / "data"
TABLE_2_0 = DATA / "kwik_2_0.toml"
TABLE_3_0 = DATA / "kwik_3_0.toml"


def read_table(path: Path) -> dict[str, Any]:
    """Read one file of the table."""
    with path.open("rb") as handle:
        return tomllib.load(handle)


def overlay(table: dict[str, Any], later: dict[str, Any]) -> dict[str, Any]:
    """
    Return `table` with the rows of `later` laid over it.

    A row of `later` replaces the whole row of the same section and `name`, or is added. The rows of the methods of
    SQLAlchemy's classes have no name, and `later` has none of them.
    """
    merged = dict(table)
    for section, rows in later.items():
        by_name = {row["name"]: row for row in table.get(section, [])}
        by_name.update({row["name"]: row for row in rows})
        merged[section] = list(by_name.values())
    return merged


def load_table() -> dict[str, Any]:
    """Read the API table of the code as it is."""
    return overlay(read_table(TABLE_2_0), read_table(TABLE_3_0))
