"""Tests for the imports of converted modules: where the new names come from, and which old imports go."""

from collections.abc import Callable
from pathlib import Path

import libcst
import pytest
from kwik_migrate.convert.config import Config
from kwik_migrate.convert.rewrite_core import CoreRewrites
from kwik_migrate.convert.symbols import FunctionInfo
from kwik_migrate.convert.transform import Hook, ModuleTransformer

from .conftest import analyse_, project
from .snippets import convert_files, convert_module, imported

JOB = "def f(engine):\n    s = create_session(engine)\n    s.commit()\n"
JOB_AFTER = "async def f(engine):\n    s = create_async_session(engine)\n    await s.commit()\n"
READ = "def f(s: Session):\n    s.commit()\n"
READ_AFTER = "async def f(s: AsyncSession):\n    await s.commit()\n"
ASYNC_SESSION = "from sqlalchemy.ext.asyncio import AsyncSession\n"
SESSION = "from sqlalchemy.orm import Session\n"
TYPED = "from typing import TYPE_CHECKING\n"

IMPORTS = [
    # the new name in the place of the old one
    ("from kwik.database import create_session\n", JOB, "from kwik.database import create_async_session\n", JOB_AFTER),
    (SESSION, READ, ASYNC_SESSION, READ_AFTER),
    # through the object of the module
    (
        "import kwik.database\n",
        "def f(e):\n    s = kwik.database.create_session(e)\n    s.commit()\n",
        "import kwik.database\n",
        "async def f(e):\n    s = kwik.database.create_async_session(e)\n    await s.commit()\n",
    ),
    (
        "import kwik.database as db\n",
        "def f(e):\n    s = db.create_session(e)\n    s.commit()\n",
        "import kwik.database as db\n",
        "async def f(e):\n    s = db.create_async_session(e)\n    await s.commit()\n",
    ),
    (
        "from kwik import database\n",
        "def f(e):\n    s = database.create_session(e)\n    s.commit()\n",
        "from kwik import database\n",
        "async def f(e):\n    s = database.create_async_session(e)\n    await s.commit()\n",
    ),
    # a module that does not have the new name
    ("from sqlalchemy import orm\n", "def f(s: orm.Session):\n    s.commit()\n", ASYNC_SESSION, READ_AFTER),
    (
        "import sqlalchemy as sa\n",
        "def f(s: sa.orm.Session, e: sa.Engine):\n    s.commit()\n",
        f"{ASYNC_SESSION}import sqlalchemy as sa\n",
        "async def f(s: AsyncSession, e: sa.Engine):\n    await s.commit()\n",
    ),
    # under another name
    (
        "from kwik.database import create_session as make\n",
        "def f(e):\n    s = make(e)\n    s.commit()\n",
        "from kwik.database import create_async_session\n",
        "async def f(e):\n    s = create_async_session(e)\n    await s.commit()\n",
    ),
    # already there, also under another name
    (f"{ASYNC_SESSION}{SESSION}", READ, ASYNC_SESSION, READ_AFTER),
    (
        f"from sqlalchemy.ext.asyncio import AsyncSession as Live\n{SESSION}",
        READ,
        "from sqlalchemy.ext.asyncio import AsyncSession as Live\n",
        READ_AFTER.replace("AsyncSession", "Live"),
    ),
    (
        f"from sqlalchemy.ext import asyncio as aio\nAsyncSession = aio.AsyncSession\n{SESSION}",
        READ,
        f"from sqlalchemy.ext import asyncio as aio\nAsyncSession = aio.AsyncSession\n{ASYNC_SESSION}",
        READ_AFTER,
    ),
    (f"from app.live import *\n{SESSION}", READ, "from app.live import *\n", READ_AFTER),
    # beside other names, in the place of the old one
    (
        "from kwik.database import create_engine, create_session, session_scope\n",
        f"{JOB}print(create_engine)\n",
        "from kwik.database import create_engine, create_async_session, session_scope\n",
        f"{JOB_AFTER}print(create_engine)\n",
    ),
    (
        "from kwik.database import session_scope, create_session\n",
        JOB,
        "from kwik.database import session_scope, create_async_session\n",
        JOB_AFTER,
    ),
    (
        "from kwik.database import (\n    create_engine,\n    create_session,  # one for each job\n)\n",
        JOB,
        "from kwik.database import (\n    create_engine,\n    create_async_session,  # one for each job\n)\n",
        JOB_AFTER,
    ),
    (
        "from kwik.database import (\n    create_session,\n    session_scope,\n)\n",
        JOB.replace("s = create_session(engine)", "print(create_session)\n    s = create_session(engine)"),
        (
            "from kwik.database import create_async_session\n"
            "from kwik.database import (\n    create_session,\n    session_scope,\n)\n"
        ),
        JOB_AFTER.replace("s = create_a", "print(create_session)\n    s = create_a"),
    ),
    (
        (
            "from sqlalchemy.ext.asyncio import (\n    AsyncEngine,  # one\n"
            ")\nfrom sqlalchemy.orm import Session, relationship\n"
        ),
        READ,
        (
            "from sqlalchemy.ext.asyncio import (\n    AsyncEngine,  # one\n)\n"
            "from sqlalchemy.ext.asyncio import AsyncSession\nfrom sqlalchemy.orm import relationship\n"
        ),
        READ_AFTER,
    ),
    (
        "from sqlalchemy.orm import relationship, Session\n",
        READ,
        f"{ASYNC_SESSION}from sqlalchemy.orm import relationship\n",
        READ_AFTER,
    ),
    (
        "from sqlalchemy.orm import (\n    relationship,\n    Session,\n)\n",
        READ,
        f"{ASYNC_SESSION}from sqlalchemy.orm import (\n    relationship,\n)\n",
        READ_AFTER,
    ),
    # each old statement gets its own, also for names of one module: the sorter of the project joins them
    (
        "from sqlalchemy import Engine\nfrom sqlalchemy.orm import Session\n",
        (
            "class A:\n    session: Session\ndef f(a: A, s: Session) -> Engine:\n"
            "    s.commit()\n    a.session.commit()\n"
            "    return s.get_bind()\n"
        ),
        f"from sqlalchemy import Engine\n{ASYNC_SESSION}",
        (
            "class A:\n    session: AsyncSession\nasync def f(a: A, s: AsyncSession) -> Engine:\n    await s.commit()\n"
            "    await a.session.commit()\n    return s.get_bind()\n"
        ),
    ),
    (
        f"from sqlalchemy import Engine\nfrom kwik.database import create_engine, create_session\n{SESSION}",
        (
            "def g() -> Engine:\n    return create_engine(1)\ndef h() -> Session:\n    return create_session(g())\n"
            "def f():\n    h().commit()\n"
        ),
        (
            "from sqlalchemy.ext.asyncio import AsyncEngine\n"
            f"from kwik.database import create_async_engine, create_async_session\n{ASYNC_SESSION}"
        ),
        (
            "def g() -> AsyncEngine:\n    return create_async_engine(1)\n"
            "def h() -> AsyncSession:\n    return create_async_session(g())\nasync def f():\n    await h().commit()\n"
        ),
    ),
    # comments, blank lines, several statements on one line
    (
        f'"""Doc."""\n\n# database\n{SESSION}',
        READ,
        f'"""Doc."""\n\n# database\n{ASYNC_SESSION}',
        READ_AFTER,
    ),
    (
        "import os\n\n# database\nfrom sqlalchemy.orm import Session, relationship  # noqa: F401\n",
        READ,
        f"import os\n\n# database\n{ASYNC_SESSION}from sqlalchemy.orm import relationship  # noqa: F401\n",
        READ_AFTER,
    ),
    (
        f"import os\n\n{SESSION.strip()}; import re\n",
        f"{READ}print(os, re)\n",
        f"import os\n\n{ASYNC_SESSION.strip()}; import re\n",
        f"{READ_AFTER}print(os, re)\n",
    ),
    (
        f'"""Doc."""\n\nimport sqlalchemy.orm\n{ASYNC_SESSION}',
        READ.replace("Session", "sqlalchemy.orm.Session"),
        f'"""Doc."""\n\n{ASYNC_SESSION}',
        READ_AFTER,
    ),
    # where the old one is
    (
        "from vendor import x\n",
        "def f(e):\n    from kwik.database import create_session\n    s = create_session(e)\n    s.commit()\n",
        "from vendor import x\n",
        (
            "async def f(e):\n    from kwik.database import create_async_session\n    s = create_async_session(e)\n"
            "    await s.commit()\n"
        ),
    ),
    (
        (
            "from __future__ import annotations\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
            "    from sqlalchemy.orm import Session\n"
        ),
        READ,
        (
            "from __future__ import annotations\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
            "    from sqlalchemy.ext.asyncio import AsyncSession\n"
        ),
        READ_AFTER,
    ),
    (
        "import typing\nif typing.TYPE_CHECKING: from sqlalchemy.orm import Session\n",
        READ.replace("Session", '"Session"'),
        "import typing\nif typing.TYPE_CHECKING: from sqlalchemy.ext.asyncio import AsyncSession\n",
        READ_AFTER.replace("AsyncSession", '"AsyncSession"'),
    ),
    (
        f"import typing as t\n{ASYNC_SESSION}if t.TYPE_CHECKING: from sqlalchemy.orm import Session\n",
        READ.replace("Session", '"Session"'),
        f"import typing as t\n{ASYNC_SESSION}if t.TYPE_CHECKING: pass\n",
        READ_AFTER.replace("AsyncSession", '"AsyncSession"'),
    ),
    # an import that may not run, beside a star import that does not give the name
    *(
        (
            f"from __future__ import annotations\n{TYPED}{star}if TYPE_CHECKING:\n    {SESSION}",
            READ,
            f"from __future__ import annotations\n{TYPED}{star}if TYPE_CHECKING:\n    {ASYNC_SESSION}",
            READ_AFTER,
        )
        for star in ("from app.models import *\n", "from os.path import *\n")
    ),
    # one with None in the place of what is missing
    *(
        (
            (
                f"{star}try:\n    from kwik.database import create_session\n"
                "except ImportError:\n    create_session = None\n"
            ),
            JOB,
            (
                f"{star}try:\n    from kwik.database import create_async_session\n"
                "    from kwik.database import create_session\nexcept ImportError:\n    create_session = None\n"
            ),
            JOB_AFTER,
        )
        for star in ("", "from app.models import *\n")
    ),
    (
        f"try:\n    {SESSION}except ImportError:\n    Session = None\n",
        "def f(s: 'Session'):\n    x: Session = s\n    x.commit()\n",
        f"try:\n    {ASYNC_SESSION}    {SESSION}except ImportError:\n    Session = None\n",
        "async def f(s: 'AsyncSession'):\n    x: AsyncSession = s\n    await x.commit()\n",
    ),
    # one name of a statement, and a class that imports for itself
    (
        "import asyncio, os\nfrom app.tools import load\n",
        "async def f(ctx):\n    await asyncio.to_thread(load, ctx)\n    os.getcwd()\n",
        "import os\nfrom app.tools import load\n",
        "async def f(ctx):\n    await load(ctx)\n    os.getcwd()\n",
    ),
    (
        f"from kwik.database import create_session\n{SESSION}",
        (
            "class A:\n    from sqlalchemy.orm import Session\n    def f(self, s: Session):\n        s.commit()\n"
            "        x: Session = create_session(1)\n        x.commit()\n"
        ),
        f"from kwik.database import create_async_session\n{ASYNC_SESSION}",
        (
            "class A:\n    from sqlalchemy.ext.asyncio import AsyncSession\n    async def f(self, s: AsyncSession):\n"
            "        await s.commit()\n        x: AsyncSession = create_async_session(1)\n        await x.commit()\n"
        ),
    ),
    (
        "from vendor import x\n",
        (
            "class A:\n    from sqlalchemy.orm import Session\n    def f(self, s: Session):\n        s.commit()\n"
            "    def g[T](self, s: Session, t: T):\n        s.commit()\n"
        ),
        "from vendor import x\n",
        (
            "class A:\n    from sqlalchemy.ext.asyncio import AsyncSession\n    async def f(self, s: AsyncSession):\n"
            "        await s.commit()\n    async def g[T](self, s: AsyncSession, t: T):\n        await s.commit()\n"
        ),
    ),
    # two names of 2.0 that end in the same word
    (
        (
            f"{ASYNC_SESSION}from collections.abc import Iterator\nfrom typing import Iterator as It\n"
            "from fastapi import Depends\n"
        ),
        (
            "def f(s: AsyncSession) -> Iterator[int]:\n    yield s.scalar(1)\n"
            "def g(s: AsyncSession) -> It[int]:\n    yield s.scalar(1)\ndef h(a=Depends(f), b=Depends(g)): ...\n"
        ),
        (
            f"{ASYNC_SESSION}from collections.abc import AsyncIterator\n"
            "from typing import AsyncIterator as TypingAsyncIterator\nfrom fastapi import Depends\n"
        ),
        (
            "async def f(s: AsyncSession) -> AsyncIterator[int]:\n    yield await s.scalar(1)\n"
            "async def g(s: AsyncSession) -> TypingAsyncIterator[int]:\n    yield await s.scalar(1)\n"
            "def h(a=Depends(f), b=Depends(g)): ...\n"
        ),
    ),
    # a type checker alone has the new name, and the code needs it when it runs
    (
        f"from typing import TYPE_CHECKING\n{SESSION}if TYPE_CHECKING:\n    {ASYNC_SESSION}",
        READ,
        f"from typing import TYPE_CHECKING\n{ASYNC_SESSION}if TYPE_CHECKING:\n    pass\n",
        READ_AFTER,
    ),
    (
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from sqlalchemy.ext.asyncio import AsyncSession\n"
            "    if 1:\n        from vendor import x\n    from sqlalchemy.orm import Session\n"
        ),
        READ.replace("Session", '"Session"'),
        (
            "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from sqlalchemy.ext.asyncio import AsyncSession\n"
            "    if 1:\n        from vendor import x\n"
        ),
        READ_AFTER.replace("AsyncSession", '"AsyncSession"'),
    ),
    (
        f"from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    {ASYNC_SESSION}else:\n    {SESSION}",
        READ,
        f"from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    {ASYNC_SESSION}else:\n    {ASYNC_SESSION}",
        READ_AFTER,
    ),
    (
        f"from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    {ASYNC_SESSION}if 1:\n    {SESSION}",
        READ,
        f"from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    {ASYNC_SESSION}if 1:\n    {ASYNC_SESSION}",
        READ_AFTER,
    ),
    (
        f"{TYPED}{SESSION}if TYPE_CHECKING:\n    {ASYNC_SESSION}def g():\n    {ASYNC_SESSION}    return AsyncSession\n",
        READ,
        (f"{TYPED}{ASYNC_SESSION}if TYPE_CHECKING:\n    pass\ndef g():\n    {ASYNC_SESSION}    return AsyncSession\n"),
        READ_AFTER,
    ),
    (
        f"{SESSION}def g():\n    {ASYNC_SESSION}    return AsyncSession\n",
        READ,
        f"{ASYNC_SESSION}def g():\n    {ASYNC_SESSION}    return AsyncSession\n",
        READ_AFTER,
    ),
    (
        f"{TYPED}if TYPE_CHECKING:\n    {SESSION}",
        "def f(x: 'Session'):\n    x.commit()\ndef g(x: 'Session'):\n    x.commit()\n",
        f"{TYPED}if TYPE_CHECKING:\n    {ASYNC_SESSION}",
        (
            "async def f(x: 'AsyncSession'):\n    await x.commit()\n"
            "async def g(x: 'AsyncSession'):\n    await x.commit()\n"
        ),
    ),
    # one name for a type checker and another for the run, whichever comes first
    (
        f"{TYPED}from sqlalchemy.orm import Session as S\nif TYPE_CHECKING:\n    {SESSION}",
        "def f(x: S):\n    x.commit()\ndef g(x: 'Session'):\n    x.commit()\n",
        f"{TYPED}{ASYNC_SESSION}if TYPE_CHECKING:\n    pass\n",
        "async def f(x: AsyncSession):\n    await x.commit()\nasync def g(x: 'AsyncSession'):\n    await x.commit()\n",
    ),
    (
        f"{TYPED}from sqlalchemy.orm import Session as S\nif TYPE_CHECKING:\n    {SESSION}",
        "def f(x: 'Session'):\n    x.commit()\ndef g(x: S):\n    x.commit()\n",
        f"{TYPED}{ASYNC_SESSION}if TYPE_CHECKING:\n    pass\n",
        "async def f(x: 'AsyncSession'):\n    await x.commit()\nasync def g(x: AsyncSession):\n    await x.commit()\n",
    ),
    (
        f"{TYPED}if TYPE_CHECKING:\n    {SESSION}from sqlalchemy.orm import Session as S\n",
        "def f(x: 'Session'):\n    x.commit()\ndef g(x: S):\n    x.commit()\n",
        f"{TYPED}if TYPE_CHECKING:\n    pass\n{ASYNC_SESSION}",
        "async def f(x: 'AsyncSession'):\n    await x.commit()\nasync def g(x: AsyncSession):\n    await x.commit()\n",
    ),
    (
        f"{TYPED}from app.tools import *\nif TYPE_CHECKING:\n    {ASYNC_SESSION}",
        READ,
        f"{TYPED}from app.tools import *\n{ASYNC_SESSION}if TYPE_CHECKING:\n    pass\n",
        READ_AFTER,
    ),
    # Python never evaluates the annotation of a variable or attribute in a function
    (
        f"{TYPED}if TYPE_CHECKING:\n    {SESSION}",
        (
            "class A:\n    def __init__(self, s: 'Session'):\n        self.s: Session | None = s\n"
            "    def f(self):\n        s: Session = self.s\n        s.commit()\n"
        ),
        f"{TYPED}if TYPE_CHECKING:\n    {ASYNC_SESSION}",
        (
            "class A:\n    def __init__(self, s: 'AsyncSession'):\n        self.s: AsyncSession | None = s\n"
            "    async def f(self):\n        s: AsyncSession = self.s\n        await s.commit()\n"
        ),
    ),
    # the session of kwik keeps its name
    (
        "from kwik.dependencies import Session\nfrom sqlalchemy.orm import Session as Raw\n",
        "def f(s: Session, r: Raw):\n    s.commit()\n    r.commit()\n",
        f"from kwik.dependencies import Session\n{ASYNC_SESSION}",
        "async def f(s: Session, r: AsyncSession):\n    await s.commit()\n    await r.commit()\n",
    ),
    # no import to put it beside
    (
        '"""Doc."""\nfrom __future__ import annotations\nfrom app.tools import *\n',
        READ,
        f'"""Doc."""\nfrom __future__ import annotations\nfrom app.tools import *\n{ASYNC_SESSION}',
        READ_AFTER,
    ),
    # ``asyncio`` has no use left, and the thread has none
    (
        "import asyncio\nfrom functools import partial\nfrom app.tools import load\n",
        "async def f(ctx):\n    await asyncio.to_thread(partial(load, ctx))\n",
        "from app.tools import load\n",
        "async def f(ctx):\n    await load(ctx)\n",
    ),
]
TOOLS = (
    "from kwik.crud import crud_users\nfrom sqlalchemy.orm import Session\n"
    "def load(ctx):\n    return crud_users.get(entity_id=1, context=ctx)\n"
)


