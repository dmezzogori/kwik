"""Tests for the dependencies that only compute."""

from pathlib import Path

import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.purity import is_pure

from .conftest import build, project
from .snippets import convert_files

HEADER = (
    "import enum, functools, http, os, time\nfrom collections.abc import Iterable, Sequence\n"
    "from dataclasses import dataclass\nfrom datetime import date, datetime, time as clock, timedelta, tzinfo\n"
    "from decimal import Decimal\nfrom uuid import UUID\n"
    "from functools import partial\nfrom typing import Annotated, Any, Literal, Optional, Union\nimport requests\n"
    "from fastapi import Depends, FastAPI, HTTPException, Request, status\nfrom kwik.crud import crud_users\n"
    "from kwik.security import get_password_hash\nfrom pydantic import BaseModel\n"
    "from vendor import LOCK, Outside, deco, other\n"
    "NAMES = ['a']\nMAX = 100\nSHORT = ('a', -1)\nDAY = timedelta(days=1)\nROWS = []\nFILE = open('x')\n"
    "GEN = (requests.get(u) for u in ['x'])\nTOTAL: int = other()\n"
    """
class A:
    kind = 'a'
    def __init__(self, x: int):
        self.x = x
        self.any = helper
    @property
    def y(self) -> int:
        return self.x
    @property
    def slow(self):
        return open(self.x)
    def z(self):
        return self.y
    def w(self):
        return self.z()
class Base:
    size: int
    def __init__(self):
        self.size = 1
    def load(self) -> int:
        return 1
class Sub(Base):
    @property
    def size(self):
        return open('x')
    def load(self):
        return open('x')
class Lazy:
    n: int
    def __init__(self):
        pass
    def __getattr__(self, name):
        return open(name)
class Slow:
    def __init__(self):
        time.sleep(1)
class New:
    def __new__(cls):
        return open('x')
    def __init__(self):
        pass
class Dropped:
    def __init__(self):
        pass
    def __del__(self):
        open('x')
class Descriptor:
    def __init__(self):
        pass
    def __get__(self, *_):
        return open('x')
class Holder:
    d = Descriptor()
    def __init__(self):
        pass
class Made(metaclass=Outside):
    n: int
    def __init__(self):
        pass
@deco
class Wrapped:
    n: int
    def __init__(self):
        pass
class Twice:
    n: int
    def __init__(self):
        pass
class Twice:
    n: int
    def __init__(self):
        open('x')
class Pair:
    def __init__(self, given):
        self.left, self.right = given
class Child(Outside):
    n: int
    def __init__(self):
        pass
class Color(str, enum.Enum):
    RED = 'red'
    BLUE = 'blue'
class Shade(enum.Enum):
    DARK = 1
    @property
    def slow(self):
        return open('x')
class Page(BaseModel):
    skip: int = 0
    color: Color = Color.RED
    owner: A
    rest: Any = None
class Computed(BaseModel):
    skip: int = 0
    @property
    def slow(self):
        return open('x')
class Node(BaseModel):
    size: int
    parent: 'Node | None' = None
class Counted:
    @classmethod
    def made(cls):
        cls.count = 1
        return cls.count
@dataclass
class Point:
    x: int
    y: 'list[int]'
class Special:
    n: int
    def __init__(self):
        pass
"""
    + "".join(
        f"    def __{name}__(self, *args):\n        return requests.get('u')\n"
        for name in ("iter", "str", "len", "add", "getitem", "bool", "eq", "contains", "hash", "format", "neg")
    )
    + "def helper(x):\n    return x\ndef blocks(x):\n    return requests.get(x)\n"
    "def count(x: int) -> int:\n    return x + 1\ndef twice(x):\n    return helper(helper(x))\n"
    "def again(x: int):\n    return again(x - 1) if x else twice(x)\n"
    "async def later():\n    return 1\ndef numbers():\n    yield 1\ndef get_a() -> A:\n    return A(1)\n"
    "@deco\ndef decorated(x):\n    return x\ndef rebound(x):\n    return x\nrebound = deco(rebound)\n"
    "def either(x):\n    return open(x)\ndef either(x):\n    return x\n"
    "def get_base() -> Base:\n    return Sub()\nloaded = get_base().load\n"
    "CURRENT = MAX\ndef change(x):\n    global CURRENT\n    CURRENT = x\n"
)


