"""
Tests of `use_settings`, of the settings that kwik reads, and of the one function that says which state a request has.

The settings belong to the process and are given once. So the tests give them to a part of their own, which the fixture
`settings_part` puts in the place of kwik's, or run in a process of their own.
"""

import ast
import asyncio
import copy
import functools
import inspect
import io
import pickle
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, NoReturn

import pytest
from fastapi import APIRouter, BackgroundTasks, FastAPI, Request, UploadFile, WebSocket
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import SecretStr, ValidationError
from starlette.testclient import TestClient

import kwik
import kwik.settings
from kwik import Kwik
from kwik._parts import PARTS
from kwik._state import ServedFastAPI, running_now, state_of
from kwik.concurrency import run_blocking
from kwik.core.password_policy import configure_password_policy, password_min_length
from kwik.crud import crud_users
from kwik.dependencies import Pagination  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.dependencies import Settings as SettingsOfTheRequest  # noqa: TC001 - FastAPI resolves annotations at runtime
from kwik.logging import logger
from kwik.mail import Email, MailSettings, SmtpSender
from kwik.runner import AsyncRunner
from kwik.settings import BaseKwikSettings, UploadSettings, _current_settings, _SettingsPart, use_settings
from kwik.testing import KwikClient, using
from kwik.utils import delete_file, file_response, find_file, store_file
from tests.support import converse, running

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator, Iterator

    from starlette.types import ASGIApp, Receive, Scope, Send

SOURCES = Path(kwik.__file__).parent
PROCESS, FIRST, SECOND, GIVEN, SET = "the process", "first", "second", "given by a test", "set"
SECRET = "nobody-may-read-this"
THREADS = 2
WAIT_SECONDS = 10
# How long a thread takes to make something: long enough that the other one comes meanwhile.
MAKING_SECONDS = 0.2
STRICTER = 31


class Settings(BaseKwikSettings):
    """The settings of an application."""

    COMPANY: str = PROCESS
    BADGE: SecretStr = SecretStr(SECRET)


class SettingsWithAHash(Settings):
    """Settings with a hash. kwik's own have none, also when they are frozen: some fields are lists."""

    def __hash__(self) -> int:
        """Return the hash of one field."""
        return hash(self.COMPANY)


class MailingSettings(Settings, MailSettings):
    """Settings with a mail server."""

    MAIL_HOST: str = "mail.example.com"
    MAIL_FROM: str = "library@example.com"


class NeedySettings(Settings):
    """Settings with a field that has no default."""

    LICENCE: str


@pytest.fixture
def part(monkeypatch: pytest.MonkeyPatch) -> _SettingsPart:
    """Put a part that nobody has used in the place of kwik's, for this test."""
    part = _SettingsPart()
    monkeypatch.setattr(kwik.settings, "_part", part)
    monkeypatch.setitem(PARTS, "settings", part)
    return part


@pytest.fixture
def own(part: _SettingsPart) -> Settings:  # noqa: ARG001 - the object belongs to that one
    """Return the object of an application that has given its class."""
    return use_settings(Settings)


@pytest.fixture
def _password_policy() -> Generator[None]:
    """Put the shortest length of a password back, which belongs to the process."""
    before = password_min_length()
    yield
    configure_password_policy(min_length=before)


def make_settings() -> Settings:
    """Return settings, as a function of an application does whose class nobody knows before."""
    return Settings()


def pickled(given: Settings, protocol: int | None = None) -> Settings:
    """Return what comes out of a pickle, in which a process pool or a queue hands on its arguments."""
    (out,) = pickle.loads(pickle.dumps((given,), protocol))  # noqa: S301 - made in this line
    return out


def unmade() -> NoReturn:
    """Fail the test: nothing should have asked for settings."""
    pytest.fail("the settings were made")


def upload() -> UploadFile:
    """Return an upload of a few bytes."""
    return UploadFile(io.BytesIO(b"a file"))


def run_python(script: str) -> str:
    """Run the script in a new interpreter, and return what it prints."""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)  # noqa: S603 - the script is this module's own
    assert done.returncode == 0, done.stderr
    return done.stdout


class Reading(NamedTuple):
    """A place that takes the application out of something."""

    module: str
    function: str
    code: str


# What may take the application itself. The first two need it and not its state: its exception handlers and its routes.
# All others have an object with an application, as a `Kwik` or a client of a test, and no request.
OF_AN_APPLICATION = {
    Reading("exceptions/handler.py", "_handler_of_the_application", "request.app"),
    Reading("_routes.py", "path_of_route", "scope.get('app')"),
    Reading("applications/gunicorn.py", "KwikGunicornApplication", "gunicorn.app"),
    Reading("applications/run.py", "run", "kwik_app.app"),
    Reading("testing/client.py", "IdentityAwareTestClient._app_state_attribute", "getattr(self._client, 'app', None)"),
    Reading("testing/client.py", "IdentityAwareTestClient._store", "self._client.app"),
    Reading("testing/client.py", "IdentityAwareTestClient._committed_session", "self._client.app"),
    Reading("testing/fixtures/app_client.py", "client", "kwik_app.app"),
    Reading("testing/fixtures/concurrent.py", "_sessions_on_a_clone", "kwik_app.app"),
    Reading("testing/fixtures/concurrent.py", "client_on_a_clone", "kwik_app.app"),
}


def takes_the_application(node: ast.AST) -> bool:
    """Return whether an expression is `x.app`, `x["app"]`, `x.get("app")` or `getattr(x, "app")`."""
    match node:
        # The application that a middleware is around is no matter of a request.
        case ast.Attribute(value=ast.Name(id="self"), attr="app"):
            return False
        case ast.Attribute(attr="app") | ast.Subscript(slice=ast.Constant(value="app")):
            return True
        case ast.Call(func=ast.Attribute(attr="get" | "pop"), args=[ast.Constant(value="app"), *_]):
            return True
        case ast.Call(func=ast.Name(id="getattr"), args=[_, ast.Constant(value="app"), *_]):
            return True
    return False


