from app.models import Row


class Store:
    def __init__(self, session):
        self._session = session

    def get(self, session_id):
        return self._row(session_id)

    def _row(self, session_id):
        return self._session.get(Row, session_id)
