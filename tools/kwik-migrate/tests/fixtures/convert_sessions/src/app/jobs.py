import asyncio

from kwik.database import create_session, session_scope

from app.db import engine, get_db, new_session, reports, unit_of_work
from app.services import ArchiveJob, Catalogue, ImportJob


def nightly(stmt):
    session = create_session(engine)

    async def _run():
        with session_scope(session=session) as scoped:
            scoped.execute(stmt)

    asyncio.run(_run())


def hourly(stmt):
    session = new_session()
    session.execute(stmt)
    with unit_of_work() as work:
        work.execute(stmt)


def once(stmt):
    next(get_db()).execute(stmt)
    Catalogue().session.execute(stmt)
    ImportJob().run(stmt)
    ArchiveJob().session.execute(stmt)
    ArchiveJob().close()


async def report(stmt):
    async with reports.connect() as connection:
        await connection.execute(stmt)
    await reports.dispose()