def readings_in(module: str, node: ast.AST, function: str = "") -> Iterator[Reading]:
    """Yield the places below a node, each with the path of the function or the class around it."""
    for child in ast.iter_child_nodes(node):
        inside = function
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            inside = f"{function}.{child.name}".removeprefix(".")
        if takes_the_application(child):
            yield Reading(module, function, ast.unparse(child))
        yield from readings_in(module, child, inside)


def test_one_function_reads_the_state_of_a_request() -> None:
    """Every other place asks `state_of`, so that the state of a request can be another than that of its application."""
    found = {
        reading
        for path in SOURCES.rglob("*.py")
        if path != SOURCES / "_state.py"
        for reading in readings_in(path.relative_to(SOURCES).as_posix(), ast.parse(path.read_text("utf-8")))
    }

    assert found == OF_AN_APPLICATION


def test_the_walk_finds_each_way_to_take_the_application() -> None:
    """A search for `.app.state` would miss all but the first."""
    ways = ["request.app.state", "request.app", "scope['app']", "scope.get('app')", "getattr(request, 'app', None)"]

    assert [len(list(readings_in("", ast.parse(way)))) for way in ways] == [1] * len(ways)


class TestUseSettings:
    """What `use_settings` takes, and when."""

    @pytest.mark.usefixtures("part")
    @pytest.mark.parametrize("make", [Settings, make_settings, functools.partial(Settings, COMPANY=PROCESS)])
    def test_a_class_or_a_function_makes_the_settings_at_the_first_read(self, make: Callable[[], Settings]) -> None:
        """And not before, nor a second time."""
        made: list[Settings] = []

        def count() -> Settings:
            made.append(make())
            return made[-1]

        own = use_settings(count)
        assert made == []

        assert (own.COMPANY, own.COMPANY) == (PROCESS, PROCESS)
        assert len(made) == 1

    @pytest.mark.usefixtures("part")
    @pytest.mark.parametrize(
        ("wrong", "got"),
        [
            (Settings(), "an instance of tests.test_use_settings.Settings"),
            (UploadSettings, repr(UploadSettings)),
            (None, "an instance of builtins.NoneType"),
        ],
    )
    def test_an_instance_or_something_else_is_refused(self, wrong: Any, got: str) -> None:  # noqa: ANN401 - what nobody should give
        """The error has the line to write, and no value."""
        with pytest.raises(TypeError) as raised:
            use_settings(wrong)

        assert str(raised.value) == (
            "use_settings takes a class derived from BaseKwikSettings or a function that returns an instance of one, "
            f"as use_settings(Settings), and got {got}"
        )

    def test_what_it_has_returned_is_refused(self, own: Settings) -> None:
        """It would hand on to itself."""
        with pytest.raises(TypeError, match=r"and got what use_settings has returned$"):
            use_settings(own)  # type: ignore[arg-type]

    @pytest.mark.usefixtures("part")
    @pytest.mark.parametrize("returned", [None, SecretStr(SECRET), UploadSettings()])
    def test_a_function_that_returns_something_else_is_refused_at_the_first_read(self, returned: object) -> None:
        """The error names the function and the class, and shows no value."""

        def make() -> Any:  # noqa: ANN401 - what nobody should return
            return returned

        own = use_settings(make)

        with pytest.raises(TypeError, match=rf"make, given to use_settings, .*\.{type(returned).__name__}$"):
            own.COMPANY  # noqa: B018 - the read

    @pytest.mark.usefixtures("part")
    def test_a_function_that_returns_the_object_is_refused(self) -> None:
        """It would hand on to itself without end."""
        own: Settings = use_settings(lambda: own)

        with pytest.raises(TypeError, match="and returned what use_settings has returned"):
            own.COMPANY  # noqa: B018 - the read

    @pytest.mark.usefixtures("part")
    def test_a_function_that_reads_the_object_is_refused_at_the_first_read(self) -> None:
        """It would ask for what it is to make. The next read says the same, and no value is shown."""

        def make() -> Settings:
            return Settings(SECRET_KEY=SECRET, COMPANY=own.COMPANY)

        own = use_settings(make)

        for _ in range(2):
            with pytest.raises(RuntimeError, match=r"make reads the settings that it is to make") as raised:
                own.COMPANY  # noqa: B018 - the read
            assert type(raised.value) is RuntimeError
            assert SECRET not in str(raised.value)

    def test_a_second_call_is_refused(self, own: Settings) -> None:
        """The error names what was given, and nothing changes."""
        with pytest.raises(RuntimeError, match=r"^use_settings was called already, with tests.*\.Settings$"):
            use_settings(SettingsWithAHash)

        assert own.__class__ is Settings

    @pytest.mark.usefixtures("part")
    def test_the_next_read_tries_again_after_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The error comes as it is, and shows no value of the settings."""
        monkeypatch.setenv("KWIK_BADGE", SECRET)
        own = use_settings(NeedySettings)

        for _ in range(2):
            with pytest.raises(ValidationError, match="LICENCE") as raised:
                own.COMPANY  # noqa: B018 - the read
            assert SECRET not in str(raised.value)
        monkeypatch.setenv("KWIK_LICENCE", SET)

        assert own.LICENCE == SET

    @pytest.mark.usefixtures("part")
    def test_two_threads_that_read_first_get_one_instance(self) -> None:
        """The second waits while the first makes it."""
        made: list[Settings] = []

        def make() -> Settings:
            made.append(Settings())
            time.sleep(MAKING_SECONDS)
            return made[-1]

        own = use_settings(make)
        start = threading.Barrier(THREADS)

        def read() -> SecretStr:
            start.wait(timeout=WAIT_SECONDS)
            return own.BADGE

        with ThreadPoolExecutor(THREADS) as pool:
            first, second = [read.result(WAIT_SECONDS) for read in [pool.submit(read) for _ in range(THREADS)]]

        assert first is second
        assert len(made) == 1


class TestTheObject:
    """What `use_settings` returns reads as the settings do."""

    @pytest.mark.parametrize("show", [repr, str, lambda shown: f"{shown}", lambda shown: f"{shown!r}", "{:}".format])
    def test_it_shows_what_the_settings_show(self, own: Settings, show: Callable[[object], str]) -> None:
        """So the secrets stay hidden."""
        own.SECRET_KEY = SECRET

        shown = show(own)

        assert shown == show(Settings(SECRET_KEY=SECRET))
        assert PROCESS in shown
        assert SECRET not in shown

    def test_it_is_equal_to_equal_settings(self, own: Settings) -> None:
        """In both directions, also when the comparison is the first read, and to itself."""
        same, other = Settings(), Settings(COMPANY=FIRST)

        assert same == own
        assert own == same
        assert own == own  # noqa: PLR0124 - what is asked
        assert other != own
        assert own != other
        assert own != PROCESS

    @pytest.mark.usefixtures("part")
    def test_settings_of_a_function_are_equal_at_the_first_read_too(self) -> None:
        """Their class is not known before."""
        assert Settings() == use_settings(make_settings)

    def test_it_is_what_pydantic_makes_of_it(self, own: Settings) -> None:
        """`dict` asks for the pairs, and a copy with other values is one of the settings."""
        assert dict(own) == dict(Settings())
        assert own.model_dump() == Settings().model_dump()
        assert type(own.model_copy(update={"COMPANY": SET})) is Settings

    @pytest.mark.usefixtures("part")
    def test_it_has_a_hash_only_if_the_settings_have_one(self) -> None:
        """Those of kwik have none."""
        own = use_settings(SettingsWithAHash)

        assert hash(own) == hash(PROCESS)
        with using(settings=Settings()), pytest.raises(TypeError, match="unhashable"):
            hash(own)

    @pytest.mark.parametrize("copied", [copy.copy, copy.deepcopy, pickled])
    def test_a_copy_is_one_of_the_settings_in_use(self, own: Settings, copied: Callable[[Settings], Settings]) -> None:
        """A change of it changes nothing else, and it is an argument as every other instance."""
        with using(settings=SettingsWithAHash(COMPANY=GIVEN)):
            of_the_block = copied(own)
        copy_of_it = copied(own)
        copy_of_it.COMPANY = SET

        assert (type(of_the_block), of_the_block.COMPANY) == (SettingsWithAHash, GIVEN)
        assert (type(copy_of_it), own.COMPANY) == (Settings, PROCESS)
        assert Kwik(settings=copy_of_it, api_router=APIRouter()).settings is copy_of_it

    @pytest.mark.usefixtures("part")
    @pytest.mark.parametrize("make", [Settings, make_settings])
    def test_a_pickle_makes_them_as_a_read_does(self, make: Callable[[], Settings]) -> None:
        """In every protocol what comes out is an instance, as another process needs it, which has no such object."""
        own = use_settings(make)

        for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
            out = pickled(own, protocol)
            assert type(out) is Settings
            assert out == own

    def test_its_class_is_known_before_anything_is_made(self, part: _SettingsPart) -> None:
        """Neither that nor a question of pytest makes the settings, which may lack a variable then."""
        own = use_settings(Settings)

        assert own.__class__ is Settings
        assert isinstance(own, Settings)
        assert not isinstance(own, MailSettings)
        # What some versions of pydantic read for that.
        assert own.__pydantic_decorators__ is Settings.__pydantic_decorators__
        assert not inspect.isclass(own)
        for name in ("_mock_name", "_is_coroutine_marker", "__wrapped__"):
            with pytest.raises(AttributeError, match=name):
                getattr(own, name)
        assert part.in_use() is None

    @pytest.mark.usefixtures("part")
    def test_the_class_of_a_function_is_known_when_it_has_run(self) -> None:
        """Before that it is the class of kwik."""
        own = use_settings(make_settings)
        assert own.__class__ is BaseKwikSettings

        assert own.COMPANY == PROCESS
        assert own.__class__ is Settings

    def test_setting_an_attribute_reaches_the_settings_in_use(self, own: Settings, part: _SettingsPart) -> None:
        """And `monkeypatch` puts back what was there."""
        made = part.current()

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(own, "COMPANY", SET)
            assert made.COMPANY == SET  # type: ignore[attr-defined]
        assert made.COMPANY == PROCESS  # type: ignore[attr-defined]
        assert made == Settings()

    def test_setting_its_class_has_the_lines_to_write(self, own: Settings) -> None:
        """A class for the application, and an instance for a test."""
        with pytest.raises(TypeError) as raised:
            own.__class__ = SettingsWithAHash
        assert str(raised.value) == (
            "call use_settings(SettingsWithAHash) beside your models; "
            "in a test, kwik.testing.using(settings=SettingsWithAHash())"
        )

    def test_a_test_module_that_pytest_collects_makes_nothing(self, pytester: pytest.Pytester) -> None:
        """It imports the settings of an application whose variables are not set."""
        pytester.makepyfile(
            app=(
                "from kwik.settings import BaseKwikSettings, use_settings\n\n"
                "class Settings(BaseKwikSettings):\n    LICENCE: str\n\nsettings = use_settings(Settings)\n"
            ),
            test_it="from app import settings\n\ndef test_it():\n    assert settings is not None\n",
        )

        result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--doctest-modules", timeout=WAIT_SECONDS * 6)

        result.assert_outcomes(passed=1)


def with_values(database: BaseKwikSettings, **values: object) -> Settings:
    """Return settings of an application with the database of the tests."""
    return Settings(**database.model_dump() | values)


class AnswerAround:
    """A middleware that answers one path itself, outside of all others."""

    def __init__(self, app: ASGIApp, answer: Callable[[], str]) -> None:
        """Keep the application and the answer."""
        self.app, self.answer = app, answer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer, or pass the call on."""
        if scope["type"] == "http" and scope["path"].endswith("/middleware"):
            await JSONResponse(self.answer())(scope, receive, send)
        else:
            await self.app(scope, receive, send)


