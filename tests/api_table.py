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


def rows_by_key(section: str, rows: list[dict[str, Any]]) -> dict[str | tuple[str, str], dict[str, Any]]:
    """
    Return the rows of one section of one table by what tells them apart.

    That is the `name`, and the class and the method for the rows of SQLAlchemy's classes, which have no name. Two rows
    of one key raise `ValueError`: the later one would drop the earlier one without a word.
    """
    keyed: dict[str | tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = row["name"] if "name" in row else (row["owner"], row["method"])
        if key in keyed:
            msg = f"two rows of {section} in one table: {key}"
            raise ValueError(msg)
        keyed[key] = row
    return keyed


def overlay(table: dict[str, Any], later: dict[str, Any]) -> dict[str, Any]:
    """
    Return `table` with the rows of `later` laid over it.

    A row of `later` replaces the whole row of the same section and key, or is added.
    """
    merged = dict(table)
    for section, rows in later.items():
        by_key = rows_by_key(section, table.get(section, []))
        by_key.update(rows_by_key(section, rows))
        merged[section] = list(by_key.values())
    return merged


def load_table() -> dict[str, Any]:
    """Read the API table of the code as it is."""
    return overlay(read_table(TABLE_2_0), read_table(TABLE_3_0))
