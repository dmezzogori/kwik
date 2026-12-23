import threading

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Shelf

_lock = threading.Lock()
_names: dict[int, str] = {}


def shelf_name(session: Session, shelf_id: int) -> str:
    with _lock:
        if shelf_id not in _names:
            _names[shelf_id] = session.scalar(select(Shelf.name).where(Shelf.id == shelf_id))
        return _names[shelf_id]