HTTP_PLACES = ["endpoint", "sync", "thread", "task", "stream", "handler", "middleware", "background"]


class Served:
    """An application whose every place notes the company that it reads."""

    def __init__(self, own: Settings, settings: Settings | None) -> None:
        """Make it with its settings."""
        self.own = own
        self.seen: dict[str, str] = {}
        router = APIRouter(lifespan=self.lifespan)
        router.get("/endpoint")(self.endpoint)
        router.get("/sync")(self.sync)
        router.get("/thread")(self.thread)
        router.get("/task")(self.task)
        router.get("/stream")(self.stream)
        router.get("/handler")(self.fail)
        router.get("/background")(self.background)
        router.websocket("/socket")(self.socket)
        self.kwik = Kwik(settings=settings, api_router=router, seed_db=self.seed)
        self.app = self.kwik.app
        self.app.exception_handler(LookupError)(self.answer_an_error)
        self.app.add_middleware(AnswerAround, answer=self.read)

    def read(self) -> str:
        """Return the company that somebody reads here."""
        return self.own.COMPANY

    async def read_later(self) -> str:
        """Return the company after the loop has done something else."""
        await asyncio.sleep(0)
        return self.own.COMPANY

    async def endpoint(self) -> str:
        """Read on the event loop."""
        return self.own.COMPANY

    def sync(self) -> str:
        """Read in the worker thread of a sync endpoint."""
        return self.own.COMPANY

    async def thread(self) -> str:
        """Read in a thread for blocking work."""
        return await run_blocking(self.read)

    async def task(self) -> str:
        """Read in a task of the endpoint."""
        return await asyncio.create_task(self.read_later())

    async def stream(self) -> StreamingResponse:
        """Read while the body is sent."""

        async def body() -> AsyncGenerator[str]:
            yield f'"{await self.read_later()}"'

        return StreamingResponse(body(), media_type="application/json")

    async def fail(self) -> str:
        """Raise what the handler answers."""
        raise LookupError

    async def answer_an_error(self, _request: Request, _error: Exception) -> JSONResponse:
        """Read in the handler of an error."""
        return JSONResponse(self.own.COMPANY)

    async def background(self, tasks: BackgroundTasks) -> str:
        """Let a task read after the answer."""
        tasks.add_task(lambda: self.seen.update(background=self.own.COMPANY))
        return ""

    async def socket(self, socket: WebSocket) -> None:
        """Read for a WebSocket."""
        await socket.accept()
        await socket.send_text(self.own.COMPANY)
        await socket.close()

    async def seed(self, _session: object, _settings: object) -> None:
        """Read in the seed."""
        self.seen["seed"] = self.own.COMPANY

    @asynccontextmanager
    async def lifespan(self, _app: FastAPI) -> AsyncGenerator[None]:
        """Read in the lifespan, and in a task of it that is still there when requests come."""
        self.seen["lifespan"] = self.own.COMPANY
        self.seen["task of the lifespan"] = await asyncio.create_task(self.read_later())
        yield
        self.seen["shutdown"] = self.own.COMPANY


