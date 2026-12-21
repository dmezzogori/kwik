"""Shared helpers for the convert tests."""

import json


def symbol_row(name: str, **changes: object) -> str:
    """Return the TOML of a ``[[symbol]]`` row: a coroutine function, with the given keys changed; None drops a key."""
    row: dict[str, object] = {
        "name": name,
        "kind": "function",
        "fate": "coroutine",
        "aliases": [],
        "instance_of": "",
        "bases": [],
        "added_params": [],
        "replacement": "",
        "context_manager": False,
        "blocking": False,
        "note": "",
    } | changes
    # JSON writes the strings, booleans and string lists of a row the way TOML does.
    lines = [f"{key} = {json.dumps(value)}" for key, value in row.items() if value is not None]
    return "\n".join(["[[symbol]]", *lines, ""])
