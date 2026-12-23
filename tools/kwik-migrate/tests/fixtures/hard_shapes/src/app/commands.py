import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from kwik.crud import UserCtx
from sqlalchemy import func, select

from app.crud_pkg import crud_books
from app.models import Shelf


@dataclass(frozen=True)
class Command:
    run: Callable[[UserCtx], int]


def count_books(context: UserCtx) -> int:
    count, _ = crud_books.get_multi(context=context)
    return count


def count_shelves(context: UserCtx) -> int:
    return context.session.scalar(select(func.count()).select_from(Shelf))


COMMANDS = [Command(run=count_books), Command(run=count_shelves)]


async def run_command(number: int, context: UserCtx) -> int:
    return await asyncio.to_thread(partial(COMMANDS[number].run, context))
