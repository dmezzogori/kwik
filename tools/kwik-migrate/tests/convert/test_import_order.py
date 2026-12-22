"""Tests that a converted module has each new name when its code runs: it is imported, and its functions are run."""

import asyncio
import inspect
import random
import sys
from pathlib import Path

import pytest
import sqlalchemy
from kwik_migrate.convert import places
from kwik_migrate.convert.symbols import SymbolIndex

from .conftest import write_files
from .snippets import AsyncStandIn, SyncStandIn, convert_module, imported

ASYNC_SESSION = "from sqlalchemy.ext.asyncio import AsyncSession\n"
SESSION = "from sqlalchemy.orm import Session\n"
READ = "def f(s: Session):\n    s.commit()\n"
MAKE = "from kwik.database import create_session\n"
MAKE_ASYNC = "from kwik.database import create_async_session\n"
TYPED = "from typing import TYPE_CHECKING\n"
NEW, OLD = "sys.version_info >= (3, 0)", "sys.version_info < (3, 0)"
TOOLS = f"{SESSION}S1 = Session\n"


def indented(text: str, depth: int = 1) -> str:
    """Return a block of code further to the right."""
    return "".join(f"{'    ' * depth}{line}\n" for line in text.splitlines())


OFFERED = {
    "models": "class Book: ...\n",
    "old": f"{SESSION}{MAKE}",
    "live": f"{ASYNC_SESSION}{MAKE_ASYNC}",
    "typed": f"{TYPED}if TYPE_CHECKING:\n{indented(ASYNC_SESSION + MAKE_ASYNC)}",
    "listed": f"{ASYNC_SESSION}{MAKE_ASYNC}__all__ = ['Path']\n__all__ += ['Query']\nPath = Query = 1\n",
    "branch": f"import sys\nif sys.version_info < (3, 0):\n{indented(ASYNC_SESSION + MAKE_ASYNC)}",
    "nested": "from app.typed import *\n",
    "inner": "import sys\nif sys.version_info < (3, 0):\n    from app.live import *\n",
    "circle": "from app.round import *\n",
    "round": "from app.circle import *\n",
}
"""
The modules of the project that a star import may read. They give no name, those of 1.x, those of 2.0, or none of 2.0
although they have them: for a type checker, in no list, in a branch that does not run, or in a module behind them that
does the same or is itself read in such a branch.
"""