@pytest.mark.parametrize(("header", "body", "new_header", "new_body"), IMPORTS)
def test_imports(tmp_path: Path, header: str, body: str, new_header: str, new_body: str) -> None:
    """A new name is imported where the old one was, which goes with its last use."""
    changed = convert_module(tmp_path, header + body, tools=TOOLS, live=ASYNC_SESSION, models="class Book: ...\n")
    assert changed == new_header + new_body
    with imported(tmp_path) as module:
        assert module


KEPT = [
    # another use: a value, a name in quotes, a string that is a type
    (f"{SESSION}{READ}print(Session)\n", True),
    (f'{SESSION}{READ}X = list["Session"]\n', True),
    (f'from typing import cast\n{SESSION}{READ}def g(x):\n    return cast("type[Session]", x)\n', True),
    (f"{SESSION}{READ}def g(x: 'type[Session]'): ...\n", True),
    (f"{SESSION}{READ}type X = 'list[Session]'\n", True),
    # no use, or none that stays
    (f"{SESSION}{READ}def g(x: 'list[Session]'): ...\n", False),
    (f'from typing import cast\n{SESSION}{READ}def g(x):\n    return cast("Session", x)\n', False),
    (f"{SESSION}{READ}def g(x):\n    return x.Session, x(Session=1), 'Session'\n", False),
    (f"{SESSION}{READ}def g(Session=1): ...\n", False),
    # what the module offers
    (f"{SESSION}{READ}__all__ = ['Session']\n", True),
    (f"{SESSION}{READ}__all__ = []\n__all__ += ['Session']\n", True),
    (f"{SESSION}{READ}__all__ = []\n__all__.append('Session')\n", True),
    (f"from sqlalchemy.orm import Session as Session\n{READ}", True),
]


