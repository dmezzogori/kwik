from kwik.dependencies import Session, UserContext
from kwik.routers import AuthenticatedRouter

from app.after_commit_queue import AfterCommitQueue
from app.commands import run_command
from app.crud_pkg import crud_books
from app.crud_pkg.books import BookIn
from app.grants_any import allows_any
from app.handlers import handle
from app.locked_cache import shelf_name
from app.offload import Importer
from app.perm_override import active_users
from app.query_helpers import all_books, newest, on_shelf, titles
from app.store import SqlStore

router = AuthenticatedRouter("/books")


@router.get("/newest")
def list_newest(shelf_id: int, session: Session) -> dict[str, list[str]]:
    query = newest(on_shelf(all_books(session), shelf_id))
    return {shelf_name(session, shelf_id): titles(query, 10)}


@router.post("/")
def create_book(book: BookIn, context: UserContext) -> int:
    return crud_books.create(obj_in=book, context=context).id


@router.put("/{book_id}/title")
def rename_later(book_id: int, title: str, context: UserContext) -> None:
    if active_users.has_permissions(user=context.user, permissions=["books:rename"]):
        AfterCommitQueue(context.session).rename(book_id, title)


@router.post("/events/{kind}")
def receive(kind: str, entity_id: int, context: UserContext) -> None:
    if allows_any(context.user, ["events:send", "events:test"]):
        handle(kind, entity_id, context)


@router.get("/commands/{number}")
async def run(number: int, context: UserContext) -> int:
    return await run_command(number, context)


@router.post("/check")
async def check(payload: dict[str, str], session: Session) -> bool:
    return await Importer(limit=1).accepts(payload, session)


@router.get("/logins/{login_id}")
def get_login(login_id: str, session: Session) -> int | None:
    login = SqlStore(session).get(login_id)
    return login and login.user_id
