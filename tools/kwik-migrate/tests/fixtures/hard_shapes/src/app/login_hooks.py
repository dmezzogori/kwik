from kwik.auth import open_session
from vendor_framework import LoginHook

from app.settings import Settings


class OpenSessions(LoginHook):
    def __init__(self, store, settings: Settings):
        super().__init__()
        self.store = store
        self.settings = settings

    def after_login(self, user):
        return open_session(user_id=user.id, settings=self.settings, store=self.store)

    def after_impersonation(self, user, actor, actor_session_id):
        return open_session(
            user_id=user.id,
            impersonator_user_id=actor.id,
            parent_session_id=actor_session_id,
            settings=self.settings,
            store=self.store,
        )