# Each module has a function ``f`` with a parameter for a session; its annotation is the class that the run has.
ANNOTATED = [
    f"try:\n    {SESSION}except ImportError:\n    from sqlalchemy.orm.session import Session\n{READ}",
    (
        f"try:\n    import nothing\n    {SESSION}except ImportError:\n    from sqlalchemy.orm.session import Session\n"
        f"{READ}"
    ),
    *(
        f"import sys\nif {test}:\n    {SESSION}else:\n    from sqlalchemy.orm.session import Session\n{READ}"
        for test in (NEW, OLD)
    ),
    f"import contextlib\nwith contextlib.suppress(ImportError):\n    {SESSION}{READ}",
    # the new name is there, but not yet, or not always
    f"{SESSION}{READ}{ASYNC_SESSION}def g(s: AsyncSession): ...\n",
    f"import sys\n{SESSION}if {OLD}:\n    {ASYNC_SESSION}{READ}",
    f"from typing import TYPE_CHECKING\n{SESSION}DOCS = False\nif TYPE_CHECKING or DOCS:\n    {ASYNC_SESSION}{READ}",
    f"from typing import TYPE_CHECKING\n{SESSION}if not TYPE_CHECKING:\n    pass\nelse:\n    {ASYNC_SESSION}{READ}",
    f"{SESSION}for _ in ():\n    {ASYNC_SESSION}{READ}",
    f"{ASYNC_SESSION}{SESSION}del AsyncSession\n{READ}",
    f"{SESSION}{ASYNC_SESSION}{READ}del AsyncSession\n",
    # an import at the end, which a function uses first, and one above it for an annotation
    (
        "from app.tools import S1\ndef g(e):\n    x: Session = make(e)\n    x.commit()\n"
        f"def f(s: S1):\n    s.commit()\n{SESSION}from kwik.database import create_session as make\n"
    ),
    (
        f"from app.tools import S1\ndef g(e):\n    with create_session(e) as x:\n        x.commit()\n"
        f"def f(s: S1):\n    s.commit()\nif 1:\n    {MAKE}def h(e, s: S1):\n    create_session(e).commit()\n"
        "    s.commit()\n"
    ),
    # the import of the module itself does not run, and another one gives the package
    (
        f"import sqlalchemy.event\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import sqlalchemy.orm\n"
        f"{READ.replace('S', 'sqlalchemy.orm.S')}"
    ),
    # a block needs the name for itself, although the module gets it further down
    *(
        f"from typing import TYPE_CHECKING\n{start}    {SESSION}{indented(READ.replace(' f(', ' g('))}"
        f"from sqlalchemy.orm import Session as S\n{READ.replace('Session', 'S')}"
        for start in ("if 1:\n", "if TYPE_CHECKING:\n    pass\nelse:\n")
    ),
    # what may give the old name is no import alone
    f"from app.tools import *\nif 0:\n    {SESSION}{READ}",
    f"from sqlalchemy.orm import *\nif 0:\n    {SESSION}{READ}",
    f"from app.tools import S1\n{READ.replace('Session', 'S1')}",
    f"def load():\n    global Session\n    {SESSION}load()\n{READ}",
    f"x = 1; {SESSION.strip()}; y: Session | None = None\n{READ}",
    f"# types\n{SESSION.strip()}; y: Session | None = None\n{READ}",
    # a star import that gives neither name, of the project or of a library, and one that gives the new one or not yet
    f"from app.models import *\n{SESSION}{READ}",
    f"from os.path import *\n{SESSION}{READ}",
    f"{SESSION}from app.models import *\n{READ}",
    f"from app.live import *\n{SESSION}{READ}",
    f"{SESSION}{READ}from app.live import *\n",
    # one that may give the new name, or gives it to a type checker alone
    *(
        f"from app.{name} import *\n{SESSION}{READ}"
        for name in ("typed", "listed", "branch", "nested", "inner", "circle")
    ),
    # a type checker alone has the old name, and the run has None, or what a library gives
    f"{TYPED}if TYPE_CHECKING:\n    {SESSION}else:\n    Session = None\n{READ}",
    f"{TYPED}Session = None\nif TYPE_CHECKING:\n    {SESSION}{READ}",
    f"{TYPED}from os.path import *\nif TYPE_CHECKING:\n    {SESSION}{READ}",
    # the run has None until the import below the function, or after one that does not run
    f"Session = None\n{READ}{SESSION}",
    f"try:\n    import sys\nexcept ImportError:\n    {SESSION}Session = None\n{READ}",
    # it has None because an import failed, that of the old name or another one
    f"try:\n    import nothing\n    {SESSION}except ImportError:\n    Session = None\n{READ}",
    f"if 0:\n    {SESSION}try:\n    import nothing\nexcept ImportError:\n    Session = None\n{READ}",
    (  # a parameter of a function in a function
        f"try:\n    import nothing\n    {SESSION}except ImportError:\n    Session = None\n"
        f"def make():\n{indented(READ)}    return f\nf = make()\n"
    ),
    # a class that has the name, or gets it for itself
    f"{SESSION}class A:\n    AsyncSession = 1\n    def f(self, s: Session):\n        s.commit()\nf = A().f\n",
    (  # it sees the name of the module when its own import does not run
        "import sqlalchemy.orm\nclass A:\n    if 0:\n        import sqlalchemy.event\n"
        "    def f(self, s: sqlalchemy.orm.Session):\n        s.commit()\nf = A().f\n"
    ),
    f"class A:\n    {SESSION}    def f(self, s: Session):\n        s.commit()\nf = A().f\n",
    f"class A:\n    if 1:\n        {SESSION}    def f(self, s: Session):\n        s.commit()\nf = A().f\n",
]


@pytest.mark.parametrize("source", ANNOTATED)
def test_a_name_that_an_annotation_needs(tmp_path: Path, source: str) -> None:
    """The module can be imported, and the annotation is the async class, which the stand-in makes by its name."""
    tools = f"{TOOLS}__all__ = ['Session']\n" if "tools import *" in source else TOOLS
    convert_module(tmp_path, source, tools=tools, **OFFERED)
    with imported(tmp_path) as module:
        assert [cls.__name__ for cls in module.f.__annotations__.values()] == ["AsyncSession"]
        asyncio.run(module.f(AsyncStandIn()))