def is_pure_body(tmp_path: Path, body: str, parameters: str = "x: int, u") -> bool:
    """Tell whether a function with these parameters is pure; nothing says what ``u`` is."""
    symbols = project(tmp_path, {"src/app/m.py": f"{HEADER}def f({parameters}):\n    {body}\n"})
    return is_pure(symbols.functions["app.m.f"], symbols, symbols.manifest, Config.load(tmp_path))


PURE = [
    "return x + 1",
    "return (u, [u], {'u': u})",
    "return u is None or u is not x",
    "raise HTTPException(status_code=404, detail='x', headers={'a': 'b'}) from None",
    "return twice(x)",
    "return count(count(x))",
    "return max(x, 2), sum([x]), len('a'), round(1.5)",
    "return {'x': int(x), 'y': [x], 'u': u}, helper(u), [u] is u",
    "return -x, not x, x and u, 1 if x else u, x in (1, 2), 0 < x <= 5",
    "return (x, 2)[0], 'abc'[x:], {1, x}, b'a' + bytes([x]), 'a' f'{x}'",
    "return MAX, ROWS, CURRENT",
    "return min(x, MAX), f'{MAX}', x if x > MAX else -MAX",
    "if x > MAX:\n        raise HTTPException(http.HTTPStatus.NOT_FOUND, f'over {MAX}')\n    return x",
    "return Decimal(x) * 2, str(timedelta(seconds=x))",
    "'''Say what it does.'''\n    a = b = x\n    c: int = a * 2\n    return f'{b}', c + a",
    "x = x + 1\n    return x * 2",
    "if not x:\n        raise HTTPException(404, f'no {x!r:>{x}}')\n    raise ValueError(x)",
    "if x == 1:\n        pass\n    elif x > 5:\n        return\n    else:\n        raise ValueError\n    return x",
]
COMPUTING = [
    "return {'x': int(x), 'y': [*range(x)], 'u': u}",
    "if not x:\n        raise HTTPException(status.HTTP_404_NOT_FOUND, f'no {x!r:>{x}}')\n    raise ValueError(u)",
    "return timedelta(seconds=x) + DAY",
    "return again(x)",
    "return count(count(x)) + 1",
    "return A(x).z(), A(x).w()",
    "return A(x).y + A(x).x",
    "return get_a().y",
    "return A(x), A(x).kind, A(x).any, A.kind",
    "return str(A(x)), f'{A(x)}', A(x) == A(x), bool(A(x))",
    "return sorted([x, 2], key=helper)",
    "return sorted([x, 2], key=lambda y: -y)",
    "return list(map(str, [x])), list(map(count, [x])), [*filter(None, [x])]",
    "return [count(y) for y in range(x) if y]",
    "return {y: z for y in [x] for z in (y, 1)}, {y for y in [x]}, any(y for y in [x])",
    "yield x",
    "for y in range(x):\n        x += y\n    else:\n        x = 0\n    return x",
    "while x > 1:\n        x = x // 2\n        if x == 5:\n            break\n    return x",
    "a, (b, *c) = x, (1, 2)\n    return a + b + len(c)",
    "try:\n        x = int('1')\n    except (ValueError, TypeError):\n        x = 0\n    finally:\n        return x",
    "a = {}\n    a['x'] = x\n    a.update({'y': 1})\n    return a.get('x', 1) + x",
    "a = [x]\n    a.append(2)\n    a.sort(key=count)\n    return a[0], a[0:x], a[-1]",
    "return x.real, 'a'.join(['b']), str.upper('a'), 'a,b'.split(',')[0]",
    "return min(x, MAX) if x in SHORT else MAX + TOTAL",
    "return Color.RED, Color.RED.value, Color.RED == 'red', http.HTTPStatus.OK",
    "return Decimal(x) * 2, datetime.now().year",
    "return partial(count, x), partial(count, u)",
    "assert x, 'none'\n    return (y := x) + y",
    "assert x\n    return -x, not x, x and 1",
    "try:\n        return int('1')\n    except:\n        return 0",
    "return ValueError(x)",
    "x += 1\n    return x",
    "return [*[x]], {**{'x': x}}, max(*[x, 1])",
    "...",
    "raise",
    "raise ValueError(u)",
]
NOT_PURE = [
    # an object that nothing is known of: any use of it may run code
    *(f"return {use}" for use in ("u.quota", "u.strip()", "[r for r in u]", "str(u)", "f'{u}'", "len(u)", "u + 1")),
    *(f"return {use}" for use in ("1 + u", "u[1]", "'a'[u]", "1 if u else 2", "not u", "u or 1", "-u", "u == 1")),
    *(
        f"return {use}"
        for use in ("1 in u", "u in [1]", "{u}", "{u: 1}", "[*u]", "{**u}", "u()", "count(*u)", "(y := u).z")
    ),
    *(f"return {use}" for use in ("next(u)", "getattr(u, 'name')", "hasattr(u, 'name')", "isinstance(u, int)")),
    *(f"return {use}" for use in ("getattr(x, 'real')", "'a'.join(u)", "[1].index(u)", "sorted([u])", "str([u])")),
    "if u:\n        pass",
    "while u:\n        pass",
    "assert u",
    "for y in u:\n        pass",
    "a, b = u",
    "u.x = 1",
    "u[1] = 1",
    "a = {}\n    a['x'] = u\n    return str(a)",
    "a = []\n    a.append(u)\n    return str(a)",
    "a = 1\n    a = u\n    return a + 1",
    "a = []\n    a.append(A(x))\n    return a[0].slow",
    "return sorted([x], key=lambda y, z=blocks(1): y)",
    "a = u\n    a += 1",
    "x = u\n    return x + 1",
    "if x:\n        a = u\n    else:\n        a = 1\n    return a + 1",
    "a = [u]\n    return str(a)",
    "u.x: int = 1",
    "len = u\n    return len([x])",
    *(f"return {use}" for use in ("helper(u) + 1", "(x and u) + 1", "(1 if x else u) + 1", "x is u < 1", "x[u]")),
    "return f'{x:{u}}'",
    "return str({1: u})",
    # what is known, and runs code of the project that blocks, or that is not known
    "return blocks(x)",
    "return [blocks(y) for y in [x]]",
    "return A(x).slow",
    "return A(x).any.name",
    "return A(x).nothing",
    "return Slow()",
    "return New()",
    "return Dropped()",
    "return Holder().d",
    "return Child().n",
    "return made.n",
    "return wrapped.n",
    "return twice.n",
    "return pair.left + 1",
    "return Lazy().n",
    "return Shade.DARK.slow",
    "return base.size",
    "return base.load()",
    "return special.n, str(special)",
    *(f"return {use}" for use in ("[*special]", "f'{special}'", "len(special)", "special + 1", "special[1]")),
    *(f"return {use}" for use in ("1 if special else 2", "special == 1", "1 in special", "{special}", "-special")),
    # in every part of a statement
    "a = blocks(x)\n    return x",
    "a: int = blocks(x)\n    return x",
    "if x:\n        pass\n    else:\n        blocks(x)",
    "if x:\n        pass\n    elif blocks(x):\n        pass",
    "for y in [x]:\n        pass\n    else:\n        blocks(x)",
    "while x:\n        blocks(x)",
    "try:\n        pass\n    finally:\n        blocks(x)",
    "try:\n        pass\n    except ValueError:\n        blocks(x)",
    "try:\n        pass\n    except blocks(x):\n        pass",
    "try:\n        pass\n    except ValueError:\n        pass\n    else:\n        blocks(x)",
    "assert x, blocks(x)",
    "raise ValueError from blocks(x)",
    "return later()",
    "return Counted.made()",
    "return decorated(x)",
    "return rebound(x)",
    "return either(x)",
    "return loaded()",
    "raise u",
    "raise ExceptionGroup('x', u)",
    "raise Slow",
    "raise Slow()",
    "raise Outside(x)",
    # what is outside the project
    "return open(x)",
    "print(x)",
    "time.sleep(x)",
    "return get_password_hash(x)",
    "return crud_users.sort(x)",
    "return other(x)",
    "return LOCK.name",
    "return os.environ['x']",
    # a function that is given to something
    "return list(map(requests.get, ['u']))",
    "return list(filter(os.path.exists, ['u']))",
    "return sorted(['a'], key=os.path.getsize)",
    "return max(['a'], key=blocks)",
    "['a'].sort(key=os.path.getsize)",
    "return next(iter(partial(time.sleep, 1), None))",
    "return next(map(open, ['a']))",
    "return next(map(Slow, ['a']))",
    "return next(map(u, ['a']))",
    "return next(map(lambda y: open(y), ['a']))",
    "return sorted(['a'], key=lambda y: u.z)",
    "return partial(blocks, x)",
    "return partial(requests.get, x)",
    "return partial(u, x)",
    "return helper(requests.get)",
    "return helper(blocks)",
    "return (lambda y: helper(y))(x)",
    # what is made elsewhere, and may have anything in it
    "return next(GEN)",
    "for line in FILE:\n        pass",
    "for line in numbers():\n        pass",
    "return next(numbers())",
    "return [str(row) for row in ROWS]",
    "return NAMES[0]",
    # statements that run more than they show
    "with LOCK:\n        return x",
    "class Inner:\n        y = requests.get('u')",
    "class Inner:\n        y = 1",
    "import app.other",
    "global MAX\n    MAX = x",
    "@deco\n    def inner(): ...",
    "def inner(y=blocks(1)): ...",
    "match x:\n        case 1:\n            pass",
    "del u.x",
    "yield from [x]",
]


