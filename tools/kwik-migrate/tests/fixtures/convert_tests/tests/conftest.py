import pytest
from app.crud import crud_books
from app.models import Book
from kwik import Kwik
from kwik.api.api import api_router
from kwik.database import create_engine
from kwik.models import Base
from kwik.testing.fixtures import rolled_back_session
from sqlalchemy import event

pytest_plugins = ("kwik.testing.fixtures",)


def fill_title(session, flush_context, instances):
    for book in session.new:
        book.title = book.title or "untitled"


@pytest.fixture(scope="session", autouse=True)
def engine(settings):
    e = create_engine(settings)
    Base.metadata.create_all(e)
    yield e


@pytest.fixture
def session(engine):
    with rolled_back_session(engine) as s:
        event.listen(s, "before_flush", fill_title)
        yield s


@pytest.fixture(scope="session")
def kwik_app(settings):
    return Kwik(api_router, settings=settings)


@pytest.fixture
def db_book(admin_context):
    return crud_books.create(obj_in=Book(title="one"), context=admin_context)


@pytest.fixture
def make_book(admin_context):
    def _make(title="two"):
        return crud_books.create(obj_in=Book(title=title), context=admin_context)

    return _make
