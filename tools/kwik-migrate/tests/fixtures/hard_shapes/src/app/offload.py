from functools import partial

import anyio
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Book


class Importer:
    def __init__(self, limit: int):
        self.limit = limit

    async def accepts(self, payload: dict[str, str], session: Session) -> bool:
        return await anyio.to_thread.run_sync(partial(self._check, payload, session))

    def _check(self, payload: dict[str, str], session: Session) -> bool:
        found = session.scalars(select(Book.id).where(Book.title == payload["title"])).all()
        return len(found) < self.limit