@pytest.mark.parametrize(("source", "stays"), KEPT)
def test_whether_an_old_import_stays(tmp_path: Path, source: str, stays: bool) -> None:  # noqa: FBT001
    """It does when the module still uses the name, or offers it to others."""
    changed = convert_module(tmp_path, source)
    assert ("import AsyncSession\n" in changed, "from sqlalchemy.orm import Session" in changed) == (True, stays)


def test_an_import_whose_name_is_only_a_keyword(tmp_path: Path) -> None:
    """The word goes, but it was no use of the import."""
    source = (
        "import anyio\nfrom app.tools import load\nfrom vendor import limiter\n"
        "async def f(ctx):\n    await anyio.to_thread.run_sync(load, ctx, limiter=1)\n"
    )
    assert convert_module(tmp_path, source, tools=TOOLS) == (
        "from app.tools import load\nfrom vendor import limiter\nasync def f(ctx):\n    await load(ctx)\n"
    )


def test_the_module_that_has_the_new_name(tmp_path: Path) -> None:
    """It needs no import, as in the source of kwik itself."""
    database = (
        "from sqlalchemy.ext.asyncio import AsyncSession\nfrom sqlalchemy.orm import Session\n"
        "def create_session(e) -> Session: ...\ndef create_async_session(e) -> AsyncSession: ...\n"
        "def use(s: Session, e):\n    s.commit()\n    create_session(e).commit()\n"
    )
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["kwik.database:use"]\n',
        "src/kwik/database.py": database,
    }
    changed = convert_files(tmp_path, files).files["src/kwik/database.py"]
    assert changed.partition("async def use")[2] == (
        "(s: AsyncSession, e):\n    await s.commit()\n    await create_async_session(e).commit()\n"
    )
    assert changed.partition("async def use")[0] == database.partition("def use")[0]