OF_THE_LIFESPAN = ("seed", "lifespan", "task of the lifespan", "shutdown")


class TestWhoseSettings:
    """In a request the object has the settings of the application that serves it."""

    async def test_each_place_reads_those_of_the_application_that_serves(
        self, own: Settings, settings: BaseKwikSettings
    ) -> None:
        """With two applications in one process, whose values are not those of the process."""
        served = {company: Served(own, with_values(settings, COMPANY=company)) for company in (FIRST, SECOND)}
        answers: dict[tuple[str, str], str] = {}

        async with running(served[FIRST].app), running(served[SECOND].app):
            for place in HTTP_PLACES:
                for company, application in served.items():
                    async with KwikClient(application.app) as client:
                        answers[place, company] = (await client.get(f"/api/v1/{place}")).json()
            for company, application in served.items():
                answers["background", company] = application.seen["background"]
                sent = await converse(application.app, "/api/v1/socket")
                answers["socket", company] = sent[1]["text"]
            assert own.COMPANY == PROCESS

        for company, application in served.items():
            answers |= {(place, company): application.seen[place] for place in OF_THE_LIFESPAN}
        places = [*HTTP_PLACES, "socket", *OF_THE_LIFESPAN]
        assert answers == {(place, company): company for place in places for company in served}

    def test_a_server_starts_the_application_with_its_own(self, own: Settings, settings: BaseKwikSettings) -> None:
        """It calls the application for the lifespan too."""
        application = Served(own, with_values(settings, COMPANY=FIRST))

        with TestClient(application.app) as client:
            assert client.get("/api/v1/endpoint").json() == FIRST

        assert application.seen == dict.fromkeys(OF_THE_LIFESPAN, FIRST)

    async def test_the_seed_has_them_when_only_the_lifespan_runs(
        self, own: Settings, settings: BaseKwikSettings
    ) -> None:
        """As with the function that Starlette has for it, which does not call the application."""
        application = Served(own, with_values(settings, COMPANY=FIRST))

        async with application.app.router.lifespan_context(application.app):
            pass

        assert application.seen["seed"] == FIRST

    def test_a_mounted_application_reads_its_own(self, own: Settings) -> None:
        """Also without a lifespan, which nobody runs for it. One that no `Kwik` has made has those around it."""

        async def read(_request: Request) -> PlainTextResponse:
            return PlainTextResponse(own.COMPANY)

        outer, inner = (Kwik(settings=Settings(COMPANY=each), api_router=APIRouter()).app for each in (FIRST, SECOND))
        plain = FastAPI()
        for app in (outer, inner, plain):
            app.add_route("/company", read)
        outer.mount("/inner", inner)
        outer.mount("/plain", plain)
        client = TestClient(outer)

        read_at = {path: client.get(path).text for path in ("/company", "/inner/company", "/plain/company")}

        assert read_at == {"/company": FIRST, "/inner/company": SECOND, "/plain/company": FIRST}
        assert own.COMPANY == PROCESS

    def test_its_class_in_a_request_is_that_of_the_application(self, own: Settings) -> None:
        """So `isinstance` tells whether the application that serves has a mail server."""

        async def look(_request: Request) -> JSONResponse:
            return JSONResponse([isinstance(own, MailSettings), own.__class__ is MailingSettings])

        app = Kwik(settings=MailingSettings(), api_router=APIRouter()).app
        app.add_route("/", look)

        assert TestClient(app).get("/").json() == [True, True]
        assert own.__class__ is Settings

    async def test_those_on_the_state_count(self, own: Settings, settings: BaseKwikSettings) -> None:
        """They are what the dependency `Settings` gives, also when somebody has put others there."""
        application = Served(own, with_values(settings, COMPANY=FIRST))

        async with running(application.app), KwikClient(application.app) as client:
            application.app.state.settings = with_values(settings, COMPANY=SECOND)
            assert (await client.get("/api/v1/endpoint")).json() == SECOND

    async def test_the_object_on_the_state_is_the_settings_of_the_process(
        self, part: _SettingsPart, settings: BaseKwikSettings
    ) -> None:
        """As it is for the argument of `Kwik`, and for what kwik itself reads from the state."""
        own = use_settings(lambda: with_values(settings, PAGINATION_MAX_LIMIT=1))
        router = APIRouter()

        @router.get("/")
        async def read(of_the_request: SettingsOfTheRequest, _page: Pagination) -> list[str]:
            return [own.COMPANY, own.__class__.__name__, of_the_request.COMPANY]  # type: ignore[attr-defined]

        kwik_app = Kwik(settings=with_values(settings, COMPANY=FIRST), api_router=router)
        async with running(kwik_app.app), KwikClient(kwik_app.app) as client:
            kwik_app.app.state.settings = own
            # The first read of all, which makes the settings.
            assert part.in_use() is None
            answers = [await client.get(f"/api/v1/?limit={limit}") for limit in (1, 2)]

        assert answers[0].json() == [PROCESS, "Settings", PROCESS]
        assert answers[1].status_code == HTTPStatus.UNPROCESSABLE_CONTENT

    async def test_setting_an_attribute_in_a_request_reaches_its_application(
        self, own: Settings, settings: BaseKwikSettings
    ) -> None:
        """And not the process."""
        router = APIRouter()

        @router.get("/")
        async def change(of_the_request: SettingsOfTheRequest) -> bool:
            own.COMPANY = SET
            return own == of_the_request

        kwik_app = Kwik(settings=with_values(settings, COMPANY=FIRST), api_router=router)
        async with running(kwik_app.app), KwikClient(kwik_app.app) as client:
            assert (await client.get("/api/v1/")).json() is True

        assert kwik_app.settings.COMPANY == SET  # type: ignore[attr-defined]
        assert own.COMPANY == PROCESS

    async def test_using_counts_around_and_inside_of_a_request(self, own: Settings, settings: BaseKwikSettings) -> None:
        """It comes before the application that serves, for what the object reads and not for the state."""
        router = APIRouter()

        @router.get("/")
        async def read(of_the_request: SettingsOfTheRequest) -> list[str]:
            around = own.COMPANY
            with using(settings=Settings(COMPANY=SET)):
                inside = own.COMPANY
            return [around, inside, own.COMPANY, of_the_request.COMPANY]  # type: ignore[attr-defined]

        kwik_app = Kwik(settings=with_values(settings, COMPANY=FIRST), api_router=router)
        async with running(kwik_app.app), KwikClient(kwik_app.app) as client:
            with using(settings=Settings(COMPANY=GIVEN)):
                with_using = (await client.get("/api/v1/")).json()
            without = (await client.get("/api/v1/")).json()

        assert with_using == [GIVEN, SET, GIVEN, FIRST]
        assert without == [FIRST, SET, FIRST, FIRST]

    def test_using_refuses_a_class_and_the_object(self, own: Settings) -> None:
        """The errors have the line to write."""
        start = (
            r"^using\(settings=\.\.\.\) takes an instance of BaseKwikSettings, as using\(settings=Settings\(\)\), and"
        )

        for wrong in (Settings, own, UploadSettings()):
            with pytest.raises(TypeError, match=start), using(settings=wrong):  # type: ignore[arg-type]
                pytest.fail("the block has begun")

    async def test_a_function_that_is_called_in_a_request_reads_those_of_the_process(
        self, part: _SettingsPart, settings: BaseKwikSettings
    ) -> None:
        """What it makes is for the process, whoever reads first."""
        during: list[object] = []

        def make() -> Settings:
            during.append(running_now())
            return Settings()

        use_settings(make)
        router = APIRouter()
        router.get("/")(lambda: str(part.of_process().COMPANY))  # type: ignore[attr-defined]
        kwik_app = Kwik(settings=with_values(settings, COMPANY=FIRST), api_router=router)

        async with running(kwik_app.app), KwikClient(kwik_app.app) as client:
            assert (await client.get("/api/v1/")).json() == PROCESS

        assert during == [None]


