"""
Session-aware authentication for kwik.

kwik defines the session record, the store protocol an application implements to persist
it, an in-memory store, a store with SQLAlchemy, and the service that opens, refreshes and
revokes sessions. The application owns the session table; kwik adds none. Every store method and every service
function is a coroutine.

Links lead from external logins, as with Google or Microsoft, to accounts, on a table of the application.

Cookie sessions are for people outside ``users``, on a table of the application.

A login limiter slows down the guessing of passwords, and two of them the requests for a link to a new one.

Sign-in events tell a function of the application who signs in, who is refused, and which sessions end.
"""

from .checked import CheckedAccount, open_checked_session
from .cookie_sessions import CookieSessionColumns, CookieSessions
from .limiter import InMemoryLoginLimiter, LoginAttempt, LoginLimiter, limited_attempt
from .linked_logins import LinkedLoginColumns, LinkedLogins, open_linked_session
from .memory import InMemoryAuthSessionStore
from .password_reset import PasswordReset, PasswordResetLimiters
from .service import (
    IssuedSession,
    issue_session,
    open_session,
    refresh_session,
    require_active_session,
    revoke_session,
    revoke_user_sessions,
    rotate_session,
)
from .sign_in_events import SignInEvent, emit_sign_in_event
from .sql_limiter import LoginLimitColumns, SqlLoginLimiter
from .sql_store import AuthSessionColumns, SqlAuthSessionStore
from .store import AuthSession, AuthSessionStore, store_for
from .token_cookie import delete_refresh_cookie, send_refresh_cookie

__all__ = [
    "AuthSession",
    "AuthSessionColumns",
    "AuthSessionStore",
    "CheckedAccount",
    "CookieSessionColumns",
    "CookieSessions",
    "InMemoryAuthSessionStore",
    "InMemoryLoginLimiter",
    "IssuedSession",
    "LinkedLoginColumns",
    "LinkedLogins",
    "LoginAttempt",
    "LoginLimitColumns",
    "LoginLimiter",
    "PasswordReset",
    "PasswordResetLimiters",
    "SignInEvent",
    "SqlAuthSessionStore",
    "SqlLoginLimiter",
    "delete_refresh_cookie",
    "emit_sign_in_event",
    "issue_session",
    "limited_attempt",
    "open_checked_session",
    "open_linked_session",
    "open_session",
    "refresh_session",
    "require_active_session",
    "revoke_session",
    "revoke_user_sessions",
    "rotate_session",
    "send_refresh_cookie",
    "store_for",
]
