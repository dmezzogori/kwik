import pytest
from app.api import router
from app.models import Book
from kwik import Kwik
from kwik.database import create_engine
from kwik.models import Base
from kwik.testing.fixtures import rolled_back_session
from sqlalchemy import event

pytest_plugins = ("kwik.testing.fixtures",)


def strip_titles(session, flush_context, instances):
    for one in session.new:
        if isinstance(one, Book):
            one.title = one.title.strip()


@pytest.fixture(scope="session", autouse=True)
def engine(settings):
    own = create_engine(settings)
    Base.metadata.create_all(own)
    yield own


@pytest.fixture
def session(engine):
    with rolled_back_session(engine) as own:
        event.listen(own, "before_flush", strip_titles)
        yield own


@pytest.fixture(scope="session")
def kwik_app(settings):
    return Kwik(api_router=router, settings=settings)
