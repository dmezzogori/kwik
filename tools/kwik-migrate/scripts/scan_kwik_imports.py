"""
Print the dotted kwik names an application imports, sorted and without duplicates.

`scan_kwik_imports.py PATH...` reads every `.py` file under each PATH (a file or a directory). `import kwik.x` gives
`kwik.x`; `from kwik.x import a, b` gives `kwik.x.a` and `kwik.x.b`. Relative imports and other packages are ignored.
Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

PACKAGE = "kwik"
SKIPPED_DIRECTORIES = frozenset({"__pycache__", "node_modules", "site-packages"})


def is_kwik(module: str) -> bool:
    """Return whether a module name is `kwik` or under it."""
    return module == PACKAGE or module.startswith(f"{PACKAGE}.")


def source_files(path: Path) -> list[Path]:
    """Return the Python files under `path`, or `path` itself when it is a file."""
    if path.is_file():
        return [path]
    return sorted(
        candidate
        for candidate in path.rglob("*.py")
        if not any(part.startswith(".") or part in SKIPPED_DIRECTORIES for part in candidate.relative_to(path).parts)
    )


def imported_names(tree: ast.AST) -> set[str]:
    """Return the kwik names a module tree imports."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names if is_kwik(alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and is_kwik(node.module):
            names.update(node.module if alias.name == "*" else f"{node.module}.{alias.name}" for alias in node.names)
    return names


def scan(paths: list[Path], errors: list[str] | None = None) -> list[str]:
    """
    Return the sorted, unique kwik names imported by the Python files under `paths`.

    A file that does not parse is skipped; its message is appended to `errors` when given, else it is raised.
    """
    names: set[str] = set()
    for path in paths:
        for file in source_files(path):
            try:
                names |= imported_names(ast.parse(file.read_bytes(), filename=str(file)))
            except (SyntaxError, ValueError) as error:
                if errors is None:
                    raise
                errors.append(f"{file}: {error}")
    return sorted(names)


def main(argv: list[str] | None = None) -> int:
    """Print the names; a file that does not parse is reported on stderr and makes the exit status 1."""
    parser = argparse.ArgumentParser(description="Print the dotted names an application imports from kwik.")
    parser.add_argument("paths", nargs="+", type=Path, metavar="PATH")
    arguments = parser.parse_args(argv)

    errors: list[str] = []
    names = scan(arguments.paths, errors)
    for name in names:
        print(name)
    for message in errors:
        print(message, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