@pytest.mark.parametrize("body", PURE)
def test_what_is_pure(tmp_path: Path, body: str) -> None:
    """It works on constants and on parameters with a plain type, and hands on the others."""
    assert is_pure_body(tmp_path, body)


@pytest.mark.parametrize("body", COMPUTING)
def test_what_computes_in_another_way(tmp_path: Path, body: str) -> None:
    """It stays ``def``, which is right too: only the plainest code is read."""
    assert not is_pure_body(tmp_path, body)


@pytest.mark.parametrize("body", NOT_PURE)
def test_what_is_not_proven_to_be_pure(tmp_path: Path, body: str) -> None:
    """It may run code that waits, also without a call: with a property or a special method."""
    objects = "base: Base, special: Special, made: Made, wrapped: Wrapped, twice: Twice, pair: Pair"
    assert not is_pure_body(tmp_path, body, f"x: int, u, {objects}")


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        *((name, True) for name in ("int", "bool", "bytes", "str | None", "'float'", "int | 'str | None'")),
        *((name, True) for name in ("datetime", "timedelta | None", "Decimal", "date", "clock", "UUID")),
        *((name, True) for name in ("Optional[int]", "Union[int, str]", "Annotated[int, Depends(other)]")),
        *((name, False) for name in ("list[str]", "dict[str, list[int]]", "Color", "tuple[int, ...]", "tzinfo")),
        *((name, False) for name in ("Literal['a', 1]", "A", "A | None", "Point", "Computed", "Node", "set[Color]")),
        *(
            (name, False)
            for name in ("Any", "object", "list", "list[A]", "dict[str, Any]", "Sequence[int]", "Special", "Page")
        ),
        *((name, False) for name in ("Iterable[int]", "type[int]", "Outside", "int | A", "Union[int, A]")),
        *((name, False) for name in ("Child", "Request", "list[u]")),
    ],
)
def test_what_an_annotation_proves(tmp_path: Path, annotation: str, expected: bool) -> None:  # noqa: FBT001
    """Numbers, texts, times and None are plain, also in a union; nothing else is."""
    assert is_pure_body(tmp_path, "return f'{x}'", f"x: {annotation}") is expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("return page.skip + 1, page.color == 'red', page.owner.y", False),
        ("return page.rest", False),
        ("return page.rest.name", False),
        ("return page.owner.slow", False),
        ("return point.x + point.y[0]", False),
        ("return computed.skip + 1", False),
        ("return computed.slow", False),
        ("page.skip = 1", False),
        ("return sum(rest) + options['a']", True),
        ("return page.model_dump()", False),
    ],
)
def test_the_attributes_of_a_model(tmp_path: Path, body: str, expected: bool) -> None:  # noqa: FBT001
    """An attribute may be a property, and none is read; the values of ``*rest`` and ``**options`` are parameters."""
    parameters = "page: Page, point: Point, computed: Computed, *rest: int, **options: int"
    assert is_pure_body(tmp_path, body, parameters) is expected