def test_an_import_without_a_use_before(tmp_path: Path) -> None:
    """It may be there for what it does, so it stays."""
    source = f"from sqlalchemy.orm import Session, relationship\nimport asyncio\n{READ}"
    assert convert_module(tmp_path, source) == (
        f"{ASYNC_SESSION}from sqlalchemy.orm import relationship\nimport asyncio\n{READ_AFTER}"
    )


@pytest.mark.parametrize(
    ("other", "stays"),
    [
        ("from app.m import create_session\n", True),
        ("def g():\n    from app.m import create_session\n", True),
        ("from app.m import *\n", True),
        ("from app import m\nprint(m.create_session)\n", True),
        ("import app.m\napp.m.create_session(1)\n", True),
        ("from app import m\nprint(m.f)\n", False),
        ("from kwik.database import create_session\n", False),
    ],
)
def test_a_name_that_another_module_takes(tmp_path: Path, other: str, stays: bool) -> None:  # noqa: FBT001
    """An import stays for the other modules of the project that take the name from there."""
    changed = convert_module(tmp_path, f"from kwik.database import create_session\n{JOB}", other=other)
    old = "from kwik.database import create_session\n" if stays else ""
    assert changed == f"from kwik.database import create_async_session\n{old}{JOB_AFTER}"


