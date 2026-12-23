"""
Tests that cross the ways to keep a table of functions with those to fill it and to read it.

Each case has a reader that awaits what it takes out of the table, and a second one. When that one does not await, the
functions keep their entry, whatever the way from the table to it is. When it does, the entry may only stay where it is
not certain that the second reader has that table.
"""

import re
from bisect import bisect
from itertools import product
from pathlib import Path

import pytest

from .conftest import analyse_, project
from .snippets import LOAD

HELD = {
    "in the class body": ("class Bus(<base>):\n    items = <new>\n", ""),
    "declared in the class body": ("class Bus(<base>):\n    items: dict = <new>\n", ""),
    "in the constructor": ("class Bus(<base>):\n    def __init__(self): self.items = <new>\n", ""),
    "declared, and in the constructor": (
        "class Bus(<base>):\n    items: dict\n    def __init__(self): self.items = <new>\n",
        "",
    ),
    "in a field": ("@dataclass\nclass Bus(<base>):\n    items: dict = field(default_factory=lambda: <new>)\n", ""),
    "in a base": ("class Has:\n    items = <new>\nclass Bus(Has, <base>):\n    name = 1\n", ""),
    "in the constructor of a base": (
        "class Has:\n    def __init__(self): self.items = <new>\nclass Bus(Has, <base>):\n    name = 1\n",
        "",
    ),
    "from its maker": ("class Bus(<base>):\n    def __init__(self, items=None): self.items = items or <new>\n", ""),
    "in the module": ("TABLE = <new>\nclass Bus(<base>):\n    items = TABLE\n", "TABLE"),
    "in the module, for the constructor": (
        "TABLE = <new>\nclass Bus(<base>):\n    def __init__(self): self.items = TABLE\n",
        "TABLE",
    ),
    "in the module, for the maker": (
        "TABLE = <new>\nclass Bus(<base>):\n    def __init__(self, items=TABLE): self.items = items\n",
        "TABLE",
    ),
    "in another class": ("class Has:\n    items = <new>\nclass Bus(<base>):\n    items = Has.items\n", "Has.items"),
}
"""A class with a table that is its attribute ``items``, and the name by which it is filled when that is another one."""
FILLED = {
    "by an item": ("{}", "{'a': load}", "<t>['a'] = fn", "<await><t>['a']()"),
    "by setdefault": ("{}", "{'a': load}", "<t>.setdefault('a', fn)", "<await><t>.get('a')()"),
    "by update": ("{}", "{'a': load}", "<t>.update(a=fn)", "for x in <t>.values(): <await>x()"),
    "by append": ("[]", "[load]", "<t>.append(fn)", "for x in <t>: <await>x()"),
    "by extend": ("[]", "[load]", "<t>.extend([fn])", "x = <t>[0]; <await>x()"),
    "by a row": ("{}", "{'a': [load]}", "<t>.setdefault('a', []).append(fn)", "[<await>x() for x in <t>['a']]"),
    "by a pair": ("[]", "[('a', load)]", "<t>.append(('a', fn))", "for _, x in <t>: <await>x()"),
    "under another name": ("{}", "{'a': load}", "x = <t>; x['a'] = fn", "x = <t>; <await>x['a']()"),
    "by an object": ("{}", "{'a': Spec(load)}", "<t>['a'] = Spec(fn)", "<await><t>['a'].run()"),
    "by a row of objects": (
        "[]",
        "[Spec(run=load)]",
        "<t>.append(Spec(run=partial(fn)))",
        "for x in <t>: <await>x.run()",
    ),
}
"""A new table, one with the function in it, how a function is put in ``<t>``, and how it is called from there."""
AWAITING = {
    "it awaits": "<take>",
    "a function does": "await wait_for(<t>['a'])",
    "it asks": "x = <t>['a']\n        if iscoroutinefunction(x): await x()\n        else: x()",
}
"""The reader that is right, with what it does in the place of the usual call."""
IN_CLASS = {
    "its class": "    <def> now(self):\n        {self.items}\n",
    "a method of its class": "    @classmethod\n    <def> now(cls):\n        {cls.items}\n",
    "its class, by the type": "    <def> now(self):\n        {type(self).items}\n",
    "its class, by a property": (
        "    @property\n    def every(self): return self.items\n    <def> now(self):\n        {self.every}\n"
    ),
}
"""The other readers: what is in braces is the table that one takes a function out of, and calls it."""
IN_BASE = {
    "a base": "class Go:\n    <def> now(self):\n        {self.items}\n",
    "a base that declares it": "class Go:\n    items: dict\n    <def> now(self):\n        {self.items}\n",
    "a base, by the type": "class Go:\n    <def> now(self):\n        {type(self).items}\n",
    "a method of a base": "class Go:\n    @classmethod\n    <def> now(cls):\n        {cls.items}\n",
    "an object that is known as a base": "class Go: ...\n<def> now(bus: Go):\n    {bus.items}\n",
    "an object that is known as a base of a library": "from vendor import Go\n<def> now(bus: Go):\n    {bus.items}\n",
}
SUB = "class Sub(Bus):\n    <def> now(self):\n        "
NOW = "class Now:\n    <def> now(self):\n        "
BEHIND = {
    "a subclass": f"{SUB}{{self.items}}\n",
    "a subclass, by super": f"{SUB}{{super().items}}\n",
    "a subclass, by the type": f"{SUB}{{type(self).items}}\n",
    "a subclass, by its class": f"{SUB}{{self.__class__.items}}\n",
    "a method of a subclass": "class Sub(Bus):\n    @classmethod\n    <def> now(cls):\n        {cls.items}\n",
    "a subclass of a subclass": f"class Mid(Bus): ...\n{SUB.replace('Bus', 'Mid')}{{self.items}}\n",
    "a mixin": f"{NOW}{{self.items}}\nclass Both(Bus, Now): ...\n",
    "a mixin that comes first": f"{NOW}{{self.items}}\nclass Both(Now, Bus): ...\n",
    "a mixin, by the type": f"{NOW}{{type(self).items}}\nclass Both(Bus, Now): ...\n",
    "the class": "<def> now():\n    {Bus.items}\n",
    "a subclass by its name": "class Sub(Bus): ...\n<def> now():\n    {Sub.items}\n",
    "the type of the object": "<def> now():\n    {type(BUS).items}\n",
    "the object": "<def> now():\n    {BUS.items}\n",
    "an object with a type": "<def> now(bus: Bus):\n    {bus.items}\n",
    "an object that a function gives": "def give(): return BUS\n<def> now():\n    {give().items}\n",
    "an object that is not known": "<def> now(bus):\n    {bus.items}\n",
    "an object that is not known, by its type": "<def> now(bus: Any):\n    {bus.items}\n",
    "a class that is not known": "<def> now(bus: type[Bus]):\n    {bus.items}\n",
    "the type of one that is not known": "<def> now(bus):\n    {type(bus).items}\n",
    "an attribute that is not known": (
        "class Hub:\n    def __init__(self, bus): self.bus = bus\n    <def> now(self):\n        {self.bus.items}\n"
    ),
    "the state of the application": "<def> now(request: Request):\n    {request.app.state.bus.items}\n",
    "getattr": "<def> now(bus):\n    {getattr(bus, 'items')}\n",
    "getattr of the object": "<def> now():\n    {getattr(BUS, 'items')}\n",
    "getattr of the class": "<def> now():\n    {getattr(Bus, 'items')}\n",
    "a variable of the module": "EVERY = BUS.items\n<def> now():\n    {EVERY}\n",
    "a function that gets it": "<def> use(every):\n    {every}\n<def> now():\n    <await>use(BUS.items)\n",
    "a library that gets the table": "made(BUS.items)\n",
    "a library that gets the object": "made(BUS)\n",
    "a library that gets a list": "made([BUS])\n",
    "a library that gets the class": "made(Bus)\n",
    "a library that gets a subclass": "class Sub(Bus): ...\nmade(Sub)\n",
    "a library that gets another object": "class Sub(Bus): ...\nmade(Sub())\n",
}
READERS = {**IN_CLASS, **IN_BASE, **BEHIND, "nothing": ""}
UNCERTAIN = {name for name in READERS if "not known" in name or "getattr" in name or "a library" in name} | {
    *("its class, by a property", "an object that a function gives", "the state of the application"),
}
"""The readers of which nothing says that they have that table, or that it goes nowhere from there."""
OF_THE_CLASS = {"in the class body", "declared in the class body", "in a base"}
"""Where the class itself has the table, so that a class method can fill it."""
START = (
    "from dataclasses import dataclass, field\nfrom functools import partial\nfrom inspect import iscoroutinefunction\n"
    "from typing import Any\nfrom fastapi import Request\nfrom kwik.crud import crud_users\nfrom vendor import made\n"
    "async def wait_for(fn): await fn()\n"
)
SPEC = "@dataclass\nclass Spec:\n    run: object\n"
PUT_BY = ("a decorator", "a class method", "hand", "a loop", "the table itself")
OWN_NAMES = "BUS|Both|Bus|EVERY|Go|HUB|Has|Hub|Mid|Now|Spec|Sub|TABLE|bus|every|fn|give|items|load|now|on|run|use|x"
CASES = [
    case
    for case in product(HELD, FILLED, PUT_BY, AWAITING)
    if (case[2] != "a class method" or case[0] in OF_THE_CLASS) and (case[3] == "it awaits" or case[1] == "by an item")
]
Case = tuple[str, str, str, str]
PART = 13
"""Each reader is crossed with one of so many cases, others for each one; all of them take minutes."""


