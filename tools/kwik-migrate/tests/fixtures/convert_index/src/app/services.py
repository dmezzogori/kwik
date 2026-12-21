from app.auth import Store
from app.repos import Repo


class Svc:
    repo: Repo

    def __init__(self, store: Store):
        self._store = store

    def m(self):
        return self._store.get("x")


svc = Svc(Store(None))
