"""
The calls in tests that run a function for what it raises or warns of: ``pytest.raises(KeyError, load, 1)``.

They call the function and await nothing, so a coroutine function raises nothing there. ``self.assertRaises`` and its
like of ``unittest`` do the same. The function may be in a ``partial``, or a lambda, whose body is the call then.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import libcst

from kwik_migrate.convert.names import PARTIAL
from kwik_migrate.convert.uses import code_of

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwik_migrate.convert.sites import Code, Site
    from kwik_migrate.convert.symbols import SymbolIndex

OF_PYTEST = {"pytest.raises": 1, "pytest.warns": 1, "pytest.deprecated_call": 0}
"""Those of pytest, each with how many arguments come before the function."""
OF_UNITTEST = {
    "assertRaises": ("pytest.raises", 1),
    "assertRaisesRegex": ("pytest.raises", 2),
    "assertWarns": ("pytest.warns", 1),
    "assertWarnsRegex": ("pytest.warns", 2),
}
"""Those of ``unittest``, each with what pytest has for it; the second argument is what the message matches."""


@dataclass(frozen=True)
class Raised:
    """A call that runs ``function`` with the arguments after it; ``instead`` is what a ``with`` enters for the same."""

    site: Site[libcst.Call]
    function: libcst.BaseExpression
    instead: str


def find_raised(code: Code, symbols: SymbolIndex) -> Iterator[Raised]:
    """Yield these calls in the tests of a project."""
    for site in code.calls:
        func = site.node.func
        if site.module not in symbols.test_modules or not isinstance(func, libcst.Attribute | libcst.Name):
            continue
        name = symbols.resolve(func, site.scope) or ""
        method = func.attr.value if isinstance(func, libcst.Attribute) else ""
        is_of_unittest = name not in OF_PYTEST and method in OF_UNITTEST
        if name not in OF_PYTEST and not is_of_unittest:
            continue
        instead, count = OF_UNITTEST[method] if is_of_unittest else (code_of(func), OF_PYTEST[name])
        args = site.node.args[: count + 1]
        if len(args) <= count or any(arg.star or arg.keyword is not None for arg in args):
            continue
        *before, given = (arg.value for arg in args)
        while isinstance(given, libcst.Call) and symbols.resolve(given.func, site.scope) == PARTIAL and given.args:
            given = given.args[0].value
        texts = [code_of(one) for one in before]
        if is_of_unittest and len(texts) > 1:
            texts[1] = f"match={texts[1]}"
        yield Raised(site, given, f"{instead}({', '.join(texts)})")