def is_unseen(case: Case, reader: str) -> bool:
    """Tell whether a case is known to have no entry: a library gets a table that is written with such objects."""
    return "object" in case[1] and case[2] == "the table itself" and reader == "a library that gets the table"


def registry(case: Case, reader: str, *, is_awaited: bool) -> str:
    """Return the code of a registry, a reader that is right, and a second one."""
    held, filled, by, awaiting = case
    (new, written, put, take), (cls, table) = FILLED[filled], HELD[held]
    other = re.sub(r"\{(.+?)\}", lambda found: take.replace("<t>", found[1]), READERS[reader])
    other = other.replace("<await>", "await " * is_awaited).replace("<def>", "async def" if is_awaited else "def")
    base = "object" if reader not in IN_BASE else "Go"
    cls = cls.replace("<base>", base).replace("<new>", written if by == "the table itself" else new)
    if by in {"a decorator", "a class method"}:
        own = "cls" if by == "a class method" else "self"
        cls += "    @classmethod\n" * (own == "cls") + f"    def on({own}, fn):\n"
        cls += f"        {put.replace('<t>', table or f'{own}.items')}\n        return fn\n"
    first = AWAITING[awaiting].replace("<take>", take.replace("<await>", "await "))
    cls += f"    async def go(self):\n        {first.replace('<t>', table or 'self.items')}\n"
    given = {"a decorator": f"@BUS.on\n{LOAD}", "a class method": f"@Bus.on\n{LOAD}"}
    by_name = put.replace("<t>", table or "BUS.items")
    given |= {"hand": f"{LOAD}{by_name.replace('fn', 'load')}\n", "a loop": f"{LOAD}for fn in (load,): {by_name}\n"}
    before = LOAD * (by not in given) + other * (reader in IN_BASE)
    after = given.get(by, "") + other * (reader in BEHIND)
    return f"{SPEC}{before}{cls}{other * (reader in IN_CLASS)}BUS = Bus()\n{after}"