def test_a_name_that_another_module_has(tmp_path: Path) -> None:
    """It takes no name from this one."""
    assert convert_module(tmp_path, f"{SESSION}{READ}", other="AsyncSession = 1\n") == f"{ASYNC_SESSION}{READ_AFTER}"


def test_a_package_keeps_its_imports(tmp_path: Path) -> None:
    """What ``__init__.py`` imports is what the package offers, but not what a function in it does."""
    late = "def g(e):\n    from kwik.database import create_session\n    create_session(e).commit()\n"
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.sub", "app.late"]\n',
        "src/app/sub/__init__.py": f"from kwik.database import create_session\n{JOB}",
        "src/app/late/__init__.py": late,
    }
    assert "import create_session" not in convert_files(tmp_path / "late", files).files["src/app/late/__init__.py"]
    changed = convert_files(tmp_path, files).files["src/app/sub/__init__.py"]
    assert changed == (
        "from kwik.database import create_async_session\nfrom kwik.database import create_session\n" + JOB_AFTER
    )


@pytest.mark.parametrize(
    ("header", "call", "new_header"),
    [
        ("from app.db import create_session\n", "create_session", ""),
        ("from app import db\n", "db.create_session", ""),
        ("from .db import create_session\n", "create_session", ""),
        ("from app.db import create_session, engine\nprint(engine)\n", "create_session", "from app.db import engine\n"),
    ],
)
def test_a_factory_that_another_module_passes_on(tmp_path: Path, header: str, call: str, new_header: str) -> None:
    """The new name comes from kwik, and the module that passed on the old one still does."""
    db = "from kwik.database import create_engine, create_session\nengine = create_engine(1)\n"
    files = {"src/app/m.py": f"{header}{JOB.replace('create_session', call)}", "src/app/db.py": db}
    done = convert_files(tmp_path, files).files
    rest = "print(engine)\n" if "print" in header else ""
    assert done["src/app/m.py"] == f"from kwik.database import create_async_session\n{new_header}{rest}{JOB_AFTER}"
    assert done["src/app/db.py"] == db


