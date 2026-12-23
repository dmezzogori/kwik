from collections.abc import Callable

from kwik.crud import UserCtx

from app.crud_pkg import crud_books, crud_shelves

HANDLERS: dict[str, Callable[[int, UserCtx], object]] = {}


def on(kind: str):
    def register(handler):
        HANDLERS[kind] = handler
        return handler

    return register


@on("book.lost")
def delete_book(entity_id: int, context: UserCtx) -> object:
    return crud_books.delete(entity_id=entity_id, context=context)


@on("shelf.broken")
def delete_shelf(entity_id: int, context: UserCtx) -> object:
    return crud_shelves.delete(entity_id=entity_id, context=context)


def handle(kind: str, entity_id: int, context: UserCtx) -> object:
    return HANDLERS[kind](entity_id, context)