@pytest.mark.parametrize("value", ["self.y", "self.x", "Loop(self).x", "[self.x][0]", "self.x or 1"])
def test_attributes_that_depend_on_themselves(tmp_path: Path, value: str) -> None:
    """Nothing is known of them."""
    source = (
        f"class Loop:\n    def __init__(self, other):\n        self.x = {value}\n        self.y = self.x\n"
        "def f(loop: Loop):\n    return str(loop.x)\n"
    )
    symbols = build_with(tmp_path, source)
    assert not is_pure(symbols.functions["app.m.f"], symbols, symbols.manifest, Config.load(tmp_path))


@pytest.mark.parametrize(
    ("value", "module", "expected"),
    [
        ("abs(1)", "", True),
        ("abs(1)", "from vendor import *\n", False),
        ("MAX + 1", "MAX = 1\n", True),
        ("MAX + 1", "MAX: int = -1.5\n", True),
        ("MAX + 'a'", "MAX = 'a'\n", True),
        ("MAX + 1", "from app.limits import HIGH as MAX\n", True),
        # it may be anything, or something else by then
        ("MAX + 1", "MAX = 1\nfrom vendor import *\n", False),
        ("MAX + 1", "MAX = other()\n", False),
        ("MAX + 1", "MAX = [1]\n", False),
        ("MAX + 1", "MAX = 1\nMAX = other()\n", False),
        ("MAX + 1", "MAX = 1\nMAX += other()\n", False),
        ("MAX + 1", "MAX = 1\ndef change(x):\n    global MAX\n    MAX = x\n", False),
        ("MAX + 1", "MAX: int\n", False),
        ("MAX + 1", "def MAX(): ...\n", False),
    ],
)
def test_a_name_of_the_module(tmp_path: Path, value: str, module: str, expected: bool) -> None:  # noqa: FBT001
    """One that only gets numbers or texts that are written out is plain; ``import *`` may give it another value."""
    symbols = project(tmp_path, LIMITS | {"src/app/m.py": f"{module}def f():\n    return {value}\n"})
    assert is_pure(symbols.functions["app.m.f"], symbols, symbols.manifest, Config.load(tmp_path)) is expected