class TestKwik:
    """The application takes an argument, else what `use_settings` was given."""

    def test_it_takes_those_of_the_process(self, own: Settings, part: _SettingsPart) -> None:
        """Without an argument and with the object: the settings themselves, since the object may read others later."""
        for kwik_app in (Kwik(api_router=APIRouter()), Kwik(settings=own, api_router=APIRouter())):
            assert kwik_app.settings is part.of_process()

    async def test_the_object_as_the_argument_ends_in_no_recursion(
        self, part: _SettingsPart, settings: BaseKwikSettings
    ) -> None:
        """The state has the settings themselves."""
        own = use_settings(lambda: with_values(settings))
        application = Served(own, own)

        async with running(application.app), KwikClient(application.app) as client:
            assert application.app.state.settings is part.of_process()
            assert (await client.get("/api/v1/endpoint")).json() == PROCESS

    def test_an_argument_wins(self, part: _SettingsPart) -> None:
        """And makes nothing of the others."""
        use_settings(Settings)
        argument = Settings(COMPANY=FIRST)

        assert Kwik(settings=argument, api_router=APIRouter()).settings is argument
        assert part.in_use() is None

    def test_it_takes_what_using_gives(self, own: Settings) -> None:
        """It keeps them after the block."""
        given = Settings(COMPANY=GIVEN)

        with using(settings=given):
            made = [Kwik(api_router=APIRouter()), Kwik(settings=own, api_router=APIRouter())]

        assert [kwik_app.settings is given for kwik_app in made] == [True, True]

    def test_it_never_takes_those_of_an_application_that_serves(self, own: Settings) -> None:
        """One that is made during a request is another application."""
        made: list[BaseKwikSettings] = []

        async def make(_request: Request) -> PlainTextResponse:
            made.extend(Kwik(settings=each, api_router=APIRouter()).settings for each in (None, own))
            return PlainTextResponse("")

        outer = Kwik(settings=Settings(COMPANY=FIRST), api_router=APIRouter()).app
        outer.add_route("/", make)
        TestClient(outer).get("/")

        assert [each.COMPANY for each in made] == [PROCESS, PROCESS]  # type: ignore[attr-defined]

    @pytest.mark.usefixtures("part")
    def test_without_settings_the_error_names_both_ways(self) -> None:
        """As for the other two that need some."""
        ways = {
            "Kwik": (lambda: Kwik(api_router=APIRouter()), "Kwik(settings=Settings(), ...)"),
            "AsyncRunner": (AsyncRunner, "AsyncRunner(Settings)"),
            "SmtpSender": (SmtpSender, "SmtpSender(MailSettings())"),
        }

        for who, (make, line) in ways.items():
            with pytest.raises(TypeError) as raised:
                make()
            assert str(raised.value) == (
                f"{who} has no settings: write `settings = use_settings(Settings)` beside your models, in a module "
                f"that is imported before this line runs, or give them here, as {line}"
            )

    def test_an_argument_is_no_use_of_the_part(self, part: _SettingsPart) -> None:
        """The application can give its own afterwards."""
        Kwik(settings=Settings(), api_router=APIRouter())
        AsyncRunner(Settings).run(asyncio.sleep, 0)

        use_settings(Settings)

        assert part.is_given

    def test_the_application_is_one_of_fastapi(self) -> None:
        """Code that looks for its class finds it."""
        app = Kwik(settings=Settings(), api_router=APIRouter()).app

        assert isinstance(app, ServedFastAPI)
        assert isinstance(app, FastAPI)


