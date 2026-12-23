from kwik.auth import AuthSession

from app.models import Login


class SqlStore:
    def __init__(self, session):
        self._session = session

    def create(self, record: AuthSession) -> None:
        self._session.add(Login(id=record.id, user_id=record.user_id))
        self._session.flush()

    def get(self, session_id):
        return self._session.get(Login, session_id)

    def revoke(self, session_id, *, at):
        login = self.get(session_id)
        if login is not None:
            login.revoked_at = at