LIMITS = {
    "src/app/base.py": "LOW = 1\n",
    "src/app/limits.py": (
        "from app.base import LOW\nfrom vendor import OTHER\nHIGH = 1\nTWO = 1\nTWO = 2\n"
        "class Kind:\n    A = 1\nkind = Kind()\ndef helper():\n    return 1\n"
    ),
}
MODULES = (
    "import app.limits, http\nimport starlette.status\nfrom app import limits\nfrom app import limits as lim\n"
    "from fastapi import HTTPException, status\nfrom http import HTTPStatus\nfrom vendor import settings\n"
)


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # a variable of a module of the project, by each way to name the module
        ("return limits.HIGH, [lim.HIGH], {'a': app.limits.HIGH}", True),
        ("return limits.LOW, limits.TWO", True),
        ("return limits.HIGH if x else limits.HIGH is x", True),
        # it is not looked at, and may be anything
        ("return limits.HIGH + 1", False),
        ("return str(limits.HIGH)", False),
        ("raise HTTPException(limits.HIGH)", False),
        ("return http.LIMIT", False),
        # the status codes are numbers
        ("return http.HTTPStatus.OK + HTTPStatus.CREATED", True),
        ("return x + status.HTTP_200_OK, f'{starlette.status.HTTP_200_OK}'", True),
        (
            "if x < 0:\n        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='x')\n    return x",
            True,
        ),
        # no variable, or not of a module
        ("return limits.helper", False),
        ("return limits.Kind", False),
        ("return limits.OTHER", False),
        ("return limits.missing", False),
        ("return limits.kind.A", False),
        ("return limits.Kind.A", False),
        # nothing shows that this is a module
        ("return settings.LIMIT", False),
        ("limits = settings\n    return limits.HIGH", False),
        ("status = settings\n    return status.HTTP_200_OK", False),
    ],
)
def test_an_attribute_of_a_module(tmp_path: Path, body: str, expected: bool) -> None:  # noqa: FBT001
    """It may be given back or put into something, and nothing else is done with it."""
    symbols = project(tmp_path, LIMITS | {"src/app/m.py": f"{MODULES}def f(x: int):\n    {body}\n"})
    assert is_pure(symbols.functions["app.m.f"], symbols, symbols.manifest, Config.load(tmp_path)) is expected