class TestAsyncRunner:
    """A run has the settings of its factory, else those of the process."""

    def test_a_run_has_the_settings_of_its_factory(self, own: Settings) -> None:
        """Also in a thread and a task of it. After the run the thread has those of the process again."""
        runner = AsyncRunner(lambda: Settings(COMPANY=FIRST))

        async def read() -> list[str]:
            return [own.COMPANY, await run_blocking(lambda: own.COMPANY), await asyncio.create_task(later())]

        async def later() -> str:
            return own.COMPANY

        assert runner.run(read) == [FIRST] * 3
        assert own.COMPANY == PROCESS

    def test_without_a_factory_it_has_those_of_the_process(self, own: Settings, settings: BaseKwikSettings) -> None:
        """And with the object in place of one. Nothing is made before the first run needs it."""

        async def read() -> str:
            return own.COMPANY

        for runner in (AsyncRunner(), AsyncRunner(own)):  # type: ignore[arg-type]
            assert runner.run(read) == PROCESS
            with using(settings=with_values(settings, COMPANY=GIVEN)):
                assert runner.run(read) == GIVEN

    def test_it_makes_nothing_when_it_is_made(self, part: _SettingsPart) -> None:
        """Nor does a run that needs no settings."""
        use_settings(unmade)

        AsyncRunner().run(asyncio.sleep, 0)

        assert part.in_use() is None

    def test_a_transaction_has_the_database_of_the_settings(
        self, part: _SettingsPart, settings: BaseKwikSettings
    ) -> None:
        """Those that `using` gives for a run are gone with the block: a runner belongs to a module."""
        use_settings(Settings)
        runner = AsyncRunner()

        async def name_of_database() -> str:
            async with runner.transaction() as session:
                return session.get_bind().url.database

        with using(settings=with_values(settings)):
            assert runner.run(name_of_database) == settings.POSTGRES_DB
            assert runner._get_settings() is part.current()
        assert runner._get_settings() is part.of_process()

    @pytest.mark.usefixtures("_password_policy")
    def test_the_rule_for_passwords_is_that_of_its_settings(self, own: Settings) -> None:
        """Without a factory too, and it is set again only for other settings."""
        own.PASSWORD_MIN_LENGTH = STRICTER
        runner = AsyncRunner()

        runner._get_settings()
        assert password_min_length() == STRICTER
        configure_password_policy(min_length=1)
        runner._get_settings()
        assert password_min_length() == 1

    def test_a_factory_that_returns_the_object_has_those_of_the_process(
        self, own: Settings, part: _SettingsPart
    ) -> None:
        """`AsyncRunner(lambda: settings)` is what an application may have from before."""

        async def read() -> tuple[str, type, bool]:
            company = own.COMPANY
            return company, own.__class__, runner._get_settings() is part.of_process() and own == part.current()

        runner = AsyncRunner(lambda: own)
        # A block comes first, whose settings are no longer there afterwards.
        with using(settings=SettingsWithAHash(COMPANY=GIVEN)):
            assert runner.run(read) == (GIVEN, SettingsWithAHash, True)
        assert runner.run(read) == (PROCESS, Settings, True)

    def test_a_factory_reads_those_of_the_process(self, own: Settings) -> None:
        """And not the ones that it is about to make, which would not end."""

        async def read() -> str:
            return own.COMPANY

        assert AsyncRunner(lambda: Settings(COMPANY=f"{own.COMPANY}, {SET}")).run(read) == f"{PROCESS}, {SET}"

    def test_a_run_within_a_request_is_the_inner_one(self, own: Settings) -> None:
        """With a factory it has the settings of that, and without one those of the process."""

        async def read() -> str:
            return own.COMPANY

        async def run(_request: Request) -> JSONResponse:
            runners = (AsyncRunner(lambda: Settings(COMPANY=SECOND)), AsyncRunner())
            return JSONResponse([*[await asyncio.to_thread(runner.run, read) for runner in runners], own.COMPANY])

        app = Kwik(settings=Settings(COMPANY=FIRST), api_router=APIRouter()).app
        app.add_route("/", run)

        assert TestClient(app).get("/").json() == [SECOND, PROCESS, FIRST]


