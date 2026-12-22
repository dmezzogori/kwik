from fastapi import BackgroundTasks, FastAPI
from kwik.dependencies import UserContext
from kwik.routers import AuthenticatedRouter
from sqlalchemy.orm import Session
from starlette.middleware.base import BaseHTTPMiddleware

from app.common import count_users, load

app = FastAPI()
router = AuthenticatedRouter("/books")


@router.get("/")
def list_books(ctx: UserContext):
    return load(ctx)


@router.websocket("/ws")
def ws_handler(ws): ...


def handler_x(): ...


router.add_api_route("/x", handler_x)


def on_error(request, exc): ...


app.exception_handler(ValueError)(on_error)


def job(): ...


@router.post("/bg")
def bg(background: BackgroundTasks):
    background.add_task(job)


class Timing(BaseHTTPMiddleware):
    def dispatch(self, request, call_next): ...


@router.get("/count")
def count(session: Session):
    return count_users(session)