def test_the_functions_that_block_by_the_setting(tmp_path: Path) -> None:
    """The project may name its own, one that is pure for the others, or a whole module."""
    write = {"src/app/m.py": f"{HEADER}def f(x):\n    return twice(x)\ndef g(x: int):\n    return sorted([x])\n"}
    settings = (("[]", True), ('["app.m.helper", "builtins.sorted"]', False), ('["app", "builtins"]', False))
    for modules, expected in settings:
        setting = f"[tool.kwik-migrate]\nblocking_modules = {modules}\n"
        symbols = project(tmp_path, write | {"pyproject.toml": setting})
        config = Config.load(tmp_path)
        for name in ("f", "g"):
            assert is_pure(symbols.functions[f"app.m.{name}"], symbols, symbols.manifest, config) is expected


def test_a_function_with_several_definitions(tmp_path: Path) -> None:
    """Which of them runs is not known."""
    symbols = build_with(tmp_path, "def f(x):\n    return x\ndef f(x):\n    return 1\n")
    assert not is_pure(symbols.functions["app.m.f"], symbols, symbols.manifest, Config.load(tmp_path))


def build_with(tmp_path: Path, source: str):  # noqa: ANN201
    """Return the symbols of a project with one module."""
    project(tmp_path, {"src/app/m.py": source})
    return build(tmp_path)


PAGE = "def page(x: int = 0):\n    return x\n"
USED = "app = FastAPI()\n@app.get('/')\ndef route(x=Depends(page)): ...\n"


@pytest.mark.parametrize(
    ("source", "is_converted"),
    [
        (PAGE + USED, True),
        (f"{PAGE}Page = Annotated[int, Depends(page)]\n", True),
        (f"{PAGE}def g(x: 'Annotated[int, Depends(page)]'): ...\n", True),
        (f"{PAGE}{USED}def g(x=Depends(page, use_cache=False), y=Depends(dependency=page)): ...\n", True),
        # it is called, passed on, given another name, replaced or named in a test
        (f"{PAGE}{USED}def g():\n    return page(1)\n", False),
        (f"{PAGE}{USED}def g():\n    return [page for page in ()], page(1)\n", False),
        (f"{PAGE}{USED}def g():\n    return partial(page, 1)\n", False),
        (f"{PAGE}{USED}PAGES = [page]\n", False),
        (f"{PAGE}{USED}other_page = page\n", False),
        (f"{PAGE}{USED}app.dependency_overrides[page] = lambda: 1\n", False),
        (f"{PAGE}app = FastAPI()\napp.dependency_overrides[other] = page\n", False),
        (f"{PAGE}{USED}deco('app.m.page')\n", False),
        # a decorator or a class may do more with it
        (f"@deco\n{PAGE}{USED}", False),
        ("class B:\n    def page(self):\n        return 1\ndef g(x=Depends(B().page)): ...\n", False),
        ("class B:\n    def __call__(self):\n        return 1\ndef g(x=Depends(B())): ...\n", False),
        ("def make():\n    def page():\n        return 1\n    return page\ndef g(x=Depends(make())): ...\n", False),
        # it is a route as well, or not a dependency
        (f"app = FastAPI()\n@app.get('/x')\n{PAGE}@app.get('/')\ndef route(x=Depends(page)): ...\n", False),
        (PAGE, False),
        (f"{PAGE}{PAGE}{USED}", False),
        # it delegates
        (f"def page():\n    yield from (1, 2)\n{USED}", False),
    ],
)
def test_which_dependencies_are_converted(tmp_path: Path, source: str, is_converted: bool) -> None:  # noqa: FBT001
    """A pure one is when nothing but ``Depends`` uses it: whatever else does would get a coroutine."""
    done = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": HEADER + source})
    assert done.files["src/app/m.py"] == (HEADER + source).replace(PAGE, f"async {PAGE}" if is_converted else PAGE)
    assert done.codes.count("CV001") == is_converted
    for entry in done.entries if is_converted else ():
        assert (entry.severity, "`app.m.page` only computes" in entry.message) == ("info", True)
        assert entry.line == f"{HEADER}{source}".splitlines().index("def page(x: int = 0):") + 1