class TestAnotherObjectOfKwik:
    """`crud_users` hands on too, and is no settings: it is a wrong argument as any other."""

    @pytest.mark.usefixtures("own")
    async def test_it_does_not_count_as_no_argument(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """The settings in use are not taken in its place."""
        monkeypatch.chdir(tmp_path)
        wrong: Any = crud_users

        with pytest.raises(AttributeError, match="PASSWORD_MIN_LENGTH"):
            Kwik(settings=wrong, api_router=APIRouter())
        with pytest.raises(AttributeError, match="UPLOADS_MAX_BYTES"):
            await store_file(in_file=upload(), settings=wrong)
        with pytest.raises(AttributeError, match="UPLOADS_DIR"):
            await find_file("nothing", settings=wrong)

    @pytest.mark.usefixtures("part")
    async def test_a_sender_does_not_take_the_settings_in_its_place(self) -> None:
        """These have a mail server here."""
        use_settings(MailingSettings)
        wrong: Any = crud_users

        with pytest.raises(AttributeError, match="MAIL_FROM"):
            await SmtpSender(wrong).send(TestSmtpSender.EMAIL)

    @pytest.mark.usefixtures("part")
    def test_the_errors_name_its_class(self) -> None:
        """A runner needs a callable, and `use_settings` something that makes settings."""
        wrong: Any = crud_users

        with pytest.raises(TypeError, match=r"and got an instance of kwik\.crud\.users\.CRUDUsers$"):
            use_settings(wrong)
        own = use_settings(lambda: wrong)
        with pytest.raises(TypeError, match=r"and returned an instance of kwik\.crud\.users\.CRUDUsers$"):
            own.COMPANY  # noqa: B018 - the read
        with pytest.raises(TypeError, match=r"^AsyncRunner needs a callable .* of kwik\.crud\.users\.CRUDUsers$"):
            AsyncRunner(wrong)


class TestCurrentSettings:
    """`_current_settings` is for what has a default of its own without any settings."""

    def test_it_has_none_when_nobody_has_given_any(self, part: _SettingsPart) -> None:
        """Asking is no use of the part."""
        assert _current_settings() is None

        use_settings(Settings)
        assert _current_settings() is part.of_process()

    @pytest.mark.usefixtures("part")
    def test_an_application_and_a_run_have_theirs_without_use_settings(self) -> None:
        """A task has the switches of the application, and a request has them too."""
        mine = Settings(COMPANY=FIRST)
        found: list[BaseKwikSettings | None] = []

        async def look(_request: Request | None = None) -> PlainTextResponse:
            found.append(_current_settings())
            return PlainTextResponse("")

        app = Kwik(settings=mine, api_router=APIRouter()).app
        app.add_route("/", look)
        TestClient(app).get("/")
        AsyncRunner(lambda: mine).run(look)

        assert [each is mine for each in found] == [True, True]
        assert _current_settings() is None


READ_THE_ENVIRONMENT = """
import asyncio
from kwik.exceptions import StoredFileNotFoundError
from kwik.settings import BaseKwikSettings, use_settings
from kwik.utils import delete_file, find_file

async def look():
    try:
        await find_file("nothing")
    except StoredFileNotFoundError:
        await delete_file("nothing")

asyncio.run(look())
try:
    use_settings(BaseKwikSettings)
except RuntimeError as error:
    print(error)
"""


class TestFiles:
    """The functions for files take an argument, else the settings in use, else the environment."""

    @pytest.fixture
    def folders(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
        """Return a folder for each that may have settings; the environment names the first."""
        folders = {name: tmp_path / name for name in ("environment", "process", "application", "argument")}
        monkeypatch.setenv("KWIK_UPLOADS_DIR", str(folders["environment"]))
        return folders

    @staticmethod
    async def use_all(**options: Any) -> Path:  # noqa: ANN401 - the settings or nothing
        """Store a file, find it, send it and delete it, and return the folder in which it was."""
        name, _ = await store_file(in_file=upload(), **options)
        path = await find_file(name, **options)
        response = await file_response(name, filename="a.txt", **options)
        assert Path(response.path) == path
        await delete_file(name, **options)
        assert not path.exists()
        return path.parent

    @pytest.mark.usefixtures("part")
    async def test_without_use_settings_they_read_the_environment(
        self, folders: dict[str, Path], settings: BaseKwikSettings
    ) -> None:
        """Also in a request of an application with an argument, as before."""
        router = APIRouter()
        used: list[Path] = []

        @router.get("/")
        async def use() -> None:
            used.append(await self.use_all())

        kwik_app = Kwik(settings=with_values(settings, UPLOADS_DIR=str(folders["application"])), api_router=router)
        async with running(kwik_app.app), KwikClient(kwik_app.app) as client:
            await client.get("/api/v1/")

        assert [*used, await self.use_all()] == [folders["environment"]] * 2

    async def test_with_use_settings_they_go_by_the_object(
        self, folders: dict[str, Path], own: Settings, settings: BaseKwikSettings
    ) -> None:
        """In a request that is the folder of the application that serves, also with the object as the argument."""
        own.UPLOADS_DIR = str(folders["process"])
        router = APIRouter()
        used: list[Path] = []

        @router.get("/")
        async def use() -> None:
            used.extend([await self.use_all(), await self.use_all(settings=own)])

        kwik_app = Kwik(settings=with_values(settings, UPLOADS_DIR=str(folders["application"])), api_router=router)
        async with running(kwik_app.app), KwikClient(kwik_app.app) as client:
            await client.get("/api/v1/")

        assert used == [folders["application"]] * 2
        assert await self.use_all() == folders["process"]
        argument = UploadSettings(UPLOADS_DIR=str(folders["argument"]))
        assert await self.use_all(settings=argument) == folders["argument"]
        with using(settings=Settings(UPLOADS_DIR=str(folders["argument"]))):
            assert await self.use_all() == folders["argument"]

    def test_use_settings_after_a_read_of_the_environment_is_too_late(self) -> None:
        """A file would be in one folder and be looked for in another. The error has the line of the first read."""
        (error,) = run_python(READ_THE_ENVIRONMENT).splitlines()

        line = READ_THE_ENVIRONMENT.splitlines().index('        await find_file("nothing")') + 1
        assert error == (
            "use_settings comes too late: kwik has read the environment for a stored file already, first at "
            f"<string>:{line}. Call it beside your models, before that line runs"
        )

    async def test_a_read_within_using_is_no_use(self, part: _SettingsPart, tmp_path: Path) -> None:
        """It was not the environment."""
        with using(settings=Settings(UPLOADS_DIR=str(tmp_path))):
            assert await self.use_all() == tmp_path

        use_settings(Settings)
        assert part.is_given


class TestSmtpSender:
    """Without settings of its own a sender reads those in use for each e-mail."""

    @pytest.fixture
    def delivered(self, monkeypatch: pytest.MonkeyPatch) -> list[MailSettings]:
        """Collect the settings of each delivery, in place of sending anything."""
        delivered: list[MailSettings] = []
        monkeypatch.setattr(SmtpSender, "_deliver", lambda *arguments: delivered.append(arguments[-1]))
        return delivered

    EMAIL = Email(to="ada@example.com", subject="Your loan", text="It ends tomorrow.")

    async def test_each_mail_goes_by_the_settings_of_that_moment(
        self, part: _SettingsPart, delivered: list[MailSettings]
    ) -> None:
        """Those of the process, of the application that serves, and of a test."""
        own = use_settings(MailingSettings)
        senders = [SmtpSender(), SmtpSender(own)]
        served, given = MailingSettings(MAIL_HOST="served.example.com"), MailingSettings(MAIL_HOST="given.example.com")

        async def send(_request: Request | None = None) -> PlainTextResponse:
            for sender in senders:
                await sender.send(self.EMAIL)
            return PlainTextResponse("")

        app = Kwik(settings=served, api_router=APIRouter()).app
        app.add_route("/", send)
        await send()
        async with KwikClient(app) as client:
            await client.get("/")
        with using(settings=given):
            await send()

        expected = [part.of_process(), served, given]
        assert [id(each) for each in delivered] == [id(each) for each in expected for _ in senders]

    async def test_an_argument_wins(self, own: Settings, delivered: list[MailSettings]) -> None:
        """Those of the application need no mail server then."""
        argument = MailSettings(MAIL_HOST="argument.example.com", MAIL_FROM="library@example.com")

        await SmtpSender(argument).send(self.EMAIL)

        assert delivered == [argument]
        assert not isinstance(own, MailSettings)

    @pytest.mark.usefixtures("part")
    async def test_a_sender_of_a_block_has_no_settings_after_it(self, delivered: list[MailSettings]) -> None:
        """Nobody has given any, and the environment is not taken without a word."""
        with using(settings=MailingSettings()):
            sender = SmtpSender()

        with pytest.raises(TypeError, match=r"^SmtpSender has no settings: write `settings = use_settings"):
            await sender.send(self.EMAIL)
        assert delivered == []

    @pytest.mark.usefixtures("own")
    def test_a_class_without_a_mail_server_is_refused_when_it_is_known(self) -> None:
        """That is when the sender is made. The error has the line to write."""
        with pytest.raises(TypeError) as raised:
            SmtpSender()

        assert str(raised.value) == (
            "SmtpSender needs the mail server, and tests.test_use_settings.Settings has no MAIL_FROM, MAIL_HOST, "
            "MAIL_PASSWORD, MAIL_PORT, MAIL_SECURITY, MAIL_USER: derive the settings of your application from both, as "
            "class Settings(BaseKwikSettings, MailSettings), or give the sender its own, as SmtpSender(MailSettings())"
        )

    async def test_a_class_that_is_not_known_yet_is_refused_by_the_first_mail(
        self, part: _SettingsPart, delivered: list[MailSettings]
    ) -> None:
        """Making a sender makes no settings."""
        use_settings(make_settings)
        sender = SmtpSender()
        assert part.in_use() is None

        with pytest.raises(TypeError, match=r"Settings has no MAIL_FROM"):
            await sender.send(self.EMAIL)
        assert delivered == []

    @pytest.mark.usefixtures("part")
    async def test_an_application_without_a_mail_server_is_refused_by_a_mail(
        self, delivered: list[MailSettings]
    ) -> None:
        """Its settings count, and not those of the process, which have one."""
        use_settings(MailingSettings)
        sender = SmtpSender()

        with using(settings=Settings()), pytest.raises(TypeError, match=r"Settings has no MAIL_FROM"):
            await sender.send(self.EMAIL)
        assert delivered == []


def test_no_log_line_has_a_secret(own: Settings, loguru_messages: list[str]) -> None:
    """The object in a line of the log shows what the settings show."""
    own.SECRET_KEY = SECRET

    logger.info("{} {!r}", own, own)

    (line,) = loguru_messages
    assert PROCESS in line
    assert SECRET not in line


def test_the_state_of_a_request_is_that_of_its_application() -> None:
    """The one place to change for another state."""
    app = FastAPI()

    assert state_of(Request({"type": "http", "app": app})) is app.state


def test_kwik_is_imported_without_a_read_of_the_settings() -> None:
    """Every module of it, so the application can give its settings afterwards."""
    script = (
        "import importlib, pkgutil, kwik\n"
        "for info in pkgutil.walk_packages(kwik.__path__, 'kwik.'):\n    importlib.import_module(info.name)\n"
        "from kwik.settings import BaseKwikSettings, use_settings\n"
        "print(use_settings(BaseKwikSettings).PROJECT_NAME)"
    )

    assert run_python(script) == "kwik\n"
