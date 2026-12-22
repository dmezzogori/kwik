import asyncio

from celery import Celery
from kwik.crud import Context, crud_users
from kwik.database import create_engine, create_session, session_scope

from app.jobs.runner import make_settings

queue = Celery("app")
shared_engine = create_engine(make_settings())


@queue.task
def plain(user_id: int) -> str:
    """Return the name of a user."""
    engine = create_engine(make_settings())
    s = create_session(engine)
    with session_scope(session=s, commit=True) as session:
        user = crud_users.get(entity_id=user_id, context=Context(session=session, user=None))
        return user.name


@queue.task
def plain_finally(user_id: int) -> str:
    """Return the name of a user, and close the connections."""
    engine = create_engine(make_settings())
    try:
        s = create_session(engine)
        with session_scope(session=s, commit=True) as session:
            user = crud_users.get(entity_id=user_id, context=Context(session=session, user=None))
            return user.name
    finally:
        engine.dispose()


@queue.task(bind=True)
def bound(self, user_id: int) -> str:
    engine = create_engine(make_settings())
    s = create_session(engine)
    with session_scope(session=s, commit=True) as session:
        user = crud_users.get(entity_id=user_id, context=Context(session=session, user=None))
        return f"{self.request.id}: {user.name}"


async def _notify(user_id: int) -> None: ...


@queue.task
def already_async(user_id: int) -> None:
    asyncio.run(_notify(user_id))


@queue.task
def no_db(x: int, y: int) -> int:
    return x + y


@queue.task
def weird(user_id: int) -> str:
    s = create_session(shared_engine)
    with session_scope(session=s, commit=True) as session:
        user = crud_users.get(entity_id=user_id, context=Context(session=session, user=None))
        return user.name