@pytest.mark.parametrize(
    "files",
    [
        {"src/app/other.py": "from app.m import page\nprint(page(1))\n"},
        {"tests/test_m.py": "from app import m\ndef test_page():\n    assert m.page(1) == 1\n"},
        {
            "tests/test_m.py": (
                "from app.m import app, page\ndef test_x():\n    app.dependency_overrides[page] = lambda: 1\n"
            )
        },
        {"pyproject.toml": '[tool.kwik-migrate]\nkeep_sync = ["app.m:page"]\n'},
        {"pyproject.toml": '[tool.kwik-migrate]\nblocking_modules = ["app.m.page"]\n'},
        {"pyproject.toml": '[project.scripts]\npage = "app.m:page"\n'},
    ],
)
def test_a_dependency_that_others_use(tmp_path: Path, files: dict[str, str]) -> None:
    """Other modules, tests, scripts and the settings count."""
    done = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": f"{HEADER}{PAGE}{USED}"} | files)
    assert ("\ndef page(" in done.files["src/app/m.py"], "CV001" in done.codes) == (True, False)


BLOCKING = [
    "def page(store=Depends(get_store)):\n    return store.quota\n",
    "def page():\n    return list(map(requests.get, ['u']))\n",
    "def page(rows: Rows):\n    return [r for r in rows]\n",
    "def page():\n    class A:\n        x = requests.get('u')\n    return A\n",
]


@pytest.mark.parametrize("page", BLOCKING)
def test_a_dependency_that_may_block(tmp_path: Path, page: str) -> None:
    """It stays in a thread, without an entry."""
    header = (
        "import requests\nfrom fastapi import Depends, FastAPI\nclass Store:\n    @property\n    def quota(self):\n"
        "        return requests.get('u')\ndef get_store():\n    return Store()\nclass Rows:\n    def __iter__(self):\n"
        "        return iter(requests.get('u'))\n"
    )
    source = f"{header}{page}{USED}"
    done = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source})
    assert (done.files["src/app/m.py"], done.codes) == (source, [])


def test_a_dependency_of_another_module(tmp_path: Path) -> None:
    """The import of a function is no use of it."""
    files = {
        "src/app/m.py": PAGE,
        "src/app/api.py": f"from fastapi import Depends, FastAPI\nfrom app.m import page\n{USED}",
    }
    done = convert_files(tmp_path, files | {"pyproject.toml": ""})
    assert (done.files["src/app/m.py"], done.codes) == (f"async {PAGE}", ["CV001"])
    assert done.files["src/app/api.py"] == files["src/app/api.py"]


@pytest.mark.parametrize(
    ("registered", "called", "is_converted"),
    [
        ("app.deps import pagination", None, True),
        ("app.deps import pagination", "app.deps.paging import page", False),
        ("app.deps.paging import page", "app.deps import pagination", False),
        ("app.deps import pagination as pages", "app.deps.paging import page as first", False),
        ("app.deps.paging import page", "app.more import last", False),
    ],
)
def test_a_dependency_with_other_names(
    tmp_path: Path,
    registered: str,
    called: str | None,
    is_converted: bool,  # noqa: FBT001
) -> None:
    """A call counts under each name that the function gets on the way."""
    names = [None if one is None else one.split()[-1] for one in (registered, called)]
    files = {
        "src/app/deps/paging.py": PAGE,
        "src/app/deps/__init__.py": "from app.deps.paging import page as pagination\n",
        "src/app/more.py": "from app.deps import pagination as last\n",
        "src/app/api.py": f"from fastapi import Depends, FastAPI\nfrom {registered}\n{USED.replace('page', names[0])}",
        "src/app/job.py": "" if called is None else f"from {called}\nprint({names[1]}(3))\n",
    }
    done = convert_files(tmp_path, files | {"pyproject.toml": ""})
    assert done.files["src/app/deps/paging.py"] == (f"async {PAGE}" if is_converted else PAGE)
    assert done.codes == ["CV001"] * is_converted


def test_a_generator_that_only_computes(tmp_path: Path) -> None:
    """It stays as it is, with its annotation."""
    source = (
        "from collections.abc import Iterator\nfrom fastapi import Depends\n"
        "def page() -> Iterator[int]:\n    yield 1\ndef g(x=Depends(page)): ...\n"
    )
    done = convert_files(tmp_path, {"pyproject.toml": "", "src/app/m.py": source})
    assert (done.files["src/app/m.py"], done.codes) == (source, [])
