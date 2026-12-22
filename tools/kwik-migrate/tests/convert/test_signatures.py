"""Tests for whether a call can be one of a function, and for the parameters that are known by name alone."""

import inspect
from pathlib import Path

import libcst
import pytest
from kwik_migrate.convert import names
from kwik_migrate.convert.manifest import Manifest
from kwik_migrate.convert.resolve import method_of
from kwik_migrate.convert.signatures import KWIK, SESSION, fits, of_function, of_kwik, of_session, read
from sqlalchemy.orm import Session

from .conftest import project
from .kwik_1_18 import PARAMETERS

MEMORY = "kwik.auth.memory.InMemoryAuthSessionStore"
SESSION_CLASS = "AsyncSession"
OPTIONAL = f"{names.STORE_PROTOCOL}.revoke_user"
"""The method that a store may lack."""


def call(source: str) -> libcst.Call:
    """Return the call in ``source``."""
    node = libcst.parse_expression(source)
    assert isinstance(node, libcst.Call)
    return node


@pytest.mark.parametrize(
    ("parameters", "good", "bad"),
    [
        ("", ["f()", "f(*x)", "f(**x)"], ["f(1)", "f(a=1)"]),
        ("a", ["f(1)", "f(a=1)", "f(*x)", "f(**x)"], ["f()", "f(1, 2)", "f(b=1)", "f(1, a=1)", "f(1, b=1)"]),
        ("a, b=...", ["f(1)", "f(1, 2)", "f(1, b=2)", "f(b=1, a=2)"], ["f(b=1)", "f(1, 2, 3)", "f(1, 2, b=3)"]),
        ("*, a, b=...", ["f(a=1)", "f(a=1, b=2)", "f(**x)", "f(b=1, **x)"], ["f('key')", "f()", "f(b=1)", "f(*x)"]),
        ("a, /, b", ["f(1, 2)", "f(1, b=2)", "f(*x, b=2)"], ["f(a=1, b=2)", "f(b=2, **x)", "f(b=2)"]),
        ("a, /, **k", ["f(1)", "f(1, a=2)", "f(1, b=2)"], ["f(a=1)", "f(1, 2)"]),
        ("*a", ["f()", "f(1, 2, 3)", "f(*x)"], ["f(a=1)", "f(1, b=2)"]),
        ("a, *b, c", ["f(1, c=2)", "f(1, 2, 3, c=4)", "f(*x, c=1)"], ["f(1, 2)", "f(c=1)"]),
        ("**k", ["f()", "f(a=1, b=2)"], ["f(1)"]),
        # ``*x`` fills the parameters in their order, and none after one that is passed by name.
        (
            "a, b, c",
            ["f(*x)", "f(1, *x)", "f(*x, c=1)", "f(*x, b=1, **y)", "f(*x, 3)"],
            ["f(*x, b=1)", "f(1, 2, 3, 4)"],
        ),
    ],
)
def test_calls_that_fit(parameters: str, good: list[str], bad: list[str]) -> None:
    """A call fits when Python can bind its arguments, whatever is in those that are unpacked."""
    assert [source for source in [*good, *bad] if fits(call(source), read(parameters))] == good


def test_the_object_of_a_method_is_not_an_argument(tmp_path: Path) -> None:
    """The first parameter of a method is left out, unless the method is a static one."""
    source = (
        "class C:\n    def a(self, x): ...\n    @classmethod\n    def b(cls, x): ...\n"
        "    @staticmethod\n    def c(x): ...\n    def d(*args): ...\ndef e(x): ...\n"
    )
    symbols = project(tmp_path, {"src/app/m.py": source})
    found = {name: [p.name for p in of_function(info)] for name, info in symbols.functions.items()}
    assert found == {
        "app.m.C.a": ["x"],
        "app.m.C.b": ["x"],
        "app.m.C.c": ["x"],
        "app.m.C.d": ["args"],
        "app.m.e": ["x"],
    }


def test_every_coroutine_of_the_table_has_its_parameters() -> None:
    """No coroutine of the packaged API table lacks its parameters, and no other name has some."""
    manifest = Manifest.load()
    assert {symbol.name for symbol in manifest.symbols.values() if symbol.fate == "coroutine"} == set(KWIK)
    [(protocol, methods)] = manifest.protocols.items()
    assert protocol == names.STORE_PROTOCOL
    assert {f"{MEMORY}.{method}" for method in methods} <= set(KWIK)
    assert of_kwik("kwik.crud.autocrud.AutoCRUD.get") == read("*, entity_id, context")
    assert of_kwik("acme.crud.fetch") is None


def test_the_parameters_are_those_of_kwik() -> None:
    """The parameters are the ones of kwik 1.18, and a store of its protocol has those of the store in memory."""
    of_protocol = {name for name in PARAMETERS if name.startswith(names.STORE_PROTOCOL)}
    assert {name: written for name, written in PARAMETERS.items() if name not in of_protocol} == KWIK
    described = {name: KWIK[name.replace(names.STORE_PROTOCOL, MEMORY)] for name in of_protocol}
    assert {name for name, written in described.items() if PARAMETERS[name] != written} == {OPTIONAL}


def test_the_parameters_are_those_of_sqlalchemy() -> None:
    """
    The methods are those that become coroutines and that a sync session has too, with the parameters it takes.

    Those that begin a transaction give a context manager, which ``method_of`` tells from a coroutine.
    """
    kinds = {
        inspect.Parameter.POSITIONAL_ONLY: "positional_only",
        inspect.Parameter.POSITIONAL_OR_KEYWORD: "positional",
        inspect.Parameter.KEYWORD_ONLY: "keyword_only",
        inspect.Parameter.VAR_KEYWORD: "var_keyword",
    }
    manifest = Manifest.load()
    methods = {method for owner, method in manifest.session_methods if owner == SESSION_CLASS}
    awaited = {method for method in methods if method_of(SESSION_CLASS, method, manifest).awaitable}
    assert set(SESSION) == {method for method in awaited if hasattr(Session, method)}
    for method in SESSION:
        written = inspect.signature(getattr(Session, method)).parameters.values()
        public = [p for p in written if p.name != "self" and not p.name.startswith("_")]
        expected = [(p.name, kinds[p.kind], p.default is not p.empty) for p in public]
        assert [(p.name, p.kind, p.has_default) for p in of_session(method) or ()] == expected, method
    assert of_session("stream") is None