def test_a_star_import_that_many_annotations_need(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The module behind it is read once."""
    read = []

    class Counted(places.Bindings):
        def __init__(self, symbols: SymbolIndex, module: str) -> None:
            super().__init__(symbols, module)
            read.append(module)

    monkeypatch.setattr(places, "Bindings", Counted)
    functions = "".join(READ.replace("f(", f"{name}(") for name in "fgh")
    convert_module(tmp_path, f"from app.live import *\n{SESSION}{functions}", live=ASYNC_SESSION)
    assert read == ["app.live"]


BODY = "    with create_session(1) as s:\n        s.commit()\n    return s\n"
JOB = f"def f(x):\n{BODY}"
MAKE_AS = "from kwik.database import create_session as make\n"
USE = "        with make(1) as s:\n            s.commit()\n"
# Each module has a function ``f`` that makes a session, and is run with each of the two arguments.
MADE = [
    # None stands for the new name, before or after the import of the old one
    f"create_async_session = None\nif 0:\n    {MAKE_ASYNC}{MAKE}{JOB}",
    f"{MAKE}create_async_session = None\nif 0:\n    {MAKE_ASYNC}{JOB}",
    f"{MAKE}try:\n    {MAKE_ASYNC}except ImportError:\n    create_async_session = None\n{JOB}",
    f"from app.models import *\n{MAKE}{JOB}",
    f"from os.path import *\ndef f(x):\n    {MAKE}{BODY}",
    f"def f(x):\n    if x:\n        {MAKE}{indented(BODY)}    {MAKE}{BODY}",
    *(f"import sys\ndef f(x):\n    if {test}:\n        {MAKE}    else:\n        {MAKE}{BODY}" for test in (NEW, OLD)),
    f"def f(x):\n    try:\n        {MAKE}    except ImportError:\n        raise\n{BODY}",
    # the function has the new name for itself: in one branch, below, or only in a loop
    f"{MAKE}def f(x):\n    if x:\n        {MAKE_ASYNC}        create_async_session(1)\n{BODY}",
    f"{MAKE}def f(x):\n{BODY.replace('    return', f'    {MAKE_ASYNC}    create_async_session(1)\n    return')}",
    f"{MAKE}def f(x):\n    for _ in range(x):\n        {MAKE_ASYNC}{BODY}",
    # a use of the import of the module, and one of an import of the function in a branch, in either order
    f"{MAKE}def f(x):\n    if x:\n        {MAKE_AS}{USE}{BODY}",
    f"{MAKE}def f(x):\n{BODY.replace('    return', f'    if x:\n        {MAKE_AS}{USE}    return')}",
    # a function in a function, with the import after it or before
    f"def f(x):\n    def g():\n{indented(BODY)}    {MAKE}    return g()\n",
    f"def f(x):\n    if x or 1:\n        {MAKE}    def g():\n{indented(BODY)}    return g()\n",
    # the name is a variable that is one of two things
    f"def f(x):\n    if x:\n        {MAKE}    else:\n        {MAKE_AS}        create_session = make\n{BODY}",
    (
        f"from kwik.database import create_engine\ndef f(x):\n    if x:\n        {MAKE}    else:\n        {MAKE_AS}"
        f"        create_session = make\n{BODY}"
    ),
    f"{JOB}{MAKE}",
    f"{JOB}if 1:\n    {MAKE}",
    # a class in the function evaluates the annotation of its attribute, which is None when the import failed
    (
        f"{MAKE}try:\n    import nothing\n    {SESSION}except ImportError:\n    Session = None\n"
        "def f(x):\n    class A:\n        s: Session\n        def __init__(self, s):\n            self.s = s\n"
        f"{BODY.replace('create_session(1)', 'A(create_session(1)).s')}"
    ),
    # and so does the module with the value of an alias
    *(
        f"{MAKE}from typing import Annotated, TypeAlias\n"
        f"try:\n    import nothing\n    {SESSION}except ImportError:\n    Session = None\n"
        f"{alias}\n{JOB.replace('s.commit()', f'{use}.commit()')}"
        for alias, use in (
            ("Many = list[Session]", "y: Many = [s]\n        y[0]"),
            ("Dep = Annotated[Session, 1]", "y: Dep = s\n        y"),
            ("Dep: TypeAlias = Session", "y: Dep = s\n        y"),
        )
    ),
]


@pytest.mark.parametrize("source", MADE)
def test_a_name_that_the_body_of_a_function_needs(tmp_path: Path, source: str) -> None:
    """The function has it on each of its ways."""
    convert_module(tmp_path, source, models="class Book: ...\n")
    with imported(tmp_path) as module:
        for x in (0, 1):
            assert asyncio.run(module.f(x)).log == ["enter", "commit", "exit"]


def test_the_import_of_a_module_for_what_it_does(tmp_path: Path) -> None:
    """``import app.db`` goes with its last use, and ``import app.models`` stays: it has none, before or after."""
    source = (
        "import app.db\nimport app.models  # noqa: F401 - registers the mappers\n"
        "def f(x):\n    with app.db.create_session(x) as s:\n        s.commit()\n    return s\n"
    )
    changed = convert_module(tmp_path, source, db=MAKE, models="")
    assert changed.partition("async def")[0] == (
        f"{MAKE_ASYNC}import app.models  # noqa: F401 - registers the mappers\n"
    )
    with imported(tmp_path) as module:
        assert asyncio.run(module.f(1)).log == ["enter", "commit", "exit"]
        assert "app.models" in sys.modules


DOTTED = [
    # (imports, what else the module uses, the imports afterwards)
    ("import sqlalchemy.orm\nimport sqlalchemy.event\n", "", f"{ASYNC_SESSION}import sqlalchemy.event\n"),
    ("import sqlalchemy.event\nimport sqlalchemy.orm\n", "", f"import sqlalchemy.event\n{ASYNC_SESSION}"),
    # another name of the package needs the statement that binds the package
    ("import sqlalchemy.orm\n", "X = sqlalchemy.Integer\n", f"{ASYNC_SESSION}import sqlalchemy.orm\n"),
    (
        "import sqlalchemy\nimport sqlalchemy.orm\n",
        "X = sqlalchemy.Integer\n",
        f"import sqlalchemy\n{ASYNC_SESSION}import sqlalchemy.orm\n",
    ),
    (
        "import sqlalchemy.orm\nimport sqlalchemy.event\n",
        "X = sqlalchemy.Integer\n",
        f"{ASYNC_SESSION}import sqlalchemy.orm\nimport sqlalchemy.event\n",
    ),
    (
        "import kwik.crud\nimport sqlalchemy.orm\n",
        "X = sqlalchemy.Integer\n",
        f"import kwik.crud\n{ASYNC_SESSION}import sqlalchemy.orm\n",
    ),
    ("import sqlalchemy.orm\n", "X = sqlalchemy.orm.relationship\n", f"{ASYNC_SESSION}import sqlalchemy.orm\n"),
    ("import sqlalchemy.orm\n", "X: 'sqlalchemy.orm.Mapper'\n", f"{ASYNC_SESSION}import sqlalchemy.orm\n"),
    ("import sqlalchemy.orm as orm\n", "", ASYNC_SESSION),
    ("import sqlalchemy.orm, sys\n", "X = sys.path\n", f"{ASYNC_SESSION}import sys\n"),
]


@pytest.mark.parametrize(("header", "other", "new_header"), DOTTED)
def test_an_import_of_a_module_by_its_path(tmp_path: Path, header: str, other: str, new_header: str) -> None:
    """One goes when the rewrite took the last expression that starts with the whole path."""
    name = "orm.Session" if " as orm" in header else "sqlalchemy.orm.Session"
    changed = convert_module(tmp_path, f"{header}{other}def f(s: {name}):\n    s.commit()\n")
    assert changed == f"{new_header}{other}async def f(s: AsyncSession):\n    await s.commit()\n"
    with imported(tmp_path) as module:
        assert module.f.__annotations__["s"].__name__ == "AsyncSession"


def test_a_path_of_which_a_later_import_gives_the_package(tmp_path: Path) -> None:
    """The statement stays when code between the two needs the package."""
    source = (
        f"import sqlalchemy.orm\nX = sqlalchemy.Integer\nimport sqlalchemy\n{READ.replace('S', 'sqlalchemy.orm.S')}"
    )
    assert "import sqlalchemy.orm\nX = " in convert_module(tmp_path, source)
    with imported(tmp_path) as module:
        assert module.X is sqlalchemy.Integer


# What else needs the old import, in the module or in another one, and what does not.
NEEDED = [
    ("if 1:\n    __all__ = ['Session']\n", {}, True),
    ("try:\n    __all__ = ['Session']\nfinally:\n    pass\n", {}, True),
    ("", {"other": "from app import m\nX = getattr(m, 'Session')\n"}, True),
    ("", {"other": "import app.m\ndef g():\n    return getattr(app.m, 'Session', None)\n"}, True),
    ("", {"other": "from app import m\nX = hasattr(m, 'Session')\n"}, True),
    ("", {"other": "from app import m\nX = getattr(m, 'f')\n"}, False),
    ("", {"other": "import app.m\ndef g(x: 'app.m.Session'): ...\n"}, True),
    ("", {"other": "from app import m\nX = list['m.Session | None']\n"}, True),
    ("", {"other": "import app.m\nX = 'app.m.Session'\n"}, False),  # patches that name it have to fail
    (r"X: '\x53ession | None' = None" + "\n", {}, True),
]


@pytest.mark.parametrize(("more", "others", "stays"), NEEDED)
def test_what_needs_an_old_import(tmp_path: Path, more: str, others: dict[str, str], stays: bool) -> None:  # noqa: FBT001
    """The module still offers the name to whoever asks for it."""
    changed = convert_module(tmp_path, f"{SESSION}{more}{READ}", **others)
    assert (SESSION in changed) == stays
    for name in ("m", *others):
        with imported(tmp_path, f"app.{name}"):
            pass


TYPE_PARAMETERS = [
    "def f[AsyncSession](s: Session, x: AsyncSession = 1):\n    s.commit()\n",
    "class A[AsyncSession]:\n    def f(self, s: Session):\n        s.commit()\nf = A().f\n",
    "type Pair[AsyncSession] = tuple[AsyncSession, int]\n" + READ,
]


@pytest.mark.parametrize("body", TYPE_PARAMETERS)
def test_a_type_parameter_of_the_name(tmp_path: Path, body: str) -> None:
    """It hides the class in its function, class or alias."""
    changed = convert_module(tmp_path, f"{SESSION}{body}")
    assert "s: SqlalchemyAsyncSession" in changed
    with imported(tmp_path) as module:
        assert module.f.__annotations__["s"].__name__ == "AsyncSession"


def test_one_import_for_the_run_and_for_the_type_checker(tmp_path: Path) -> None:
    """The one for the type checker goes when the module imports the same name for itself."""
    typed = "from typing import TYPE_CHECKING\n"
    source = f"{typed}{SESSION}if TYPE_CHECKING:\n    {ASYNC_SESSION}    from vendor import x\n{READ}"
    assert convert_module(tmp_path, source) == (
        f"{typed}{ASYNC_SESSION}if TYPE_CHECKING:\n    from vendor import x\n"
        "async def f(s: AsyncSession):\n    await s.commit()\n"
    )
    with imported(tmp_path) as module:
        assert module.f.__annotations__["s"].__name__ == "AsyncSession"


# -- random modules --------------------------------------------------------------------------------------------

SEEDS = 60
CLASSES = {
    SESSION: "Session",
    "from sqlalchemy.orm.session import Session\n": "Session",
    "from sqlalchemy.orm import relationship, Session as S\n": "S",
    "import sqlalchemy.orm\n": "sqlalchemy.orm.Session",
    "import sqlalchemy.orm as orm\n": "orm.Session",
}
FACTORIES = {
    MAKE: "create_session",
    "from kwik.database import create_engine, create_session as make\n": "make",
    "import kwik.database\n": "kwik.database.create_session",
    "from kwik import database\n": "database.create_session",
}
"""How the old names are imported, each with what the code calls them."""
NEW_ONES = (
    *(ASYNC_SESSION, MAKE_ASYNC, "from vendor import AsyncSession\n"),
    *("import sqlalchemy.event\n", "import kwik.crud\n", "AsyncSession = None\n", "create_async_session = None\n"),
    *("Session = None\n", "S = None\n", "create_session = None\n"),
)
STARS = (*(f"from app.{name} import *\n" for name in OFFERED), "from os.path import *\n")
SHARE = 0.1
"""How often a name of 2.0 is deleted."""
AROUND = (
    "{0}",
    "{0}",
    "{0}",
    "if 1:\n{1}",
    "if 0:\n{1}",
    "if 0:\n{1}else:\n{2}",
    "try:\n{1}except ImportError:\n{2}",
    "try:\n    import nothing\n{1}except ImportError:\n{2}",
    "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n{1}",
    "for _ in range(2):\n{1}",
    "x = 1; {0}",
)


def _imports(rng: random.Random, statements: list[str]) -> str:
    """Return an import statement, or two of which one runs."""
    first, second = rng.choice(statements), rng.choice(statements)
    return rng.choice(AROUND).format(first, indented(first), indented(second))


def random_module(seed: int) -> str:
    """Return a module that uses old names in annotations and bodies, above and below their imports."""
    rng = random.Random(seed)
    classes, factories = (dict(rng.sample(sorted(names.items()), 2)) for names in (CLASSES, FACTORIES))
    statements = [*classes, *factories]
    code = [_imports(rng, [*statements, *statements, *NEW_ONES, *STARS]) for _ in range(rng.randint(2, 6))]
    for number in range(rng.randint(2, 4)):
        used, make = rng.choice([*classes.values()]), rng.choice([*factories.values()])
        inner = "".join(indented(_imports(rng, [*factories, *NEW_ONES])) for _ in range(rng.choice([0, 0, 1, 2])))
        body = f"    with {make}(1) as s:\n        s.commit()\n"
        code.append(
            rng.choice(
                [
                    f"def f{number}(s: {used}):\n    s.commit()\n",
                    f"def f{number}(s: {used} | None = None):\n    s.commit()\n{inner}",
                    f"def f{number}():\n{inner}{body}",
                    f"def f{number}():\n{body}{inner}",
                    f"def f{number}():\n{inner}    def g():\n{indented(body)}    return g()\n",
                    f"class A:\n{inner}    def f(self, s: {used}):\n        s.commit()\nf{number} = A().f\n",
                    f"v{number}: {used} | None = None\n",
                ]
            )
        )
    if rng.random() < SHARE:
        code.append("del AsyncSession\n")
    rng.shuffle(code)
    return "".join([rng.choice(["", "", *STARS]), *code])


def outcomes(root: Path) -> dict[str, str]:
    """Return what becomes of the module and each of its functions: the error that it gives, if any."""
    found = {}
    try:
        with imported(root) as module:
            for name, function in inspect.getmembers(module, inspect.isroutine):
                if name[0] != "f" or not name[1:].isdigit():
                    continue
                kind = AsyncStandIn if inspect.iscoroutinefunction(function) else SyncStandIn
                try:
                    result = function(*[kind()] * len(inspect.signature(function).parameters))
                    if inspect.iscoroutine(result):
                        asyncio.run(result)
                    found[name] = ""
                except (AttributeError, NameError, TypeError) as error:
                    found[name] = type(error).__name__
    except (AttributeError, NameError, TypeError) as error:
        found["import"] = type(error).__name__
    return found


def check_random_module(root: Path, seed: int) -> bool:
    """Assert that what works in a module does so once it is converted; tell whether the module can be imported."""
    source = random_module(seed)
    write_files(root / "before", {"src/app/m.py": source} | {f"src/app/{one}.py": it for one, it in OFFERED.items()})
    before = outcomes(root / "before")
    if "import" in before:
        return False
    changed = convert_module(root / "after", source, **OFFERED)
    after = outcomes(root / "after")
    failing = {name: error for name, error in after.items() if error and not before.get(name)}
    assert not failing, f"{failing}\n--- before\n{source}\n--- after\n{changed}"
    return True


@pytest.mark.parametrize("seed", range(SEEDS))
def test_a_random_module(tmp_path: Path, seed: int) -> None:
    """Its functions work as they did, wherever the imports are; one that cannot be imported is made again."""
    assert any(check_random_module(tmp_path / str(again), seed + again * 100_000) for again in range(100))
