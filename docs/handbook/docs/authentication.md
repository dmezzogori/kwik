---
title: Authentication and sessions
description: Bearer tokens, optional auth sessions with refresh and revocation, and impersonation
---

Kwik authenticates requests with a bearer token. By default the token is a self-contained JWT. If you give the application an auth session store, every token belongs to a session that can be refreshed and revoked.

This page is about the people in `users`. The class for that table is one of your application: each example needs a `User`, a `Role` and a `Permission`, which you [declare or import from `kwik.models.plain`](own-models.md) in the module with your models. For others who sign in, as the customers of a shop, there are [cookie sessions](cookie-sessions.md).

## Bearer tokens {#bearer-tokens}

Clients send the token in the `Authorization` header:

```http
Authorization: Bearer <access_token>
```

OpenAPI declares one HTTP scheme, `bearer`, so Swagger UI asks for the token directly. `POST /login/access-token` still takes the OAuth2 password form (`username`, `password`) and returns the token. The `username` is the email as it is stored, with the domain in lower case: another spelling answers `401`, as an unknown email does. To accept more, [override `authenticate`](autocrud.md#overriding).

A request without a valid token gets `401` with a `WWW-Authenticate` header:

| Case | Header |
|------|--------|
| No `Authorization: Bearer` header | `Bearer` |
| Invalid, expired or revoked token, or a token of the wrong type | `Bearer error="invalid_token"` |

Inactive accounts are refused with or without a store: on every route of an `AuthenticatedRouter`, on other routes that resolve the user (`current_user`, `has_permission`) and in `authenticate_from_token`. The same holds for the token of an account that is gone and, without a store, for one from before a change of the password. A route of a plain `APIRouter` that reads only `current_token` does not load the account and accepts such tokens. Under impersonation the check applies to the acting account, so the impersonator must be active. Password login refuses an inactive account with the same answer as a wrong password.

## The first administrator {#first-administrator}

Kwik's own routes ask for permissions, so an empty database lets nobody use them. `kwik.seed.seed_admin_user` creates the built-in permissions and a user with the email `FIRST_SUPERUSER` and the password `FIRST_SUPERUSER_PASSWORD`, who has the role `admin` with all of these permissions:

```python
from kwik.seed import seed_admin_user

kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=seed_admin_user)
```

A column of your users without a default needs a value, or the start fails with an error of the database that names it. Give it with `columns`:

```python
from functools import partial

seed_db = partial(seed_admin_user, columns={"company": "Example"})
kwik_app = Kwik(settings=settings, api_router=api_router, seed_db=seed_db)
```

The values are for the user that is created: an administrator who is there keeps what they have. They are written as they are, and a name that is none of your columns is a `TypeError` at each start. For a column with a foreign key a seed of yours makes the row first, and hands on its id. In a new database there is no user at that time, so the table that a user refers to does without a required creator: a table whose `creator_user_id` may not be NULL, as with `RecordInfoMixin`, cannot have a row before there is a user.

```python
async def seed(session: AsyncSession, settings: BaseKwikSettings) -> None:
    company = await find_or_add_company(session, "Example")  # yours, also for several workers at once
    await seed_admin_user(session, settings, columns={"company_id": company.id})
```

A column of your roles or permissions needs a default in the database (`server_default`), or must let NULL: the seeds have no values for them, and the error of the database names the column.

It runs at every start of a worker, also of several at the same time. Once there is an administrator, it creates no user and changes none: the administrator can change the password and the email, the role can get another name, and the password is not needed in the settings any more. As the administrator counts a user with that email, one who holds `role_update` and `permission_update`, [the right to administer access control](#escalation-guard), through roles of any name, also inactive ones, or one who has the role `admin`. If nobody is left who counts as one, the next start of a worker creates one again, with the email and the password of the settings. In production the application does not start while it would have to create the user with the default password. A password of more than 72 bytes ends the start too, and not only in production. A settings class of yours can declare the password as a `SecretStr`.

The seed gives no password to a user who is there. If the administrator that it finds [has none](#without-a-password), `PUT /users/{id}/reset-password` of another administrator sets one, or [the link of an invitation](#inviting), or `crud_users.admin_reset_password` in a script.

One line in the log says what it did: that it created the administrator, or which user it found and by what. If a role `admin` exists that nobody has and that is inactive, the first administrator gets it and it is activated; the line says so. The line is a warning when the new administrator has the default password: change it if others can reach the application. Production only refuses to create an administrator with that password; one who has it already keeps it. The line is a warning too when no active user holds the two permissions through active roles, for example because an ordinary user has the email: nobody can assign roles or permissions through the routes then. Give a user a role with both.

The permissions of your application are yours to create, for example in a seed of your own:

```python
async def seed(session: AsyncSession, settings: BaseKwikSettings) -> None:
    admin = await seed_admin_user(session, settings)
    await seed_permissions(ProjectPermissions, context=Context(session=session, user=admin))
```

`seed_permissions`, of `kwik.seed` too, creates the ones that the database lacks in one statement, and gives them to no role.

An application whose administrators have roles of its own, and that does not want the role `admin`, calls `register_first_administrator` in place of `seed_admin_user`. It creates the user of the settings in a database that has no user, without a role, and returns them so that you can give them yours. As soon as there is any user it does nothing and returns `None`, since only your application can tell who its administrators are:

```python
async def seed(session: AsyncSession, settings: BaseKwikSettings) -> None:
    admin = await register_first_administrator(session, settings)
    if admin is not None:
        await give_all_rights(admin, session)  # yours
```

`seed_permissions` writes who has created a permission, so it needs a user at each start that has a new one to create. At the later starts, when `register_first_administrator` returns `None`, that is one that your application finds, such as one of its administrators.

It takes `columns` too. In production `register_first_administrator` refuses to create the user with the default password, as `seed_admin_user` does.

### The last administrator {#last-administrator}

Kwik's routes keep somebody who can administer access control: an active user who holds `role_update` and `permission_update` through active roles. They answer `409` and change nothing when a request would leave nobody with both, whether it takes a user or a permission out of a role, deactivates a role, or renames or deletes one of the two permissions. Of two administrators who deactivate each other at the same moment, one is refused, unless your database engine uses `REPEATABLE READ`, with which neither request sees the other. Give the right to somebody else first.

An active administrator [without a password](#without-a-password) counts as one. So where nobody can sign in in another way, the last one who is left may be somebody who cannot sign in, and only a script lets somebody in again, with `crud_users.admin_reset_password`.

Nobody deactivates the account with which they are signed in, not even while another administrator is there: `PUT /users/{id}` answers `403`, also for the account behind an impersonation. A route of yours that calls the endpoint function `update_user` refuses it too, so let one with which people close their own account call `crud_users.update` and `kwik.auth.revoke_user_sessions`.

Code of yours that writes to these tables, through `crud_users`, `crud_roles` or a statement, is not looked at. Nor is an application whose class of `crud_users` [has another rule for permissions](autocrud.md#permission-source), or replaces `has_permissions`, if only to wrap it, as a tracer does: Kwik cannot find its administrators with a query, so take care of the last one yourself. `PRIVILEGE_ESCALATION_GUARD=False` switches both rules off.

## Without a store (default) {#without-a-store}

With no store the access token has no session, is valid until `ACCESS_TOKEN_EXPIRE_MINUTES` (default 10,080, seven days) and cannot be revoked one by one. `POST /login/refresh` and `POST /login/logout` answer `501`.

The tokens kwik's endpoints issue in this mode carry a fingerprint of the account's password hash (the `pwd` claim), so they stop working when that password is changed or reset. That includes the token with which the user makes the change: after `PUT /users/me/password` the client has to log in again with the new password. A token you mint yourself with `create_token` carries it only if you pass `password_hash=`: the hash, or None for an account [without a password](#without-a-password), whose token ends when it gets one.

## Turning sessions on {#sessions-on}

Sessions need a store. The one of Kwik keeps them in a table that you declare, and works in the database session of each request:

```python
from datetime import timedelta

from fastapi.requests import HTTPConnection
from kwik import Kwik
from kwik.auth import AuthSessionColumns, SqlAuthSessionStore
from kwik.models import Base
from kwik.models.plain import Permission, Role, User  # noqa: F401 - Kwik's tables, or your own
from kwik.settings import BaseKwikSettings
from sqlalchemy.ext.asyncio import AsyncSession


class UserSession(AuthSessionColumns, Base):
    __tablename__ = "user_sessions"


def make_store(
    request: HTTPConnection | None, session: AsyncSession, settings: BaseKwikSettings
) -> SqlAuthSessionStore:
    return SqlAuthSessionStore(session, UserSession, lifetime=timedelta(days=90))


kwik_app = Kwik(settings=settings, api_router=api_router, auth_session_store_factory=make_store)
app = kwik_app.app
```

The class for the sessions comes after the `User`, whose table it refers to. Make the migration of the table as for every model. More about it is [below](#session-table).

The factory gets the request or the WebSocket, its database session and the settings, and None in place of the request [outside of both](#outside-fastapi). It is a plain function, not `async def` and not a generator, and always returns a store. A store that needs no database session goes to `Kwik` itself, with `auth_session_store=`: `InMemoryAuthSessionStore` for tests and for trying things out, or [one of your own](#store). `Kwik` takes a store or a factory, not both. It refuses a store that lacks a method or has one that is not a coroutine function: when it is constructed or, for the store of a factory, at the first request that needs it.

With sessions the access token is short, and the refresh token carries the long lifetime. A client that never refreshes has to log in again after 15 minutes:

| Setting | Default | Meaning |
|---------|---------|---------|
| `KWIK_SESSION_ACCESS_TOKEN_EXPIRE_MINUTES` | 15 | Lifetime of an access token that belongs to a session. |
| `KWIK_ACCESS_TOKEN_EXPIRE_MINUTES` | 10080 | Lifetime of an access token without a session, which an application with a store does not issue. |
| `KWIK_REFRESH_TOKEN_EXPIRE_MINUTES` | 43200 | Refresh expiry, 30 days. It moves forward on every rotation. |
| `KWIK_REFRESH_REUSE_GRACE_SECONDS` | 30 | How long the previous refresh token still works after a rotation. |
| `KWIK_PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` | 2880 | Lifetime of the token of `generate_password_reset_token` and of [an invitation](#inviting), 48 hours, with or without a store. |

With a store, login and refresh return the `Token` body with two extra fields:

```json
{
  "access_token": "...",
  "token_type": "bearer",
  "refresh_token": "...",
  "expires_in": 900
}
```

`expires_in` is the access token lifetime in seconds. Without a store, both fields are serialised as `null`. Exchange the refresh token for a new pair:

```http
POST /login/refresh
Content-Type: application/json

{"refresh_token": "..."}
```

`/login/refresh` is public: the access token may already have expired. The refresh token travels in the JSON body, or in a [cookie](#refresh-cookie), which is the better place for a frontend in a browser.

### The table of the sessions {#session-table}

`AuthSessionColumns` has the fields of [`AuthSession`](#store). `user_id` and `impersonator_user_id` point at `users`, and whoever deletes a user deletes the sessions with it. Your model can declare each column again, and have others:

```python
class UserSession(AuthSessionColumns, Base):
    __tablename__ = "user_sessions"

    address: Mapped[str | None] = mapped_column(String(45))
    user_agent: Mapped[str | None] = mapped_column(String(255))


def make_store(
    request: HTTPConnection | None, session: AsyncSession, settings: BaseKwikSettings
) -> SqlAuthSessionStore:
    columns = {}
    if request is not None and request.client is not None:
        columns = {"address": request.client.host, "user_agent": request.headers.get("user-agent", "")[:255]}
    return SqlAuthSessionStore(session, UserSession, lifetime=timedelta(days=90), columns=columns)
```

- **`columns`** are the values of your columns for a session that is opened with this store. They stay when it is refreshed.
- **`lifetime`** ends a session so long after its login, however often it is refreshed. Without it a session goes on for as long as somebody refreshes it within `KWIK_REFRESH_TOKEN_EXPIRE_MINUTES`. If you turn it on later, sessions that are older end at their next refresh, which answers `401`. Their rows keep the `expires_at` that they have, so until then your page and `delete_ended` take them for sessions that go on.
- **The store commits nothing.** Under `Kwik` the request does, also when a refresh is refused and has [ended a session](#durable-revocation). In a script commit yourself.
- **It is for `READ COMMITTED`**, the default of PostgreSQL. At `REPEATABLE READ` or `SERIALIZABLE` a change of the password does not see, and does not end, a session that is opened while it runs.
- A base class of yours with `MappedAsDataclass` does not take `AuthSessionColumns`, which is no dataclass. Declare the ten columns in the model itself then, with the types that `AuthSessionColumns` has. The store works with it, but the model has no `as_auth_session`, and a type checker wants a `# type: ignore[type-var]` where you make the store.

A page on which people see their sessions needs nothing more from Kwik, and `revoke_session` ends one:

```python
from datetime import UTC, datetime

from kwik.auth import revoke_session
from kwik.exceptions import EntityNotFoundError


@router.get("/me/sessions", dependencies=(signed_in_only(),))
async def list_own_sessions(user: current_user, session: Session) -> list[SessionProfile]:
    mine = select(UserSession).where(
        UserSession.user_id == user.id,
        UserSession.impersonator_user_id.is_(None),
        UserSession.revoked_at.is_(None),
        UserSession.expires_at > datetime.now(UTC),
    )
    return [SessionProfile.model_validate(row) for row in await session.scalars(mine)]


@router.delete("/me/sessions/{session_id}", dependencies=(signed_in_only(),))
async def end_own_session(session_id: str, user: current_user, session: Session, store: AuthSessions) -> None:
    row = await session.get(UserSession, session_id)
    if row is None or row.user_id != user.id or row.impersonator_user_id is not None:
        raise EntityNotFoundError
    assert store is not None  # this application has sessions
    await revoke_session(session_id=session_id, store=store)
```

Kwik deletes no row by itself, since the table may be your record of who has signed in. A [task](database.md#tasks-and-scripts) of yours does:

```python
async def _delete_old_sessions() -> int:
    async with runner.transaction() as session:
        return await SqlAuthSessionStore(session, UserSession).delete_ended(older_than=timedelta(days=30))
```

For a rule of your own derive a class and replace a method. This one has two columns. `terms` is the version of the terms of use that somebody has accepted at the login: when you raise `TERMS`, everybody signs in again. `remember` is what they have ticked there: without it a session ends when it was to end, however often it is refreshed.

```python
class CarefulStore(SqlAuthSessionStore[UserSession]):
    async def get(self, session_id: str) -> AuthSession | None:
        row = await self.session.get(self.model, session_id, populate_existing=True)
        return None if row is None or row.terms < TERMS else row.as_auth_session()

    async def rotate(self, session_id: str, *, expires_at: datetime, **values: Any) -> AuthSession | None:
        row = await self.session.get(self.model, session_id)
        if row is not None and not row.remember:
            expires_at = row.expires_at
        return await super().rotate(session_id, expires_at=expires_at, **values)
```

Leave the statement of `rotate` to Kwik's: of two refreshes at the same moment only one may win. What belongs to a session and has to go with it, such as the address for push messages, you delete in `revoke` and `revoke_user`: `super()` returns the ids of the sessions that have ended, and all of it is one transaction. A [sign-in event](#sign-in-events) may be lost, so do not do it there.

#### If you have the store of an earlier handbook {#session-table-before}

Until 2.5 this handbook had a store to copy, with a table `auth_sessions`. You can keep it, or take Kwik's for the same table: `AuthSessionColumns` has the same columns, and nobody has to sign in again. Three things of the table are different, so your migration tool finds them:

| | Without the migration |
|---|---|
| `user_id` deletes the sessions with the user (`ON DELETE CASCADE`) | a user with sessions cannot be deleted, as before |
| `impersonator_user_id` has a foreign key too | the sessions in which somebody has impersonated others stay in the table when that account is deleted. Nobody can use them |
| `impersonator_user_id` has an index | the deletion of a user reads the whole table |

If there are sessions of impersonators who are gone, delete those rows before you add the foreign key.

The `revoke` of that store committed by itself, and Kwik's does not. So commit in a script, and look for code of yours that catches a `SessionRevokedError` and raises another error: [the revocation is lost then](#durable-revocation).

### The logout {#logout}

`POST /login/logout` ends every session that the request names, so its access and refresh tokens stop working:

| The request has | What happens |
|---|---|
| An access token that works | Its session ends. |
| A refresh token, as `{"refresh_token": "..."}` or in the [cookie](#refresh-cookie) | Its session ends too, also without an access token that works. |
| A refresh token that is broken, has expired, or was replaced by a later one | The answer is `200`. If the token still names a session, that one ends. |
| Neither | `401`. With the cookie turned on `200`. |

Send the refresh token along: after a quarter of an hour without a request the access token has expired, and the session would live on for weeks. Any other body counts as none, and is no error.

With the cookie turned on, every answer that is no error deletes it, so a page can sign out whatever state it is in. And a logout during an [impersonation](#impersonation) then ends the administrator's session too, since nobody holds its refresh token any more. Without the cookie the impersonation ends alone.

### The refresh token in a cookie {#refresh-cookie}

What is in the JSON body, JavaScript has to keep, so a script that somebody smuggles into your page can take the refresh token, and use it elsewhere for as long as the session lasts. In a cookie no script can read it. One setting turns this on:

```dotenv
KWIK_REFRESH_TOKEN_COOKIE=myapp_refresh
```

| Route | With the cookie |
|---|---|
| `POST /login/access-token` | Sets the cookie. The body has `"refresh_token": null`. |
| `POST /login/refresh` | Reads the cookie, needs no body, and sets the next cookie. A `401` for the cookie deletes it; after any other error it stays. |
| `POST /login/logout` | Ends the session of the cookie and deletes the cookie, see [the logout](#logout). |
| `POST /login/impersonate` | Sets the cookie of the impersonation in the place of the administrator's own. |
| `POST /login/stop_impersonating` | Ends the administrator's old session together with the impersonation, since its refresh token has left the browser, and sets the cookie of the new one. |

The cookie is `HttpOnly`, `Secure` and `SameSite=Strict`. It has the path `/api/v1/login`, so the browser sends it to these routes only, and it lasts as long as the session. The access token stays in the body: the frontend keeps it in memory, and asks for a new one after a reload with a refresh.

The name is yours, and kwik refuses one that begins with `__Host-`, which a browser takes for the path `/` only. **Take a name that your application has not used for a cookie before.** A browser keeps an older cookie beside kwik's when its path or its `Domain` is another one, as for `response.set_cookie("refresh_token", ...)`, whose path is `/`. It then sends both, kwik uses neither, and nobody stays signed in.

A new name costs one more login only where the refresh token was in a cookie of yours. Where it was in the body, nobody has to sign in again: the first refresh takes the token from there, and sets the cookie. Turn the setting on for all workers at once, since an old one answers `422` to a refresh without a body.

**In the frontend:**

- Send no body to `/login/refresh`, but for the one time when you still have a token from before the cookie. `{"refresh_token": null}` answers `422`.
- All tabs of a browser share the cookie. Whoever signs in as somebody else in one tab, or impersonates somebody there, does so in the other tabs after their next refresh. Compare the `sub` of the new access token with the one before, and load the page again when it is another user.
- For a frontend on another host than the API, as `app.example.com` with `api.example.com`, put its origin into [`KWIK_BACKEND_CORS_ORIGINS`](writing-endpoints.md#cors), and send the requests to `/login` with `credentials: "include"`. Both hosts have to belong to one domain: a browser does not send this cookie from another site.

**Who can use it:**

- A page of **every origin in `KWIK_BACKEND_CORS_ORIGINS`** under your domain can ask for a refresh, and read the access token of whoever is signed in and visits it. Take out what is not yours or is not needed, as an old preview. Kwik writes the list into the log at the start.
- Run **no code of others under your domain**, as on `blog.example.com`. Another host cannot read the cookie, but it can set one with the same name. When the browser sends two, kwik uses neither, and says so once in the log. So such a host can keep out somebody who is signed in, but not slip them into another account. In a browser that has no cookie yet, the planted one counts.
- Requests that a page of any other origin has caused are [refused](#other-origins).

| Setting | Default | Meaning |
|---------|---------|---------|
| `KWIK_REFRESH_TOKEN_COOKIE` | not set | The name of the cookie. Without it the refresh token is in the body. |
| `KWIK_COOKIE_SECURE` | true | Off, the cookies of kwik go over plain `http` too. Chrome takes a `Secure` cookie on `http://localhost`, Safari is reported not to, and no browser does for an address of your network. A name then loses `__Secure-` or `__Host-` in front, which a browser takes only with `Secure`. For the development only: in production kwik warns. |

If you turn the setting off again, or change the name, everybody has to sign in again, and the sessions of the old cookies go on for up to `KWIK_REFRESH_TOKEN_EXPIRE_MINUTES`. To end them, revoke them in your store.

### Requests from other origins {#other-origins}

A browser sends a cookie by itself, also when a page of somebody else has caused the request. `SameSite=Strict` stops that for other sites, but not for another host of your domain. So wherever kwik reads or sets a cookie it looks at two headers that a page cannot forge. With `GET`, `HEAD` and `OPTIONS` it does not, since these change nothing. The first line that fits decides:

| The request | Answer |
|---|---|
| `Origin` is in `KWIK_BACKEND_CORS_ORIGINS` | passes |
| `Sec-Fetch-Site` is `same-origin` or `none` | passes |
| `Sec-Fetch-Site` is anything else | `403` |
| `Origin` names the host and the port of the request | passes |
| `Origin` is anything else | `403` |
| Neither header, as from a script | passes: it has no cookies of a visitor |

A `403` is an `OtherOriginError`, and the log has a line with the headers that decided. If it is a page of yours, there are two reasons. Either its origin is not in the CORS list. Or a proxy has changed `Host`: over plain `http` a browser sends `Origin` alone, and kwik compares the two. Let the proxy hand `Host` on with its port, as the [configurations](proxy.md) do, or put the origin of the application itself into the list.

### A login route of your own {#own-login}

Checking a password takes long. If the password is changed meanwhile, the change revokes the sessions that there are by then, so a login must not open one after it. `POST /login/access-token` compares the account again when it opens the session, and answers `401`, as for a wrong password, if the password is another one or the user was deactivated or deleted. A route of yours that takes the same form leaves this to kwik's function:

```python
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import OAuth2PasswordRequestForm
from kwik.api import build_api_router
from kwik.api.endpoints.login import login_access_token
from kwik.dependencies import AuthSessions, NoUserContext, Settings
from kwik.models.plain import Permission, Role, User  # noqa: F401 - Kwik's tables, or your own
from kwik.schemas import Token

api_router = APIRouter()


@api_router.post("/login/access-token", response_model=Token)
async def login_and_greet(
    request: Request,
    response: Response,
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    settings: Settings,
    context: NoUserContext,
    store: AuthSessions,
) -> Token:
    token = await login_access_token(form_data, settings, context, store, request, response)
    ...  # whatever else a login of yours does
    return token


api_router.include_router(build_api_router(exclude=[("POST", "/login/access-token")]))
```

Without the `request` the login works too, but a [login limit](#login-limit) does not count it. Without the `response` the refresh token is in the body, also when there is a [cookie](#refresh-cookie) for it.

A login that has something to do between the password and the session, such as a second factor, calls the two halves itself: `crud_users.authenticate` checks the password, and `open_checked_session` opens the session if the account has not changed since. `limited_attempt` puts the [login limit](#login-limit) around the first, if there is one.

```python
from kwik.auth import CheckedAccount, limited_attempt, open_checked_session, send_refresh_cookie
from kwik.crud import crud_users

async with limited_attempt(request, username=email):
    user = await crud_users.authenticate(email=email, password=password, context=context)
account = await CheckedAccount.of(user, context.session)
...  # whatever else the login needs
assert store is not None  # this application has sessions
issued = await open_checked_session(account, session=context.session, settings=settings, store=store)
issued.record  # the record that the store has, as for its id
return send_refresh_cookie(request, response, issued.token, settings=settings)
```

Kwik cannot know when such a login is complete, so with [sign-in events](#own-sign-in-events) it sends `signed_in` and `sign_in_refused` itself.

`send_refresh_cookie` puts the refresh token into the [cookie](#refresh-cookie) and returns the body without it, and raises `OtherOriginError` for a page of another origin. Without the setting it returns the tokens as they are, so the route works either way. `delete_refresh_cookie(request, response, settings=settings)` is for a logout of your own. If your route returns a `Response` that it makes itself, give the two that one: FastAPI drops the headers of the parameter then.

The browser sends the cookie to the routes under `/api/v1/login` only. So a refresh or a logout of your own that needs it has to stay there, and best calls `refresh` or `logout` of `kwik.api.endpoints.login`, with the `request` and the `response`.

Do not call `open_session` there: it compares nothing, so a login that overlaps a change of the password would leave a session open.

- `CheckedAccount` has plain values: the id of the user, whether they were active, and a fingerprint of the hash, which is `"none"` for an account [without a password](#without-a-password). It can wait for a second request, as `dataclasses.asdict(account)`, and `CheckedAccount(**values)` takes the values back. Keep it on the server, for example in Redis, and not with the client, who must not be able to change it. Let it expire there after a few minutes: Kwik does not limit how old it may be.
- When the password was replaced meanwhile, or the user deactivated or deleted, `open_checked_session` raises `AuthenticationFailedError` with the reason `"changed"`; for an account that was not active to begin with, the reason is `"inactive"`. It leaves no session, and rolls the database session back, with all that the request has written. Reading `user.email` afterwards raises `MissingGreenlet`, as after every rollback: the error has the id of the user.
- The row of the user stays locked until the commit of the request. A change of the password that comes later waits for it, and then finds the session and revokes it.
- What the request has begun before the call goes on in the same transaction. If your store locks or updates the row of the user in `create` on a connection of its own, and the request holds that row, because it has written to the user or opened another session for them, the store would wait for the request without end: commit first.

`issue_session` and `rotate_session` give the record too, for a session that needs no such comparison and for a refresh. Without a store there is nothing to compare: give `create_token` the `password_hash=user.hashed_password`, and the token ends with that password.

#### Why a login failed {#failed-login}

The client gets the same answer for every login that fails. For a log, the `AuthenticationFailedError` of `crud_users.authenticate` and of `open_checked_session` tells the application more: `reason` is `"unknown"`, `"password"`, `"no_password"`, `"inactive"` or `"changed"`, and `user_id` is the account, or `None` for an email that nobody has. `open_linked_session` has [`"not_linked"`](#linked-logins) besides. Neither is in the response or in the text of the error; leave them out of what you send. A class of yours that replaces `authenticate` and raises the error without them gives `None` for both.

```python
try:
    user = await crud_users.authenticate(email=email, password=password, context=context)
except AuthenticationFailedError as error:
    logger.warning("Login refused: {} for user {}", error.reason, error.user_id)
    raise
```

#### A class that replaces `authenticate` {#replaced-authenticate}

A class that [replaces `authenticate`](autocrud.md#overriding) may write to the user there, for example the time of the login or a new hash of the password. What the method only sets on the user, `POST /login/access-token` commits before it opens the session, and it stays when the login fails afterwards. Once the method has sent a statement of its own, its transaction goes on until the commit of the request, with the settings and locks that it has. The login compares the hash of the user that the method returns with the one in the database, so a hash that is written past the object, as with `update(User.__table__)`, counts as a change. Then the login calls the method once more, which finds the new hash; at a second change it answers `401`. Write a new hash only over the one that was checked, so that it does not replace a password that was changed meanwhile:

```python
if user.hashed_password is not None:
    statement = update(User).where(User.id == user.id, User.hashed_password == user.hashed_password)
    await context.session.execute(statement.values(hashed_password=await hash_password(password)))
```

Without the first line a class that asks another service for the password would give one to an account [without a password](#without-a-password), since a comparison with None finds the row that has none.

This locks the row of the user until the commit. If your store locks it too in `create`, on a connection of its own, or if many logins at once need a second connection for the store, let the method end with `await context.session.commit()`.

### Rotation and reuse {#rotation}

Every refresh installs a new refresh token and invalidates the old one. Presenting the previous token again within the grace window (two tabs refreshing at once, a lost response) returns the same successor. Any other reuse of an old token is treated as theft: the whole session, and its impersonation children, is revoked. `refresh_session` and `rotate_session` then raise `RefreshTokenReusedError`, a `SessionRevokedError` whose `record` is the record of the session that was revoked, so a handler of yours can tell a possible theft from a session that has ended otherwise.

Tokens that carry no session id are refused once a store is configured. You can switch sessions on in a single release; every user signs in once.

## The login limit {#login-limit}

Kwik checks as many passwords as a client sends, unless you give it a limiter:

```python
from kwik.applications import Kwik
from kwik.auth import InMemoryLoginLimiter

kwik_app = Kwik(settings=settings, api_router=api_router, login_limiter=InMemoryLoginLimiter())
```

Five wrong passwords in a row for one account from one address are free. Then the next attempt has to wait 30 seconds, and each further failure doubles the wait, up to 15 minutes. During the wait every attempt answers `429` with the seconds in `Retry-After`, also one with the right password, and no password is checked. A right password after the wait clears the count. A count that nobody adds to is forgotten after an hour, and after a day once it has reached five.

The numbers are arguments: `InMemoryLoginLimiter(failures=5, wait=30, longest_wait=900)`.

!!! warning "Set up the proxy first"
    The limit goes by the address of the client. Behind a proxy that Kwik does not know, every client has the address of the proxy, and five wrong passwords of anybody make the owner of the account wait. See [Behind a proxy](proxy.md).

It counts wherever a route of Kwik checks a password: `POST /login/access-token`, `PUT /users/me/password`, `PUT /users/{id}/password`, and `PUT /users/me` when the email changes. The last three are for a stolen token, with which somebody could guess the password behind it. An email that nobody has is counted like one that somebody has, so the answers do not tell which accounts exist. The account is the email in lower case, and an IPv6 client is counted by its /64 network. A password of which bcrypt makes no hash, such as one of more than 72 bytes, cannot be right, and does not count.

What the limit does not do:

- **It stops one address.** Somebody with many addresses has five guesses from each. Against that only a ceiling for the account helps, over all addresses, with which anybody can lock its owner out. A [rule of your own](#own-limiter) can have one.
- **In memory each worker counts for itself**, and a restart clears the count. So does a flood of wrong passwords for 50,000 other names, each of which costs the server a check. A [table](#login-limit-table) has neither problem.
- **It counts attempts that are under way.** More than five at the same moment for one account from one address are refused, also with the right password, as when several devices share an account. Once the first five have succeeded, the next attempt is admitted, however long `Retry-After` was.
- **Whoever shares an address with a person can keep that person out**, as in an office.
- **It finds the limiter on the application of the request**, so an application that you mount inside another one needs its own.

### Counting in a table {#login-limit-table}

`SqlLoginLimiter` has the same rule and the same numbers, and counts in a table that all workers share. You declare the table, and make its migration as for every model:

```python
from kwik.auth import LoginLimitColumns, SqlLoginLimiter
from kwik.models import Base


class LoginLimit(LoginLimitColumns, Base):
    __tablename__ = "login_limits"


kwik_app = Kwik(settings=settings, api_router=api_router, login_limiter=SqlLoginLimiter(LoginLimit))
```

Take it when the application runs with several workers or on several machines, or when the count has to survive a restart. The one in memory is enough for a single worker, and needs neither a table nor a connection.

- **Set `KWIK_SECRET_KEY`**, as in production you have to anyway. The table has hashes made with it in place of the email and the address: `key` for both together, and `account` for the account alone, with which a later Kwik can count or clear one account without another migration. Without the setting each process makes its own key, and finds nothing that another has counted. A new key clears the count.
- Every step is a short transaction of its own, so the count lasts although the request is refused. The login still holds no connection while it checks the password.
- The routes for a user who is signed in hold a connection already, and the limiter needs a second one. When all of the pool are in use and none comes back within a second, the request answers `503` with `Retry-After`. `SqlLoginLimiter(LoginLimit, session_factory=...)` takes the sessions from elsewhere, for example from a factory on an engine with a small pool of its own.
- Rows that count no more are deleted during later attempts, up to 1,000 at a time.
- In a test with the `client` fixture all sessions share one connection, so when a route with a signed-in user refuses the request, the count is undone too. The count of the login lasts, and with `concurrent_client` every count does.

### A check of your own {#limited-attempt}

`limited_attempt` puts the same limit around a password, or a code, that you check yourself:

```python
from kwik.auth import limited_attempt
from kwik.exceptions import AuthenticationFailedError


@api_router.post("/login/second-factor")
async def second_factor(form: CodeForm, request: Request, context: NoUserContext) -> Token:
    account = await waiting_account(form.login_id)
    async with limited_attempt(request, username=str(account.user_id), purpose="second-factor"):
        if not await is_right_code(account, form.code):
            raise AuthenticationFailedError
    ...
```

- During a wait it raises `TooManyRequestsError`, which answers `429`, and the block does not run.
- An `AuthenticationFailedError` in the block is a failure, and a block that ends without an error a success. Any other error is neither: the attempt stays counted, so that nobody gets a guess for free.
- `username` is what identifies the account. If you look it up by something else than what was typed, give that.
- With a `purpose` of its own a code is counted apart from the password, so a right password does not clear the count of the codes.
- Without a limiter, the block just runs.

### A rule of your own {#own-limiter}

A limiter is an object with three methods, all of them coroutines, as `LoginLimiter` in `kwik.auth` declares them. This one admits a hundred attempts in a row for one account, wherever they come from, and leaves the rest to Kwik's:

```python
from kwik.auth import InMemoryLoginLimiter, LoginAttempt


class WithCeiling(InMemoryLoginLimiter):
    async def admit(self, attempt: LoginAttempt) -> float | None:
        seconds = await super().admit(attempt)
        _, _, account = attempt.counted
        if seconds is None and await add_attempt(account) > 100:  # returns the count, with this one
            return 3600
        return seconds

    async def succeeded(self, attempt: LoginAttempt) -> None:
        await super().succeeded(attempt)
        _, _, account = attempt.counted
        await clear_attempts(account)
```

- `admit` returns `None` to let the attempt go on, or the seconds to wait. Every number is a wait, also zero. Count the attempt there, before the password is checked: many attempts at the same moment would otherwise all be admitted.
- `succeeded` and `failed` come after the check. `succeeded` also comes when somebody has set a new password with a [link](#reset-link), so that it works at once. Neither comes when the check has ended with another error, as one of the database, or when the client has left.
- `attempt.counted` has the purpose, the network of the client and the account as Kwik counts them. `attempt.username`, `attempt.address` and `attempt.request` are as they came; the address is `None` behind a unix socket.

## Sign-in events {#sign-in-events}

Kwik tells a function of yours who signs in, who is refused, and which sessions end. What you do with it is up to you. This one keeps a row of each:

```python
from datetime import datetime

from kwik.applications import Kwik
from kwik.auth import SignInEvent
from kwik.models import Base
from sqlalchemy import DateTime, String
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column


class SignInRecord(Base):
    __tablename__ = "sign_in_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    name: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[int | None] = mapped_column(index=True)
    address: Mapped[str | None] = mapped_column(String(45))
    reason: Mapped[str | None] = mapped_column(String(64))


async def record_sign_in(event: SignInEvent, session: AsyncSession) -> None:
    session.add(
        SignInRecord(at=event.at, name=event.name, user_id=event.user_id, address=event.address, reason=event.reason)
    )


kwik_app = Kwik(settings=settings, api_router=api_router, on_sign_in_event=record_sign_in)
```

The function gets a database session of its own, which Kwik commits when the function returns. An event has:

| Field | |
|---|---|
| `name` | What happened, one of the names below or one of yours. |
| `at` | When, in UTC. |
| `user_id` | The account that it is about, or None for an email that nobody has. |
| `by_user_id` | The person who did it, when it was somebody else: an administrator, or whoever impersonates the account. |
| `session_id` | The session that it is about, if you have [sessions](#sessions-on): the one that was opened or has ended, and otherwise the one of the request. |
| `ended_session_ids` | All sessions that ended with it, in no order, as far as [your store](#store) says which. |
| `reason` | Why something was refused, or how a password was changed. |
| `details` | A dictionary for events of your own. |
| `request`, `address` | The request, as for its `User-Agent`, and the address of the client. Behind a proxy [set that up](proxy.md) first. |

No field has a password, a token or the email that somebody has typed: people type their password into that field now and then. But `request` is the whole request, with its headers and its form, so do not save it.

### What Kwik tells {#sign-in-event-names}

| `name` | When | `user_id` | `by_user_id` | `session_id` | `reason` |
|---|---|---|---|---|---|
| `signed_in` | A login. | who | | the new one | |
| `sign_in_refused` | A login with a wrong email or password, or for an inactive account. | who, None for an email that nobody has | | | `unknown`, `password`, `no_password` for an account [without one](#without-a-password), `inactive`, or `changed` when the account was changed during the check. A route of yours with [`open_linked_session`](#linked-logins) sends `not_linked` too |
| `password_refused` | A wrong old password, when somebody who is signed in changes a password or their email. | whose password | the person, if another | the one of the request | as above |
| `signed_out` | A logout. One for each session that a token names, if it ends now. | whose session | the impersonator | the one that the token names | |
| `token_reused` | A refresh token came back after [a later one had replaced it](#rotation). Somebody else may have it, so the session has ended. | whose session | the impersonator | the one that has ended | |
| `session_stopped` | A refresh was refused and has ended the session, because the account is inactive or gone, or an [impersonation](#impersonation) may not go on. | whose session | the impersonator | the one that has ended | |
| `impersonation_began` | | who is impersonated | the impersonator | the one of the impersonation | |
| `impersonation_ended` | Somebody has gone back to their own account. | who is impersonated | the impersonator | the one of the impersonation | |
| `password_changed` | | whose password | the person, if another | the one of the request, None with a link | `own`, `administrator`, `link`, or `invitation` for a first password with the link of [an invitation](#inviting) |
| `account_deactivated` | `PUT /users/{id}` with an `is_active` that is false, for an active account. | whose account | the person | the one of the request | |

`ended_session_ids` has every session that has ended with it, `session_id` too when it is one of them.

- **`by_user_id` is the person.** When an administrator impersonates somebody and changes the password of a third account, it is the administrator. Which account they used is in the row of `session_id`. It is None when the account is that person's own, also when they act on it through an account that they impersonate. `own` is a password of the account that one uses, whoever that is.
- **An impersonation can end in other ways than `impersonation_ended`**: with `signed_out` or `session_stopped`, among the `ended_session_ids` of another event, or when it expires, which gives no event. With the refresh token in a [cookie](#refresh-cookie), a logout during an impersonation ends the session of the impersonator too, and is one event about the impersonated account.
- **A refresh that works gives no event**, nor does a request for a [link](#reset-link), since the function that sends the link is yours.
- **What the [login limit](#login-limit) does not count gives none either**: an attempt that has to wait, and a password of more than 72 bytes. They cost next to nothing, so anybody could fill your table with them. Without a limiter every wrong password gives an event.

A route of yours that calls an endpoint function of Kwik, such as `login_access_token`, `update_user` or `admin_reset_password`, gives it the `request`, or there is no event. Give `logout` the `session` as well: without it a logout whose commit fails has its event all the same.

### When your function is called {#sign-in-events-when}

When the route has ended, after its commit or its rollback, and before the answer goes out. So:

- **A refused login has its event**, although the request is rolled back, and a login whose commit fails gives no `signed_in`.
- **The request holds no database connection and no lock any more.** Your function can write to the user too.
- **The answer waits for it.** A row takes no time that anybody notices. A mail or a call to another service belongs into a task that reads the rows.
- **Do the same work whatever the `reason` of a refused login is.** If the answer for an email that somebody has takes longer than the one for an email that nobody has, the time tells which accounts exist. So do not read the user there, and give `user_id` no foreign key to `users`. Without one the rows also stay when the user is deleted.
- **An event may be lost.** If your function fails, or gets no connection in time, the answer stays what it was, and the log has the error with the name of the event. A process that is stopped at that moment loses the event too. And when two requests deactivate an account at the same moment, each has its event.

A later Kwik can have more names, so save an event whose name you do not know. The rows are personal data: say in your privacy notice what you keep and for how long, and delete the old ones in a task.

### Events of your own {#own-sign-in-events}

`emit_sign_in_event` calls the same function for what Kwik cannot know, such as a second factor:

```python
from kwik.auth import emit_sign_in_event

await emit_sign_in_event(request, "myapp.second_factor_refused", user_id=account.user_id)
```

In a route it goes out when the route has ended, also when you refuse the request after it. For something that counts only when the request succeeds, wait for the commit:

```python
from kwik.database import after_commit

after_commit(
    session, emit_sign_in_event, request, "myapp.second_factor_added", user_id=user.id, details={"method": "totp"}
)
```

Begin your names with one of your own, as with `myapp.` here, since a later Kwik may add names.

Outside a route, as in a task after the answer or in a WebSocket, your function is called at once, and waits for whatever the caller still holds. A caller that has used its database session commits or rolls back first, or it needs a second connection. If your function then writes to a row that the caller has locked, neither of them goes on.

`after_commit` needs a session of Kwik's class, `KwikAsyncSession`. The routes of Kwik use it for their events, so an application that has put another session factory in `app.state.SessionLocal` answers `500` there.

Without an `on_sign_in_event`, or with None as the request, it does nothing. The function is found on the application of the request, so an application that you mount inside another one has its own.

## A forgotten password {#reset-link}

Give `Kwik` a coroutine function that sends a link, and it has the route that somebody who has forgotten the password asks:

```python
from email.utils import formataddr

from kwik.auth import PasswordReset
from kwik.mail import Email, SmtpSender


async def send_reset_link(reset: PasswordReset) -> None:
    link = f"https://app.example.com/reset#token={reset.token}"
    to = formataddr((reset.user.name, reset.user.email))
    text = f"Set a new password until {reset.expires_at:%d.%m. %H:%M} UTC: {link}"
    await SmtpSender(reset.settings).send(Email(to=to, subject="Your password", text=text))


kwik_app = Kwik(settings=settings, api_router=api_router, send_password_reset=send_reset_link)
```

The text, the language and the address of the page are yours, and so is the way to send it. Write the address as here, and do not take it from the `request`: its host is what the client has sent, so somebody could have a link to their own page mailed to somebody else. After the `#` the token gets into no access log and no `Referer`. `PasswordReset` has the `user`, the `token`, the time when it ends as `expires_at`, the `settings` and the `request`.

| Route | Body | Answer |
|---|---|---|
| `POST /login/request-password-reset` | `{"email": "..."}` | `200` with the same text, whether the account exists or not |
| `POST /login/check-reset-token` | `{"token": "..."}` | `{"valid": true}` or `false`, so that your page can say that a link is dead before somebody types a password |
| `POST /login/reset-password` | `{"token": "...", "password": "..."}` | Sets the password. This one is there without the function too. |

- The function runs after the answer has been sent, so that the time does not tell whether there is an account. An error in it is logged with the id of the user, and the client learns nothing. In a test with `client` or `concurrent_client` the function has ended when the request returns.
- An account that is not active gets no link, and neither does one [without a password](#without-a-password). The email is looked up as it was typed, with its domain in lower case.
- The page behind the link serves [an invitation](#inviting) too: the last two routes take both tokens.
- The link works for 48 hours, or for as long as `KWIK_PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` says, and until the password changes.
- The new password ends the sessions of the account, and not its [API keys](#issuing-api-keys).
- A route of yours at one of the two new paths stays in the place of Kwik's.

### The limits on asking {#reset-limits}

Without a limit anybody could fill the mailbox of somebody else. There are always two:

- **An account gets three mails**, then one after 5 minutes, which doubles up to an hour. The answer stays `200`: the person has a link already, and it works until the password changes. Whoever sets a new password with a link can ask for three more. A mail that your function could not send counts too.
- **An address may ask ten times**, for whatever account, then once in 6 minutes. After that it gets `429` with `Retry-After`. Set up the [proxy](proxy.md) first, or all clients count as one.

Each worker counts for itself. To count elsewhere, or with other numbers, pass two [limiters](#login-limit):

```python
from kwik.auth import PasswordResetLimiters, SqlLoginLimiter

limiters = PasswordResetLimiters(
    address=SqlLoginLimiter(LoginLimit, failures=10, wait=360, longest_wait=360),
    account=SqlLoginLimiter(LoginLimit, failures=3, wait=300, longest_wait=3600),
)
kwik_app = Kwik(..., send_password_reset=send_reset_link, password_reset_limiters=limiters)
```

They can share the table of the login limit, since an attempt has another `purpose`: `"password-reset"` with the address and no account, and `"password-reset-mail"` with the id of the user and no address.

## Accounts without a password {#without-a-password}

An account may have no password: its `hashed_password` is None. That is for users who sign in by another way, such as another service, or who get a first password later. Create one with values that have no `hashed_password`, or with a schema of yours in which the `password` may be None:

```python
from kwik.crud import crud_users
from kwik.schemas import NewPassword, UserRegistration

user = await crud_users.create_from_values(
    values={"name": "Ada", "surname": "Lovelace", "email": "ada@example.com"}, context=context
)


class OpenRegistration(UserRegistration):
    password: NewPassword | None = None  # type: ignore[assignment]


registration = OpenRegistration(name="Grace", surname="Hopper", email="grace@example.com")
user = await crud_users.create(obj_in=registration, context=context)
```

`create_from_values` checks none of the values, so give it only what `UserProfile` takes: an account with an empty surname, or with an email such as `ada@corp.local`, makes each answer that shows it a `500`. A schema that is derived from `UserRegistration` checks the name, the surname and the email.

`UserRegistration`, and with it `POST /users/`, needs a password as before. A database that kwik 2.9 has made needs [a statement](migration-3.0.md#without-a-password) first.

For such an account every password is a wrong one:

| What | For an account without a password |
|---|---|
| `POST /login/access-token` | `401`, as for a wrong password |
| `PUT /users/me/password`, `PUT /users/{id}/password`, and a new email in `PUT /users/me` | refused, as with a wrong password |
| `PUT /users/{id}/reset-password`, which needs the permission `password_reset` | sets the first password |
| `POST /login/reset-password` with the link of [an invitation](#inviting) | sets the first password |
| `POST /login/request-password-reset` | the usual answer, and your function is not called: there is no password to forget |
| Impersonation, API keys and sessions | as for every account |

- **A client cannot tell it from any other account.** The answer is that to a wrong password and takes as long, and the [login limit](#login-limit) counts it. Only the [event](#sign-in-events) and the `reason` of the error say `no_password`.
- **`verify_password` and `check_password` take None for the hash**, return False and spend the time of a check. So a check of your own hands them `user.hashed_password` as it is, and calls `burn_password_check_async` only when there is no account.
- **Somebody without a password signs in through somebody else**, such as Google or the directory of a company, with [a link](#linked-logins) from the account to the login there.
- **A route of yours that signs such a user in by another way** opens the session with `CheckedAccount.of` and `open_checked_session`, as in [A login route of your own](#own-login), or without a store gives `create_token` the `password_hash=user.hashed_password`. Kwik's own login does it when your class [replaces `authenticate`](#replaced-authenticate).
- **The first password is a change like any other.** It ends the sessions of the account, its tokens without a session, and a login that began before it.
- **`PUT /users/me/password` sets no first password**, also where your `authenticate` lets the user in: it replaces one. The same goes for `crud_users.change_password`.
- **`generate_password_reset_token` raises a `ValueError` for None**, and no token resets the password of such an account.

An application that wants a password for every account declares the column again in its class, `hashed_password: Mapped[str] = mapped_column()`. The annotation alone does not change the column. For Pyright the line needs `# pyright: ignore[reportIncompatibleVariableOverride]` at its end, since the type is narrower than that of Kwik.

### Inviting somebody {#inviting}

`crud_users.invite` makes a link with which the user of such an account sets the first password. Who may invite, and the mail, are yours. This route sends it to an account that is there already, with the `Mail` of [Mail](mail.md#endpoint):

```python
from email.utils import formataddr

from kwik.core.enum import Permissions
from kwik.crud import crud_users
from kwik.database import after_commit
from kwik.dependencies import Settings, UserContext, forbid_privilege_escalation, has_permission
from kwik.mail import Email
from kwik.routers import AuthenticatedRouter

from myapp.mail import Mail

invitations_router = AuthenticatedRouter(prefix="/invitations")


@invitations_router.post("/{user_id}", status_code=202, dependencies=(has_permission(Permissions.password_reset),))
async def invite_user(user_id: int, context: UserContext, settings: Settings, mail: Mail) -> dict[str, str]:
    user = await crud_users.get_if_exist(entity_id=user_id, context=context)
    await forbid_privilege_escalation(actor=context.user, target=user, settings=settings, context=context)
    invitation = await crud_users.invite(user=user, settings=settings)
    link = f"https://app.example.com/reset#token={invitation.token}"
    text = f"Set your password until {invitation.expires_at:%d.%m. %H:%M} UTC: {link}"
    to = formataddr((user.name, user.email))
    after_commit(context.session, mail.send, Email(to=to, subject="Your account", text=text))
    return {"msg": "The invitation is on its way"}
```

Whoever has the link gets the account. So the route asks for what `PUT /users/{id}/reset-password` asks for, and refuses an account that has more rights than the caller. The link goes to the email of the account and nowhere else: not into the answer, and not into a log. The token is not in the `repr` of the `Invitation` either. When the mail could not be sent, the answer is the same and the log has the error, so invite again.

- **The page for a [forgotten password](#reset-link) serves this link too.** `POST /login/reset-password` takes the token, and so does `POST /login/check-reset-token`, which is there when you give `Kwik` a `send_password_reset`. A route of yours can ask `verify_invitation_token`, of `kwik.security`.
- **The link works for 48 hours**, or for as long as `KWIK_PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` says, and until the account has a password, whoever has set it. It does not work for an account that is inactive, or that has another email than at the invitation. The client gets the answer for a dead link, whatever the reason.
- **You can invite again.** Each of the links works until one of them was used. To end them all before, set a password, or deactivate the account until they have expired.
- **The first password ends the sessions** of the account, and its tokens without a session. The [event](#sign-in-events) is `password_changed` with the reason `invitation`.
- **`invite` raises an error** for an account with a password (`PasswordAlreadySetError`, a `409`), for an inactive one (`InactiveUserError`), and a `ValueError` for a new user who was not flushed yet. Without `settings=` it takes those of [`use_settings`](writing-endpoints.md#use-settings), as in a script.
- **A route of your own for the page** hands the id and the email that `verify_invitation_token` returns to `crud_users.set_first_password`, which looks at all of it again, and then calls `kwik.auth.revoke_user_sessions`.

!!! warning "If you take a password away"
    A link that has not expired works again when you set `hashed_password` to None, and so does a token without a session from before the first password. So revoke the sessions of the account then, and deactivate it until the older links have expired if that matters. Somebody who is to go on signing in needs a [link to a login](#linked-logins) at somebody else. Look for it first, with the row of the user locked, so that nobody removes the last one meanwhile: `select(User.id).where(User.id == user.id).with_for_update(key_share=True)`.

## Signing in through somebody else {#linked-logins}

With Google, Microsoft or the directory of a company, your application talks to the provider and checks its answer. Kwik keeps which account belongs to which person there, and opens the session. It needs [sessions](#sessions-on), and a table that you declare:

```python
from typing import Annotated, NamedTuple

import httpx2
from fastapi import APIRouter, Depends, Request, Response
from kwik.auth import LinkedLoginColumns, LinkedLogins, emit_sign_in_event, open_linked_session, send_refresh_cookie
from kwik.database import after_commit
from kwik.dependencies import AuthSessions, Session, Settings, current_token, current_user, signed_in_only
from kwik.exceptions import AccessDeniedError, AuthenticationFailedError, BadRequestError, EntityNotFoundError
from kwik.models import Base
from kwik.schemas import Token
from pydantic import BaseModel

PROVIDER = "https://login.example.com/tenants/17"
CLIENT = {"client_id": "...", "client_secret": "..."}  # and what else your provider asks for


class LinkedLogin(LinkedLoginColumns, Base):
    __tablename__ = "linked_logins"


linked_logins = LinkedLogins(LinkedLogin)


class ProviderAnswer(BaseModel):
    code: str
    state: str


class Person(NamedTuple):
    subject: str
    email: str
    email_is_verified: bool
    name: str
    surname: str
    is_staff: bool


async def ask_provider(answer: ProviderAnswer) -> Person:
    # Compare `answer.state` with the one that you gave to this browser before it went to the provider, and refuse
    # another one. Without that an attacker can have the browser of a victim send the attacker's own code. At the route
    # that adds a link, the login of the attacker then belongs to the account of the victim, and opens it from then on.
    # At those that sign in, the victim is in the account of the attacker.
    async with httpx2.AsyncClient() as client:
        form = {"grant_type": "authorization_code", "code": answer.code} | CLIENT
        tokens = await client.post(f"{PROVIDER}/token", data=form)
        if tokens.is_error:
            raise BadRequestError("The provider does not know this code")
        # Let a library for OpenID Connect check the ID token that is in `tokens` too: its signature, issuer, audience
        # and expiry, and that its `nonce` is the one that you sent. Its `sub` has to be that of the `claims` below.
        bearer = {"Authorization": f"Bearer {tokens.json()['access_token']}"}
        claims = (await client.get(f"{PROVIDER}/userinfo", headers=bearer)).raise_for_status().json()
    if not claims.get("sub"):
        raise BadRequestError("The provider does not say who this is")
    # A provider may leave the email or the name out, or give a name of one word. That matters only for somebody who
    # gets an account.
    name, _, surname = (claims.get("name") or "").partition(" ")
    return Person(
        subject=claims["sub"],
        email=claims.get("email") or "",
        email_is_verified=claims.get("email_verified") is True,
        name=name,
        surname=surname,
        is_staff="staff" in (claims.get("groups") or []),
    )


ExternalPerson = Annotated[Person, Depends(ask_provider)]
router = APIRouter()


@router.post("/login/external", response_model=Token)
async def log_in_externally(
    person: ExternalPerson,
    request: Request,
    response: Response,
    session: Session,
    settings: Settings,
    store: AuthSessions,
) -> Token:
    assert store is not None  # this application has sessions
    try:
        issued = await open_linked_session(
            provider=PROVIDER,
            subject=person.subject,
            links=linked_logins,
            session=session,
            settings=settings,
            store=store,
        )
    except AuthenticationFailedError as error:
        await emit_sign_in_event(request, "sign_in_refused", user_id=error.user_id, reason=error.reason)
        raise
    opened = issued.record
    after_commit(session, emit_sign_in_event, request, "signed_in", user_id=opened.user_id, session_id=opened.id)
    return send_refresh_cookie(request, response, issued.token, settings=settings)


def refuse_impersonation(token: current_token) -> None:
    if token.kwik_impersonate:
        raise AccessDeniedError("Not during an impersonation")


oneself = (signed_in_only(), Depends(refuse_impersonation))


@router.post("/users/me/logins", status_code=204, dependencies=oneself)
async def link_own_account(person: ExternalPerson, user: current_user, session: Session) -> None:
    await linked_logins.link(user=user, provider=PROVIDER, subject=person.subject, session=session)


@router.delete("/users/me/logins/{login_id}", status_code=204, dependencies=oneself)
async def unlink_own_account(
    login_id: int, user: current_user, request: Request, session: Session, store: AuthSessions
) -> None:
    links = await linked_logins.of(user=user, session=session)
    link = next((each for each in links if each.id == login_id), None)
    if link is None:
        raise EntityNotFoundError
    ended = await linked_logins.unlink(link, session=session, store=store)
    name = "myapp.login_unlinked"
    after_commit(session, emit_sign_in_event, request, name, user_id=user.id, ended_session_ids=ended)
```

The browser comes back from the provider to a page of yours, which sends the `code` and the `state` to one of these routes. Somebody who has an account signs in to it as before, links it once with the second route, and from then on uses the first.

Whoever a link leads to is signed in. So:

- **No function looks for an account by its email.** At some providers people can change their address, or type any they like, and accounts were taken over that way: whoever had written the address of somebody else there got their account here. Do not do it yourself either. Somebody who has an account shows that it is theirs by signing in to it, and links it then.
- **`provider` is the issuer with its tenant**, the claim `iss`, and not a name like `microsoft`: a `subject` is unique only within its issuer, and whoever runs a tenant of their own decides what it says. Accept no issuer that you do not know.
- **`subject` is the id that the person has there**, the claim `sub`, and never the email or a name, which can go to somebody else. Kwik compares both exactly, with their case and their spaces. None, an empty text, and one that is longer than its column, or than 255 characters, are a `ValueError`, since a provider that sends no `sub` would otherwise be one person for everybody, and a number is a `TypeError`: hand on `str(...)` of it. A column that is shorter in the database than in the class is a `RuntimeError` of `link`, when PostgreSQL has cut spaces off the end: the link would be that of another person.
- **A session goes on after the provider has switched the person off.** A refresh does not ask there. A `lifetime` of [the table of the sessions](#session-table) sets a limit to that. When you hear that somebody has left, deactivate the account, which ends its sessions.
- **A new link is a new key to the account.** So the route for it refuses an [impersonation](#impersonation), after which the link would stay. A route with which an administrator links others asks for what `PUT /users/{id}/reset-password` asks for, and calls [`forbid_privilege_escalation`](#escalation-guard). If a stolen token must not be enough for a link, ask for the password once more, as `PUT /users/me/password` does.
- **A new password ends no link.** It ends the sessions, and whoever is linked signs in again. If somebody else has had the account, look at its links with `of`, and `unlink` those that are not the user's.

`open_linked_session` raises `AuthenticationFailedError`, for which the client gets the answer to a wrong password. Its `reason` is `"not_linked"` when nobody is linked to that person, `"inactive"` when the account is not active, or when [`crud_users.get`](autocrud.md#overriding) does not find it, as one that a rule of your application hides, and `"changed"` when the link was removed, or the account deactivated or deleted, while the session was opened. The column `is_active` counts for that, and not a method `is_active` of your class, as at the login with a password. No session is left after a refusal, and the database session is rolled back, with all that the request has written. Otherwise the rows of the user and of the link stay locked until the commit, as at [a login of your own](#own-login). It sends no [event](#own-sign-in-events), so the route does, and the [login limit](#login-limit) does not count it: nobody guesses there.

`LinkedLogins` has four methods, which commit nothing:

| Method | |
|---|---|
| `find(provider=, subject=, session=)` | The link, or None. |
| `link(user=, provider=, subject=, session=, columns=None)` | Makes a link, or returns the one that the user has already. If the person is linked to another account it is a `DuplicatedEntityError`, a `409`. `columns` are values for columns of yours. |
| `of(user=, session=)` | All links of a user, the oldest first. |
| `unlink(link, session=, store=, even_if_last=False)` | Deletes a link and ends every session of the user, since a session does not know by which link it was opened. It returns the ids of those sessions, and nothing when the store does not say. With None as the `store` none ends. |

- **`unlink` sends no [event](#own-sign-in-events)**, so the route above does, with the sessions that have ended.
- **The last way to sign in stays.** `unlink` raises `LastLoginError`, a `409`, for an account that has neither a [password](#without-a-password) nor another link. API keys and open sessions do not count. `even_if_last=True` is for an administrator who wants just that.
- **Somebody can have several links**, also at one provider. Whoever deletes a user deletes the links with it.
- **Columns of yours** go into the class, as in the table of the sessions. If you write a `__table_args__`, which replaces the one of Kwik, put `UniqueConstraint("provider", "subject")` into it: without that `LinkedLogins` is a `TypeError`, since one person could have two accounts. You can declare `provider` and `subject` again, with a `String` or a `Text`. Another type is a `TypeError`, such as `CHAR` or one of your own: it may change a text, and the link would be that of somebody else.
- **The migration has to have the constraint too.** `LinkedLogins` looks at the class and not at the database.
- **All of it is for `READ COMMITTED`**, the default of PostgreSQL, as the store of the sessions is.

### An account at the first sign-in {#first-external-login}

Who may have an account is for you to say. Here everybody may whom the company calls its staff, and the account has no password:

```python
from kwik.crud import crud_users
from kwik.dependencies import NoUserContext
from kwik.schemas import UserRegistration
from pydantic import ValidationError


class ExternalRegistration(UserRegistration):
    password: None = None  # type: ignore[assignment]


@router.post("/login/staff", response_model=Token)
async def log_in_staff(
    person: ExternalPerson,
    request: Request,
    response: Response,
    context: NoUserContext,
    settings: Settings,
    store: AuthSessions,
) -> Token:
    session = context.session
    may_join = person.is_staff and person.email_is_verified
    if may_join and await linked_logins.find(provider=PROVIDER, subject=person.subject, session=session) is None:
        try:
            registration = ExternalRegistration(name=person.name, surname=person.surname, email=person.email)
        except ValidationError:
            # Without the error of Pydantic, which has the values.
            raise BadRequestError("The provider gives no name or address with which an account can be made") from None
        user = await crud_users.create(obj_in=registration, context=context)
        await linked_logins.link(user=user, provider=PROVIDER, subject=person.subject, session=session)
    return await log_in_externally(person, request, response, session, settings, store)
```

The account is made with a schema, so Kwik's rules for a name, a surname and an email decide, as at a registration. Where what the provider says does not pass them, as a name of one word or the address `ada@corp.local`, the answer is a `400` that says so, and there is no account.

Account, link and session are one transaction: if the session is refused, there is no account either. Only a [store](#store) with a database connection of its own does not see the account yet, so commit before the last line there.

- **The email has to be verified**, since the link for a [forgotten password](#reset-link) and that of [an invitation](#inviting) go there later. Providers say so with the claim `email_verified`, and some never do: then ask for the address yourself, and let the person confirm it.
- **`is_staff` is asked only when the account is made.** Somebody who leaves the staff later still signs in by the link. If you want it asked each time, refuse everybody else at the top of the route, and give them no other route by which the link opens a session.

If somebody has the email already, `create` raises a `DuplicatedEntityError`, and that is right: it may be another person. Whoever it is signs in as before, and links the account. When the same person comes for the first time with two requests at once, one of them gets this `409` too, and the next attempt works.

## The store contract {#store}

For sessions in a table take the [store of Kwik](#session-table). To keep them somewhere else you persist the record and implement the protocol, both in `kwik.auth`. Every method is a coroutine function.

```python
@dataclass
class AuthSession:
    id: str
    user_id: int
    created_at: datetime
    expires_at: datetime  # refresh expiry, whole seconds
    refresh_token_id: str  # jti of the current refresh token
    impersonator_user_id: int | None = None
    parent_session_id: str | None = None
    previous_refresh_token_id: str | None = None
    rotated_at: datetime | None = None
    revoked_at: datetime | None = None
```

Every datetime is timezone-aware UTC, on the way in and on the way out; normalise with `.astimezone(UTC)` if the database session time zone is not UTC. The store has six methods:

| Method | Contract |
|--------|----------|
| `create(session)` | Persist a new record. |
| `get(session_id)` | Return the record or `None`. |
| `update(session)` | Replace the record. For your own use; kwik's refresh never calls it. Setting `revoked_at` through `update` does not cascade to child sessions, so revoke with `revoke`. |
| `rotate(session_id, *, expected_token_id, new_token_id, expires_at, rotated_at)` | Compare-and-set, see below. |
| `revoke(session_id, *, at)` | Set `revoked_at` on the session and on every session whose `parent_session_id` is it. Return a list of the ids that this call has ended, or `None` when the store does not say. One that had expired had ended before. |
| `revoke_user(user_id, *, at, except_session_id=None)` | Revoke every session the user signed in to (`user_id` matches and `impersonator_user_id` is null) and the impersonation sessions opened from them, except `except_session_id`. Return what `revoke` does. |

kwik calls `revoke_user` when a password is changed or reset (`PUT /users/me/password`, `PUT /users/{id}/password`, `PUT /users/{id}/reset-password`, `POST /login/reset-password`), keeping the session the change was made from. The request has locked the row of the user by then, so a store with a connection of its own must not lock that row in `revoke_user`: the two would wait for each other without end. `POST /login/stop_impersonating` calls `revoke` with the row of the impersonator locked, so there the same goes for the user of `impersonator_user_id`. `LinkedLogins.unlink` calls `revoke_user` in the same way, with the row of the user locked. Your own code can do the same with `await kwik.auth.revoke_user_sessions(user_id=..., store=...)`, after it has written the new password and flushed it.

`create` runs at each login. Kwik compares the account before it and once more after it, then with the row of the user locked until the commit, so that no session is left that was opened with a password that is changed meanwhile. `open_linked_session` does the same, and locks [the link](#linked-logins) after the user. `POST /login/stop_impersonating` locks the impersonator in the same way, and so does `POST /login/impersonate`, which asks `get` then whether the impersonator's own session goes on. If the second comparison fails, kwik rolls back the session of the request, and calls `revoke` if `get` still finds the new session. For a store this means:

- `create` returns only after it has saved the session, in the transaction of the request or in one of its own. The tokens are made from the record after it, so it may give the record a nearer `expires_at`, or another `id`.
- While `create` runs, the login has locked nothing, and holds no database connection, unless a dependency of yours has begun a transaction or a replaced `authenticate` has sent a statement. So a store with a connection of its own may also write to the row of the user there.
- A store on the session of the request that changes *other* sessions of the user in `create`, for example to limit their number, first locks the row of the user, with `select(User.id).where(User.id == session.user_id).with_for_update(key_share=True)`. A change of the password goes in this order too. Otherwise the two can wait for each other when they come at the same time, and PostgreSQL ends one of them with an error.
- A login waits for a transaction that has written to the user, and holds a database connection meanwhile. A job that writes to many users in one long transaction can so take all connections of the pool: let it commit in small parts.
- Where the database lets a login read the row of the user but not lock it, the login goes on without the lock, and each one logs a warning. A change of the password at the same moment can then miss the new session, as can the removal of a [link](#linked-logins), and two requests can remove the last two links of an account. This is so in a read-only transaction, for a role that may not update the table, and with row-level security when no policy shows the row for an update.
- All this is for `READ COMMITTED`, the default of PostgreSQL. At `REPEATABLE READ` a change of the password does not see what others have committed since its transaction began, so a store on the session of the request can miss a session that was opened meanwhile: revoke on a connection of its own there. A login at this level or at `SERIALIZABLE` ends with an error, and without a session, when the row of the user changes while the session is opened.

`rotate` must be atomic. Two concurrent refreshes with the same token must not both win, so do it as one statement:

```sql
UPDATE auth_sessions
SET previous_refresh_token_id = refresh_token_id,
    refresh_token_id = :new,
    expires_at = LEAST(:expires_at, created_at + interval '90 days'),
    rotated_at = :rotated_at
WHERE id = :id
  AND refresh_token_id = :expected
  AND revoked_at IS NULL
RETURNING *
```

It returns the new record (the clamped one: kwik mints the refresh token's expiry from the returned `expires_at`), or `None` when another rotation won or the session does not exist. kwik then re-reads the session and applies the grace check. The `revoked_at IS NULL` condition is not required by the protocol, but it keeps a revoked session from rotating in a race with `revoke`.

`get` runs once on every authenticated request. Keep it one indexed read. If you cache it, the cache TTL is your revocation bound.

The hard cap on a session (for example 90 days from `created_at`, however often it refreshes) is the store's policy, not kwik's. Enforce it in `rotate`: clamp the new `expires_at`, as the `LEAST(...)` above does, because every rotation overwrites `expires_at`. Changing it through `update` would not last. Use `update` only to revoke. When the cap has passed already, as for old sessions after you have introduced it, `rotate` returns the record all the same, with the `expires_at` that has passed: kwik answers `401` then. `None` would say that the token was used before, and kwik would take it for a stolen one. `PUT /users/{id}` with `"is_active": false` revokes the sessions that the user signed in to, and `refresh_session` revokes the session of a user who is inactive or gone. Code of yours that deactivates a user in another way, or that calls the endpoint function `update_user` without its `store`, calls `revoke_user_sessions` itself: until the next refresh the access tokens of before work again when the account is activated again.

### Revocation must be durable {#durable-revocation}

When `refresh_session` detects reuse, or finds a child session whose parent is dead, it calls `store.revoke(...)` and then raises `SessionRevokedError`, a subclass of `InvalidBearerTokenError` with the same 401 and challenge. A request that raises normally rolls back kwik's request database session, which would discard a revocation the store wrote through it. kwik makes an exception for `SessionRevokedError`: it commits the request session, then lets the error answer the 401. A store bound to the request session therefore keeps its revocation, on kwik's `POST /login/refresh` and on any application route that calls `refresh_session` under a `Kwik` app, provided `SessionRevokedError` itself propagates out of the endpoint or the endpoint returns normally.

Do not catch `SessionRevokedError` and raise a different exception, for example an `HTTPException` that carries a `Set-Cookie` header to clear the refresh cookie: the request session is then rolled back and the revocation is lost. To add headers, copy them onto the caught instance and re-raise it with a bare `raise` (`exc.headers = {**(exc.headers or {}), "Set-Cookie": ...}`), or register an exception handler for `SessionRevokedError` (handlers run after the commit), or make `revoke` commit in its own transaction.

The commit covers everything pending in the request session. On `POST /login/refresh` the store's own writes are the only ones, but an application route that writes other data and then calls `refresh_session` has those writes committed too when the session is revoked.

Outside a `Kwik` app (a worker, a script, a FastAPI app without kwik's commit dependency) nothing commits for you: commit after a `SessionRevokedError` yourself, or let `revoke` of your store commit on its own, with a separate connection or session. Such a store works under a `Kwik` app too. Keep `rotate` and `get` on the request session.

## Impersonation {#impersonation}

`POST /login/impersonate?user_id=...` requires the permission `impersonification`. So does each request with the token of an impersonation, whichever route began it: a route of your own that calls `open_session` or `create_token` with `impersonator_user_id=` can ask for another permission as well, but the impersonator has to hold this one and, with the [guard](#escalation-guard) on, each permission that the user holds. With a store it opens a child session: `user_id` is the impersonated user, `impersonator_user_id` the caller, and `parent_session_id` the caller's own session. The child has its own refresh token, and the token's `kwik_impersonate` claim keeps naming the impersonator across refreshes.

- Impersonating while already impersonating is refused with `403`, with or without a store.
- Impersonating a user who holds permissions the caller lacks is refused with `403` (see below).
- Without a store, the impersonation token and the token `stop_impersonating` returns expire when the caller's original token does, so the pair cannot be used to renew a token.
- `POST /login/stop_impersonating` revokes the child session and opens a fresh session for the impersonator. The impersonator's own session, possibly in use in another tab, is left alone, unless the refresh token is in a [cookie](#refresh-cookie), where the browser has lost the one of that session: then it ends too. The fresh one takes over its `created_at` and expires no later, so the hard cap of the store counts from the login. It answers `401` if the child or the parent is no longer active, or when the fresh one would be older than the store lets a session be.
- An impersonation ends when the impersonator no longer holds `impersonification`, or when the user holds a permission that the impersonator lacks, for example because of a new role. Every route that loads the user checks both on each request and refuses the token with `401`, with or without a store. For the second reason each refused request logs the warning of the guard. `POST /login/refresh`, or a route of yours that calls `refresh_session`, revokes the child session. With a store that refresh ends the impersonation for good; before it, and without a store, the token works again when both conditions hold again, until it expires.
- A route of your own that begins an impersonation can leave the rest to `impersonate` of `kwik.api.endpoints.login`, as [every route that adds a rule](writing-endpoints.md#overriding-built-in-routes). Give it the `request` and the `response` too, or the refresh token is in the body also when there is a cookie for it. It answers `401` when the password of the impersonator was changed meanwhile from another session. One that calls `open_session` itself first locks the row of the impersonator, as [a login](#own-login) does for the user, and then checks the token of the request once more with `require_active_session`.
- Until then, `POST /login/stop_impersonating` still gives the impersonator a token of their own. After the refresh the session of the impersonation is gone, but not the impersonator's own: a client that kept its tokens goes on with them, and any other has to log in, as everybody with the cookie. `logout`, `is_impersonating` and a route of a plain `APIRouter` that reads only `current_token` do not load the user, so they accept the token as long as its session is active.
- Revoking the parent revokes the children, so the store's `revoke` must cascade.
- Each request of an impersonation looks at the parent session too, since the store does not see a child that is opened at the moment when the parent ends. The token is refused with `401` when the parent is missing or inactive, and `refresh_session` revokes the child then.

## Privilege escalation guard {#escalation-guard}

Some permissions act on other accounts: `impersonification`, `password_reset`, `user_update`, and `role_update` with `user_update` (putting users in roles). kwik's endpoints refuse to use them beyond the caller's own permissions:

- `POST /login/impersonate`, `PUT /users/{id}` and `PUT /users/{id}/reset-password` answer `403` when the target user holds a permission the caller lacks. The permissions of the inactive roles of the target count too, because somebody may activate the role again.
- `POST /roles/{id}/users`, and `PUT /roles/{id}` when it activates an inactive role, answer `403` when the role grants a permission the caller lacks.
- `PUT /roles/{id}` with a new name or `"is_active": false`, `DELETE /roles/{id}/permissions`, `DELETE /roles/{id}/users` and `DELETE /roles/{id}/users/{user_id}` answer `403` in the same case, and `DELETE /permissions/{id}` and `DELETE /permissions/{id}/roles` when the caller lacks the permission and a role has it: what others hold protects their accounts.

Acting on oneself is always allowed, unless [a column gives rights](#rights-by-column). `role_update` with `permission_update` is the right to administer access control: whoever holds both can assign any permission to a role, which is not covered because a newly created permission is held by nobody. So the last rule does not stop them, nor does an inactive role of the target. Grant that pair to administrators only.

`PUT /permissions/{id}` with a new name needs the pair too, because permissions are checked by name. That is a permission of the route and no comparison of two accounts: it holds with the guard on or off.

The guard compares permissions. A role that grants none is not protected, so let your code check a permission, and not the name of a role, for what matters. If your permissions do not come from roles, [override `permission_names`](autocrud.md#permission-source): the guard then goes by the same answer as your routes, for the caller and for the target. In a class that replaces `get_permissions` instead, what the method gives protects the account besides what its roles grant: it can add to that, and not take from it. One that replaces only `has_permissions` gives an account rights and no protection, because the guard does not learn of them. Nor does it then notice that somebody changes a field on which such a rule rests, as the email. The [migration guide](migration-2.0.md#override-contract) has an example.

The `detail` of the answer says which of these rules refused the request, and that an inactive role of the user is the reason when it is, since `GET /users/{id}/roles` does not list those. A warning in the log names the ids of the caller and of the user, role or permission, and the permissions that the caller lacks.

Your own endpoints can apply the rule with `await kwik.dependencies.forbid_privilege_escalation(actor=..., target=..., permissions=..., settings=..., context=...)`. Give the `permissions` by their names as they are in the database: the guard compares them exactly, and refuses one that does not exist. `PRIVILEGE_ESCALATION_GUARD=False` switches it off, there and in kwik's endpoints, together with the protection of [the last administrator](#last-administrator): each route then asks only for its permissions, and an impersonation only for `impersonification`.

### Columns that give rights {#rights-by-column}

When your class of `crud_users` replaces `permission_names`, `dormant_permission_names` or `get_permissions`, a column of yours may decide what somebody may do, as a level does. So the guard then looks at what a write gives. `create`, `update`, `create_from_values` and `update_from_values` read what the account and the caller hold before and after the write, and raise an `AccessDeniedError`, a `403`, when it gives more than the caller has:

- **What the account holds after the write and did not hold before, the caller needs**, and so for everything that a new account holds. Whoever holds the permissions of a level can give it, and a level can always be lowered, also one's own.
- **The caller gains nothing**, whoever's row is written: a column of one account may give rights to another, as the name of a deputy.
- **What the account would only have again one day**, because it is among its [dormant permissions](autocrud.md#permission-source) after the write and was not before, the caller needs too, unless they hold `role_update` and `permission_update` together.

That holds for `crud_users` and for every other object of a class derived from `CRUDUsers`, as one that you make beside it for an import. An application has one rule, so that of `crud_users` counts there too, also where the class of the other object has another one.

The check is around the whole call, so it sees what an override of yours writes before and after `super()`, and it also counts in the endpoints that are yours. What was written is undone, in the database and in the objects of the session, so code that catches the error can go on with the transaction. The `detail` is `The change gives permissions that you lack`, and the warning in the log is the one described above. Without a user in the context, as in a registration or a seed, nothing is checked.

`POST /roles/{id}/users` and `DELETE /roles/{id}/users/{user_id}` look at the user and at the caller in the same way. `PUT /roles/{id}`, with a new name or a switch, and `DELETE /roles/{id}/users` look at the caller alone.

**A column of a role that your `permission_names` reads is a right**, like a permission of the role. To set one in Kwik's routes takes `role_update` and `permission_update` together; an update that [sends it back unchanged](writing-endpoints.md#own-schemas) needs no more than `role_update`. Activating a role and assigning an inactive one take both permissions too, when your class of `crud_users` replaces one of the three methods and your class for roles has columns of yours: Kwik does not look up what the role would give to whom.

`PRIVILEGE_ESCALATION_GUARD=False` switches this off as well. For the four methods, and where a route compares before and after, that is the setting of the application that serves the request, or of the run of an `AsyncRunner`, and not one that a test puts into `app.dependency_overrides`. A script that has given Kwik no settings has the guard.

The guard counts on a few things:

- **The rule answers from the rows as they are now.** With a cache, the time or another service in it, its two answers can differ for another reason than the write. Then the guard refuses too much, or sees too little.
- **An override keeps the names of the arguments** that Kwik has, `entity_id` and `context`, and returns the account that it has written. Of one that takes them by position under other names, only what `super()` writes is looked at, and so for an account that `create` has written without `super()` and does not return.
- **An override awaits the writes of `crud_users` one after the other**, those of `super()` too, and not in an `asyncio.TaskGroup`: out of a task group a refusal comes as an `ExceptionGroup`, and the answer is a `500` in place of the `403`.
- **The methods are those of the class statement**, also from a base class. One that is set on the class or the object later, as by a test, is not looked at.
- **The session holds few objects.** With a rule of your own, each of these writes looks at every object that the session holds, so a task that imports many rows in the name of a user works in portions, with a session for each.

And it does not see everything:

- **What others gain by a change of a role.** A new name, if your rule goes by it, or a switch may give something to everybody who is in the role, and a role that takes something away gives it back when it is switched off or loses its users. Kwik looks at the caller there, and at the one user who is taken out.
- **A table of yours that hangs on a role or a user**, when your own code writes it. The same goes for what is written outside of the four methods: by a statement, by the flush of an object that was changed, by `crud_roles`, and by a class of yours for users that is derived from `AutoCRUD` directly.
- **What is taken away.** Whoever may change a role or assign one can take a right from others by it that they lack themselves, if only a column says that the role gives or takes that right.

If your rule works like this, guard these routes yourself.

## API keys {#api-keys}

`kwik.routers.ApiKeyRouter` authenticates with an `X-API-Key` header instead of a bearer token, against the hashed keys in the table `api_keys`, for which your application has [a class](own-models.md): its own, or `ApiKey` of `kwik.models.plain`. An endpoint on it gets its context from `ApiKeyContext` and the user from `resolved_user`; `has_permission` works as on an `AuthenticatedRouter`. The key alone decides who makes the request: a bearer token sent with it is not looked at, and `current_user`, `current_token` and `UserContext` answer `401` there.

### Issuing and revoking keys {#issuing-api-keys}

`crud_api_keys`, of `kwik.crud`, makes the keys. Who may ask for one is a question for your application, so Kwik has no routes for it. These three let users manage their own:

```python
from fastapi import Response

from kwik.crud import NewApiKey, crud_api_keys
from kwik.dependencies import UserContext, current_token
from kwik.exceptions import AccessDeniedError
from kwik.models import ApiKeyColumns
from kwik.models.plain import ApiKey, Permission, Role, User  # noqa: F401 - Kwik's tables, or your own
from kwik.routers import AuthenticatedRouter
from kwik.schemas import ApiKeyDefinition, ApiKeyIssued, ApiKeyProfile

keys_router = AuthenticatedRouter(prefix="/api-keys")


def refuse_impersonation(token: current_token) -> None:
    if token.kwik_impersonate:
        raise AccessDeniedError("Not during an impersonation")


@keys_router.post("/", response_model=ApiKeyIssued, status_code=201)
async def issue_key(
    key_in: ApiKeyDefinition, context: UserContext, token: current_token, response: Response
) -> NewApiKey:
    refuse_impersonation(token)
    response.headers["Cache-Control"] = "no-store"
    return await crud_api_keys.issue(
        name=key_in.name, expires_at=key_in.expires_at, user_id=context.user.id, context=context
    )


@keys_router.get("/", response_model=list[ApiKeyProfile])
async def list_keys(context: UserContext) -> list[ApiKeyColumns]:
    return await crud_api_keys.keys_of(user_id=context.user.id, context=context)


@keys_router.delete("/{key_id}", response_model=ApiKeyProfile)
async def revoke_key(key_id: int, context: UserContext, token: current_token) -> ApiKeyColumns:
    refuse_impersonation(token)
    return await crud_api_keys.revoke(key_id=key_id, user_id=context.user.id, context=context)
```

- The answer to the first route is the only one that has the key: `{"api_key": {...}, "key": "kwik_..."}`. The table has its hash and its last four characters.
- If your application has a schema `ApiKeyProfile` of its own, FastAPI gives both a long name in the OpenAPI document. A generated client then sees another name for yours.
- The routes are on an `AuthenticatedRouter`, which needs a bearer token. With an `ApiKeyRouter` a key could make another one, and revoking it would not end that.
- A key that is made during an [impersonation](#impersonation) would outlive it, so the routes refuse that.
- `revoke` finds only a key of the user that you name, and answers `404` otherwise. `revoke_any` is for an administrator, and `revoke_all_of` revokes all keys of a user.

`issue` takes a `prefix` of at most 8 characters, `kwik_` unless you give another one, by which people and scanners for secrets recognise your keys. A key that has expired or was revoked is refused, and so is one of a user who is not active.

!!! warning "A new password ends no key"
    When a password is changed or reset, the [sessions](#sessions-on) of the user end, and the API keys go on. If somebody else has had the account, call `revoke_all_of` too.

For keys that you import from another system, `kwik.security.hash_api_key` is the hash that belongs in `key_hash`.

#### Columns of yours, and a check at each use {#api-key-columns}

[Your class for the keys](own-models.md) may have columns of its own, such as what a key may be used for. `issue` takes their values as `columns`, and the method `check` of `crud_api_keys` sees each request with a valid key. It does nothing until you override it, and refuses by raising. This module gives each key scopes, and its class takes the place of `ApiKey` of `kwik.models.plain`:

```python
# myapp/api_keys.py
from fastapi.requests import HTTPConnection
from sqlalchemy import ARRAY, String
from sqlalchemy.orm import Mapped, mapped_column

from kwik.crud import Context, CRUDApiKeys, NewApiKey, use_crud_api_keys
from kwik.dependencies import ApiKeyContext
from kwik.exceptions import AccessDeniedError
from kwik.models import ApiKeyColumns, Base
from kwik.models.plain import Permission, Role, User  # noqa: F401 - Kwik's tables, or your own
from kwik.routers import ApiKeyRouter


class ApiKey(ApiKeyColumns, Base):
    __tablename__ = "api_keys"

    # What the key may do: "read", "write" or both. A key without a scope opens nothing.
    scopes: Mapped[list[str]] = mapped_column(ARRAY(String), server_default="{}")


class AppApiKeys(CRUDApiKeys[ApiKey]):
    async def check(self, api_key: ApiKey, request: HTTPConnection) -> None:
        # This holds as long as no GET route of yours changes anything.
        needed = "read" if request.scope["method"] in {"GET", "HEAD"} else "write"
        if needed not in api_key.scopes:
            raise AccessDeniedError("This key has no scope for this route")


crud_api_keys = use_crud_api_keys(AppApiKeys())

reports_router = ApiKeyRouter(prefix="/report")


@reports_router.get("/{year}")
async def report_of_year(year: int, context: ApiKeyContext) -> str:
    return f"The report of {year} for {context.user.name}"


@reports_router.post("/{year}")
async def renew_report_of_year(year: int, context: ApiKeyContext) -> str:
    return f"{context.user.name} has renewed the report of {year}"


async def issue_key_to_read(user_id: int, context: Context) -> NewApiKey[ApiKey]:
    return await crud_api_keys.issue(name="reports", user_id=user_id, context=context, columns={"scopes": ["read"]})
```

With the router in your application, a key from `issue_key_to_read` can `GET /report/{year}` and gets a `403` for a `POST` there. A key that has both scopes can do both. The keys that are there when the column is added have no scope, and open nothing: if they are to go on as before, let the migration run `UPDATE api_keys SET scopes = '{read,write}'` after it has added the column.

- `columns` has values for the columns that you have added, by the names of their attributes. A column that Kwik has or sets, also an audit column of your class such as `creator_user_id`, or a name that is no column, as that of a relationship, is a `TypeError`. A column that needs a value and gets none is an error of the database, as for any model.
- Your class for the keys may have the audit columns of `RecordInfoMixin` or `UserMixin`. `issue` writes the user of its context as `creator_user_id`, and `revoke`, `revoke_any` and `revoke_all_of` write it as `last_modifier_user_id`. That is who has done it, whoever the key belongs to. For a context without a user it is the one that [`set_audit_user`](database.md#audit-user) has named. With neither of them, `issue` leaves the column empty, which the `creator_user_id` of the mixins does not take, and a revoke leaves `last_modifier_user_id` as it was, so that it can name whoever has changed the key before. A use of a key writes `last_used_at` and leaves `last_modification_time` as it was, unless a `check` of yours changes the row of the key, which is a change like any other.
- Kwik awaits `check` last, for a key that exists, is not revoked and has not expired, and whose user is active. What `check` raises is the answer, and the key does not count as used then: `last_used_at` stays as it was. Write `check` with `async def`.
- `check` gets no session: `async_object_session(api_key)`, of `sqlalchemy.ext.asyncio`, is that of the request. What it writes for a key that it lets in is committed before the endpoint begins, with the user of the key as its audit user where [`RECORD_AUDIT_USER`](database.md#audit-user) records that. If a dependency has queried with the session before, it is committed or rolled back with the request instead.
- What `check` writes there for a key that it refuses is rolled back with the request, so count refused attempts elsewhere, as in the log. A dependency of yours that catches the error of `verify_api_key` and goes on calls `await session.rollback()`, or what `check` has written is committed with the request.
- `check` can only refuse more: `has_permission` of a route counts as before, with the permissions of the user.
- The route `issue_key` above gives no scopes, so its keys would open nothing here. Let it hand `columns={"scopes": ...}` to `issue`, with a schema of yours that says which scopes a client may ask for.

## Outside FastAPI {#outside-fastapi}

For SSE endpoints, [WebSocket routes](writing-endpoints.md#websockets), workers and scripts, `authenticate_from_token` takes the store, so the session check applies there too:

```python
from kwik.auth import store_for
from kwik.security import authenticate_from_token

store = store_for(app, session)  # the application's store; None when it has none
user = await authenticate_from_token(token=raw_token, settings=settings, session=session, store=store)
```

`store_for` calls a store factory with `None` instead of the request. It needs the application only for its state; in a process without one, make the store yourself.

### Connections that stay open {#open-connections}

A stream or a WebSocket lasts longer than its access token, and the check at its start says nothing about later. Keep the payload of the token, and check it again from time to time with `authenticate_from_payload`. It refuses what `authenticate_from_token` refuses, except for the expiry: a session that was revoked, an account that was deactivated or has another password, and an impersonation that is no longer allowed.

```python
from kwik.security import authenticate_from_payload, decode_token

payload = decode_token(token=raw_token, settings=settings)
...  # each half a minute, while the connection is open
await authenticate_from_payload(payload=payload, settings=settings, session=session, store=store)
```

It raises an error when the connection has to end. Take a database session for each check, rather than one that keeps its connection as long as the client stays. A payload proves nothing by itself: take it from `decode_token`, or from a place that only your application writes to, never from the client. With a store, it has to name its session. `store` has no default here: pass `None` only if your application has no sessions, since a session that was revoked would pass without it.

To check only the session of a payload, import `require_active_session` from `kwik.auth` and call `await require_active_session(payload=payload, store=store)`. It returns the `AuthSession`, or `None` when `store` is `None`. With a store it raises `InvalidBearerTokenError` when the token has no session id or is not an access token, or when the session is missing, revoked or expired. `open_session`, `refresh_session` and `revoke_session` are the same coroutine functions the login routes call. Outside a `Kwik` app, commit after a `SessionRevokedError` yourself if your store revokes through a session you control (see [Revocation must be durable](#store)).

!!! warning "Await the check"
    `authenticate_from_token(...)` or `require_active_session(...)` without `await` checks nothing and raises nothing. A line that only guards, without using the result, is where this goes unnoticed; see [Async endpoints](writing-endpoints.md#async) for what finds it.

## Testing {#testing}

`IdentityAwareTestClient` mints tokens for a user and opens a session when the application has a store. `InMemoryAuthSessionStore` is a ready-made store for tests. See [Testing](testing.md).
