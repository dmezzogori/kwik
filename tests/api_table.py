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


def replaced_classes(symbols: list[dict[str, Any]]) -> dict[str, str]:
    """
    Return the path of the new class for each path of a class that is removed and has another class in its place.

    That is the path in the module that defines the new class, which is the longest one: the others are of the packages
    above it.
    """
    classes = [(symbol, (symbol["name"], *symbol["aliases"])) for symbol in symbols if symbol["kind"] == "class"]
    there = {path: paths for symbol, paths in classes if symbol["fate"] != "removed" for path in paths}
    return {
        path: max(there[symbol["replacement"]], key=lambda new: new.count("."))
        for symbol, paths in classes
        if symbol["fate"] == "removed" and symbol["replacement"] in there
        for path in paths
    }


def moved(path: str, classes: dict[str, str]) -> str:
    """Return the path that a class or a method has by `replaced_classes`: its own, unless the class was replaced."""
    owner, _, method = path.rpartition(".")
    return classes.get(path) or (f"{classes[owner]}.{method}" if owner in classes else path)


def overlay(table: dict[str, Any], later: dict[str, Any]) -> dict[str, Any]:
    """
    Return `table` with the rows of `later` laid over it.

    A row of `later` replaces the whole row of the same section and key, or is added. A class that `later` removes, with
    another class in its place, takes the rows of its methods along, so `later` need not have them once more: they get
    the name of the new class, as does what `instance_of` and `bases` say. A row of `later` for such a method wins.
    """
    merged = dict(table)
    for section, rows in later.items():
        by_key = rows_by_key(section, table.get(section, []))
        later_by_key = rows_by_key(section, rows)
        if section == "symbol":
            classes = replaced_classes(list((by_key | later_by_key).values()))
            kept = [
                row
                if key in later_by_key
                else row
                | {
                    "name": moved(row["name"], classes),
                    "instance_of": moved(row["instance_of"], classes),
                    "bases": [moved(base, classes) for base in row["bases"]],
                }
                for key, row in by_key.items()
            ]
            by_key = rows_by_key(section, kept)
        merged[section] = list((by_key | later_by_key).values())
    return merged


def load_table() -> dict[str, Any]:
    """Read the API table of the code as it is."""
    return overlay(read_table(TABLE_2_0), read_table(TABLE_3_0))