def reported(path: Path, reader: str, cases: list[Case], *, is_awaited: bool) -> set[Case]:
    """Return those of some cases that have an entry; each has names of its own, in one module."""
    source, starts = START, []
    for n, case in enumerate(cases):
        starts.append(source.count("\n") + 1)
        source += re.sub(rf"\b({OWN_NAMES})\b", rf"\g<1>{n}", registry(case, reader, is_awaited=is_awaited))
    found = analyse_(path, project(path, {"src/app/m.py": source}))
    assert found.to_async >= {f"app.m.load{n}" for n in range(len(cases))}
    return {cases[bisect(starts, entry.line) - 1] for entry in found.entries}


def part_for(reader: str) -> list[Case]:
    """Return the cases for a reader."""
    return CASES[[*READERS].index(reader) % PART :: PART]


@pytest.mark.parametrize("reader", [name for name in READERS if name != "nothing"])
def test_a_second_reader_that_does_not_await(tmp_path: Path, reader: str) -> None:
    """The functions of the registry have their entry, whatever the way to it is."""
    cases = [case for case in part_for(reader) if not is_unseen(case, reader)]
    assert set(cases) - reported(tmp_path, reader, cases, is_awaited=False) == set()


def is_certain(case: Case, reader: str) -> bool:
    """Tell whether all that is done with the table of a case is followed, from the class that has it."""
    held, filled, by, _ = case
    is_own = held in {*OF_THE_CLASS, "in the constructor", "in a field", "in the constructor of a base"}
    is_own = is_own and (held, by) != ("in a field", "the table itself")  # it is in a lambda
    is_lost = (held, by) == ("in a base", "a class method") or (held, reader) == (
        "in a field",
        "a function that gets it",
    )
    return is_own and not is_lost and filled != "under another name"