SHADOWED = [
    # the module, a function around the code, a class or a comprehension gives the name to something else
    ("AsyncSession = object()\n", READ),
    ("class AsyncSession: ...\n", READ),
    ("from vendor import AsyncSession\n", READ),
    ("import vendor as AsyncSession\n", READ),
    ("def g(AsyncSession): ...\n", READ),
    ("def g(x):\n    return [AsyncSession for AsyncSession in x]\n", READ),
    ("from app.tools import *\n", READ),
]


@pytest.mark.parametrize(("other", "body"), SHADOWED)
def test_a_name_that_is_taken(tmp_path: Path, other: str, body: str) -> None:
    """Another name stands for the new one."""
    changed = convert_module(tmp_path, f"{SESSION}{other}{body}", tools="class AsyncSession: ...\n")
    header = "from sqlalchemy.ext.asyncio import AsyncSession as SqlalchemyAsyncSession\n"
    assert changed == f"{header}{other}{READ_AFTER.replace('AsyncSession', 'SqlalchemyAsyncSession')}"


def test_a_factory_whose_name_is_taken(tmp_path: Path) -> None:
    """The names made for a function look like one, and the first that is free is taken."""
    header = "from kwik.database import create_session\n"
    taken = "create_async_session = 1\ndef g(kwik_create_async_session): ...\n"
    changed = convert_module(tmp_path, f"{header}{taken}{JOB}")
    alias = "kwik_create_async_session_2"
    assert changed == (
        f"from kwik.database import create_async_session as {alias}\n{taken}"
        f"{JOB_AFTER.replace('create_async_session', alias)}"
    )