@pytest.mark.parametrize("reader", [name for name in READERS if name not in UNCERTAIN])
def test_a_second_reader_that_awaits(tmp_path: Path, reader: str) -> None:
    """There is nothing to do when it is known that the reader has that table: the entry goes."""
    cases = [case for case in part_for(reader) if is_certain(case, reader)]
    assert reported(tmp_path, reader, cases, is_awaited=True) == set()


@pytest.mark.parametrize("filled", FILLED)
@pytest.mark.parametrize(
    "reader",
    [
        "class Other(Has):\n    <def> now(self):\n        {self.items}\n",
        "class Other(Has):\n    @classmethod\n    <def> now(cls):\n        {cls.items}\n",
        "class Other(Has): ...\n<def> now():\n    {Other.items}\n",
        "<def> now():\n    {Has.items}\n",
        "<def> now(has: Has):\n    {has.items}\n",
    ],
)
def test_a_table_that_another_class_has_too(tmp_path: Path, filled: str, reader: str) -> None:
    """What is in the body of a class is shared by all that derive from it."""
    take = FILLED[filled][3]
    for is_awaited in (False, True):
        code = re.sub(r"\{(.+?)\}", lambda found: take.replace("<t>", found[1]), reader)
        code = code.replace("<await>", "await " * is_awaited).replace("<def>", "async def" if is_awaited else "def")
        case = ("in a base", filled, "a decorator", "it awaits")
        source = START + registry(case, "nothing", is_awaited=True) + code
        path = tmp_path / str(is_awaited)
        found = analyse_(path, project(path, {"src/app/m.py": source}))
        is_known = filled != "under another name"
        assert [entry.code for entry in found.entries] == ["CV022" if is_known else "CV011"] * (
            not is_awaited or not is_known
        )


BUS = registry(("in the constructor", "by an item", "a decorator", "it awaits"), "nothing", is_awaited=True)


@pytest.mark.parametrize(
    ("reader", "text"),
    [
        (
            "def now(page):\n    return page.items\n",
            "; `app.m.now` uses the `items` of an object that may have it, in line {}",
        ),
        ("def now():\n    made(BUS)\n", "; `app.m.now` gives it, or what it is kept in, to other code in line {}"),
        (
            "def now():\n    made(BUS.items)\n",
            "; `app.m.now` gives it, or what it is kept in, to other code in line {}",
        ),
        (
            "def now():\n    BUS.items['a']()\n",
            "; `app.m.now` calls what is kept there without awaiting, in line {}",
        ),
    ],
)
def test_the_place_that_keeps_the_entry_of_a_decorator(tmp_path: Path, reader: str, text: str) -> None:
    """The entry names the call that is not right, or says what else may take the function out of the table."""
    source = f"{START}{BUS}{reader}"
    [entry] = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": source})).entries
    assert entry.message.endswith("what calls it from there must await it" + text.format(source.count("\n")))


KEPT = f"{START}{SPEC}ALL = {{}}\ndef on(fn):\n    ALL['a'] = Spec(fn)\n    return fn\n@on\n{LOAD}"
KEPT += "async def go(): await ALL['a'].run()\n"
IN_LOOP = f"{START}{SPEC}{LOAD}ALL = {{}}\nfor fn in (load,): ALL['a'] = Spec(fn)\n"
IN_LOOP += "async def go(): await ALL['a'].run()\n"