def test_one_import_for_several_old_ones(tmp_path: Path) -> None:
    """Two names of the same factory give one import, and a function that has its own import keeps it apart."""
    source = (
        "from kwik.database import create_session\nfrom kwik.database import create_session as make\n"
        "def f(e):\n    create_session(e).commit()\n    make(e).commit()\n"
        "def g(e):\n    from kwik.database import create_session\n    create_session(e).commit()\n"
    )
    assert convert_module(tmp_path, source) == (
        "from kwik.database import create_async_session\n"
        "async def f(e):\n    await create_async_session(e).commit()\n    await create_async_session(e).commit()\n"
        "async def g(e):\n    await create_async_session(e).commit()\n"
    )


def test_an_import_in_one_function_of_two(tmp_path: Path) -> None:
    """The use of a name in one function says nothing of the import in another."""
    source = (
        "def f(e):\n    from kwik.database import create_session\n    create_session(e).commit()\n"
        "def g(e):\n    from kwik.database import create_session\n    return create_session\n"
    )
    assert convert_module(tmp_path, source) == (
        "async def f(e):\n    from kwik.database import create_async_session\n"
        "    await create_async_session(e).commit()\n"
        "def g(e):\n    from kwik.database import create_session\n    return create_session\n"
    )


def test_a_function_whose_import_has_no_use_left(tmp_path: Path) -> None:
    """A block does not stay empty."""
    source = (
        "from kwik.database import create_async_session\n"
        "def f(e):\n    if e:\n        # late\n"
        "        from kwik.database import create_session\n    create_session(e).commit()\n"
    )
    assert convert_module(tmp_path, source) == (
        "from kwik.database import create_async_session\n"
        "async def f(e):\n    if e:\n        pass\n        # late\n    await create_async_session(e).commit()\n"
    )


# -- what other hooks ask for ----------------------------------------------------------------------------------


def rewritten(tmp_path: Path, source: str, *hooks: type[Hook], **files: str) -> str:
    """Rewrite ``app.m``, whose functions are async, with the core and then ``hooks``; the result can be imported."""
    others = {f"src/app/{name}.py": text for name, text in files.items()}
    roots = '[tool.kwik-migrate]\nasync_roots = ["app.m"]\n'
    symbols = project(tmp_path, {"src/app/m.py": source, "pyproject.toml": roots} | others)
    module = symbols.index.modules["app.m"]
    config = Config.load(tmp_path)
    transformer = ModuleTransformer(
        analyse_(tmp_path, symbols), symbols.manifest, config, module, (CoreRewrites, *hooks)
    )
    changed = transformer.rewrite()
    (tmp_path / "src/app/m.py").write_text(changed)
    with imported(tmp_path) as converted:
        assert converted
    return changed


def _named(ask: Callable[[Hook, FunctionInfo], str]) -> type[Hook]:
    """Return a hook that puts the name that ``ask`` gives in the place of ``PLACE``."""

    class Named(Hook):
        def leave_Name(self, original: libcst.Name, updated: libcst.Name) -> libcst.Name:  # noqa: N802
            return updated.with_changes(value=ask(self, self.context.owner)) if original.value == "PLACE" else updated

    return Named


AtTheTop = _named(lambda hook, _: hook.context.imports.name_for("app.jobs.runner", hook.context.scope))
JOBS = "runner = other = 1\n"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # beside the first statement at the top that imports from the module, when the code runs after it
        ("import os\nfrom app.jobs import other\nimport re\n{}", "import os\nfrom app.jobs import runner\n"),
        ("import os\nfrom .jobs import other  # why\n{}", "import os\nfrom app.jobs import runner\nfrom .jobs"),
        # else at the start: there is none, it is not at the top, or it comes too late for the code
        ("import os\n{}", "import os\nfrom app.jobs import runner\n"),
        ("import os\nif os:\n    from app.jobs import other\n{}", "import os\nfrom app.jobs import runner\nif"),
        ("PLACE = 1\nx = PLACE\nfrom app.jobs import other\n{}", "from app.jobs import runner\nrunner = 1"),
        # there already
        ("from app.jobs import other, runner\n{}", "from app.jobs import other, runner\ndef f"),
    ],
)
def test_a_name_that_takes_the_place_of_none(tmp_path: Path, source: str, expected: str) -> None:
    """It is imported at the top of the module."""
    changed = rewritten(tmp_path, source.format("def f():\n    return PLACE\n"), AtTheTop, jobs=JOBS)
    assert changed.startswith(expected)
    assert changed.endswith("def f():\n    return runner\n")


class _Drops(Hook):
    """Leaves out what ``drop(...)`` has in it, whatever the hooks before have made of it."""

    def leave_Call(self, original: libcst.Call, updated: libcst.BaseExpression) -> libcst.BaseExpression:  # noqa: N802
        """Leave a call out."""
        is_dropped = isinstance(original.func, libcst.Name) and original.func.value == "drop"
        return libcst.Name("None") if is_dropped else updated


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # nothing uses the new name in the end, and nothing the old one
        ("    drop(create_session(e))\n", ""),
        ("    drop(create_session(e))\n    create_session(e).commit()\n", "create_async_session"),
        ("    drop(create_session(e))\n    print(create_session)\n", "create_session"),
    ],
)
def test_a_name_that_no_code_has_in_the_end(tmp_path: Path, body: str, expected: str) -> None:
    """A later hook may drop what an earlier one has edited."""
    changed = rewritten(
        tmp_path, f"from vendor import drop\nfrom kwik.database import create_session\ndef f(e):\n{body}", _Drops
    )
    imports = changed.partition("def f")[0].removesuffix("async ")
    assert imports == (f"from kwik.database import {expected}\n" if expected else "")


class _Inside(Hook):
    """Has each function with ``PLACE`` in it import the runner for itself, and use one more name of that word."""

    def leave_Name(self, original: libcst.Name, updated: libcst.Name) -> libcst.Name:  # noqa: N802
        """Ask for the name, and then for another that ends in the same word."""
        if original.value == "OTHER":
            return updated.with_changes(value=self.context.imports.name_for("vendor.runner", self.context.scope))
        if original.value != "PLACE":
            return updated
        return updated.with_changes(value=self.context.imports.name_inside("app.jobs.runner", self.context.scope)[0])

    def leave_FunctionDef(  # noqa: N802
        self, original: libcst.FunctionDef, updated: libcst.FunctionDef
    ) -> libcst.FunctionDef:
        """Put the import first."""
        scope = self.context.symbols.owners[original].scope
        _, statement = self.context.imports.name_inside("app.jobs.runner", scope)
        lines = [] if statement is None else [statement]
        return updated.with_changes(body=updated.body.with_changes(body=[*lines, *updated.body.body]))


INSIDE = [
    ("def f():\n    return PLACE\n", "def f():\n    from app.jobs import runner\n    return runner\n"),
    # the module has it, for every function
    ("from app.jobs import runner\ndef f():\n    return PLACE\n", "return runner\n"),
    ("def f():\n    return PLACE\nfrom app import jobs\nfrom app.jobs import runner as run\n", "return run\n"),
    # not always, or something else
    (
        "if 1:\n    from app.jobs import runner\ndef f():\n    return PLACE\n",
        "def f():\n    from app.jobs import runner as app_runner\n    return app_runner\n",
    ),
    (
        "runner = 1\ndef f():\n    return PLACE\n",
        "def f():\n    from app.jobs import runner as app_runner\n    return app_runner\n",
    ),
    # a name that is asked for later cannot be the same
    (
        "def f():\n    return PLACE, OTHER, PLACE\n",
        "def f():\n    from app.jobs import runner\n    return runner, vendor_runner, runner\n",
    ),
]


@pytest.mark.parametrize(("source", "expected"), INSIDE)
def test_a_name_that_a_function_imports_for_itself(tmp_path: Path, source: str, expected: str) -> None:
    """The hook gets the statement, unless the module has the name, and the same name each time it asks."""
    changed = rewritten(tmp_path, source, _Inside, jobs=JOBS)
    assert expected in changed
    with imported(tmp_path) as module:
        assert module.f() in {1, (1, module.vendor_runner, 1) if "OTHER" in source else 1}


class _Probes(Hook):
    """Asks for the runner by the path of its definition, and then by the one that a package offers."""

    def leave_Name(self, original: libcst.Name, updated: libcst.Name) -> libcst.Name:  # noqa: N802
        """Import it at the top when the module does not have it."""
        if original.value != "PLACE":
            return updated
        imports, scope = self.context.imports, self.context.scope
        name, statement = imports.name_inside("app.jobs.runners.runner", scope)
        return updated.with_changes(value=name if statement is None else imports.name_for("app.jobs.runner", scope))


@pytest.mark.parametrize("header", ["", "from app.jobs import runner\n", "from app.jobs.runners import runner\n"])
def test_one_thing_with_two_paths(tmp_path: Path, header: str) -> None:
    """Asking for a name does not take it from the same thing by another path."""
    files = {
        "pyproject.toml": '[tool.kwik-migrate]\nasync_roots = ["app.m"]\n',
        "src/app/m.py": f"{header}def f():\n    return PLACE\n",
        "src/app/jobs/__init__.py": "from app.jobs.runners import runner\n",
        "src/app/jobs/runners.py": "runner = object()\n",
    }
    symbols = project(tmp_path, files)
    transformer = ModuleTransformer(
        analyse_(tmp_path, symbols),
        symbols.manifest,
        Config.load(tmp_path),
        symbols.index.modules["app.m"],
        (CoreRewrites, _Probes),
    )
    header = header or "from app.jobs import runner\n"
    assert transformer.rewrite() == f"{header}def f():\n    return runner\n"