@pytest.mark.parametrize(
    ("reader", "count"),
    [
        ("", 0),
        ("def now(spec): spec.run()\n", 1),
        ("def now(spec: Any): spec.run()\n", 1),
        ("def now(spec): getattr(spec, 'run')()\n", 1),
        ("def one(spec): spec.run()\ndef now():\n    for spec in ALL.values(): one(spec)\n", 1),
        ("def now(spec: Spec): spec.run()\n", 1),
        ("class Now:\n    def now(self): self.run()\nclass Both(Spec, Now): ...\nBOTH = Both(1)\n", 0),
        ("async def now(spec): await spec.run()\n", 0),
        ("async def now(spec: Any): await spec.run()\n", 0),
        ("def now(spec): return spec.name, spec.start()\n", 0),
        ("made(ALL)\n", 1),
    ],
)
def test_an_object_in_a_table_that_has_the_function(tmp_path: Path, reader: str, count: int) -> None:
    """What calls it from there may have the object from anywhere: an object without a type may be that one."""
    for name, start in {"decorator": KEPT, "loop": IN_LOOP}.items():
        path = tmp_path / name
        found = analyse_(path, project(path, {"src/app/m.py": f"{start}{reader}"}))
        assert len(found.entries) == count, name


HAND = f"{START}{LOAD}class Bus:\n    items = {{}}\n    async def go(self): await self.items['a']()\n"


@pytest.mark.parametrize(
    "put",
    [
        "for fn in (load,): Bus.items[fn.__name__] = fn\n",
        "for name, fn in {'a': load}.items(): Bus.items[name] = fn\n",
        "for name, fn in [('a', load)]: Bus.items[name] = fn\n",
        "ALL = {'a': load}\nBus.items.update(ALL)\n",
        "def setup(functions):\n    for fn in functions: Bus.items['a'] = fn\nsetup([load])\n",
        "Bus.items.update({name: fn for name, fn in [('a', load)]})\n",
    ],
)
@pytest.mark.parametrize("holder", ["bus", "getattr(bus, 'items')"])
def test_a_function_from_another_table(tmp_path: Path, put: str, holder: str) -> None:
    """It is in both of them, and an object without a type may have the second one."""
    reader = f"def now(bus): {holder}{'' if 'getattr' in holder else '.items'}['a']()\n"
    found = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": f"{HAND}{put}{reader}"}))
    assert [entry.code for entry in found.entries] == ["CV011"]


OWN_TABLE = "class {}(Go):\n    items = {{'a': {}}}\n"


@pytest.mark.parametrize("base", ["class Go:\n", "class Go:\n    items: dict\n"])
def test_a_base_that_calls_from_the_tables_of_others(tmp_path: Path, base: str) -> None:
    """The entry names the base, and goes when that awaits."""
    more = LOAD.replace("load", "more")
    tables = OWN_TABLE.format("One", "load") + OWN_TABLE.format("Two", "more")
    for is_awaited in (False, True):
        now = (
            "    async def now(self): await self.items['a']()\n"
            if is_awaited
            else "    def now(self): self.items['a']()\n"
        )
        path = tmp_path / str(is_awaited)
        source = f"{START}{LOAD}{more}{base}{now}{tables}"
        entries = analyse_(path, project(path, {"src/app/m.py": source})).entries
        line = next(n for n, text in enumerate(source.splitlines(), 1) if "def now" in text)
        text = f"`app.m.Go.now` calls what is in it without awaiting, in line {line}"
        assert [(entry.code, text in entry.message) for entry in entries] == [("CV022", True)] * 2 * (not is_awaited)


def test_two_classes_with_tables_of_their_own(tmp_path: Path) -> None:
    """One that is not awaited says nothing of the other, which has another base."""
    more = LOAD.replace("load", "more")
    tables = OWN_TABLE.format("One", "load") + "    async def now(self): await self.items['a']()\n"
    tables += OWN_TABLE.format("Two", "more") + "    def now(self): self.items['a']()\n"
    source = f"{START}{LOAD}{more}class Go: ...\n{tables}"
    [entry] = analyse_(tmp_path, project(tmp_path, {"src/app/m.py": source})).entries
    assert ("`app.m.more`" in entry.message, "`app.m.load`" in entry.message) == (True, False)
