---
title: Cookie sessions
description: Sessions in a cookie for people who are no users of Kwik, on a table of your own
---

# Cookie sessions

Kwik's own login is for the people in `users`, with their roles and permissions. An application often has others who sign in as well, such as the members of a club or the customers of a shop, who are to see their own data and nothing else. `CookieSessions` gives them sessions: you declare a table and write the login, and Kwik makes the token, the cookie and the checks.

For the people in `users` see [Authentication](authentication.md). Their refresh token can be [in a cookie](authentication.md#refresh-cookie) too.

## An example {#example}

```python
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from kwik.auth import CookieSessionColumns, CookieSessions, limited_attempt
from kwik.dependencies import NoUserContext
from kwik.exceptions import NotSignedInError
from kwik.models import Base
from sqlalchemy import ForeignKey
from sqlalchemy.orm import Mapped, mapped_column


class MemberSession(CookieSessionColumns, Base):
    __tablename__ = "member_sessions"

    member_id: Mapped[int] = mapped_column(ForeignKey("members.id"), index=True)


member_sessions = CookieSessions(MemberSession, cookie="__Host-member", idle=timedelta(days=14))

members_router = APIRouter(prefix="/members")


@members_router.post("/login", response_model=MemberProfile)
async def log_in(form: MemberLogin, request: Request, response: Response, context: NoUserContext) -> Member:
    async with limited_attempt(request, username=form.email, purpose="member"):
        member = await check_member(form, context)  # yours: it raises AuthenticationFailedError
    await member_sessions.open(request, response, context.session, member_id=member.id)
    return member


async def current_member(
    row: Annotated[MemberSession, Depends(member_sessions.current)], context: NoUserContext
) -> Member:
    member = await context.session.get(Member, row.member_id)
    if member is None or not member.is_active:
        raise NotSignedInError
    return member


@members_router.get("/me", response_model=MemberProfile)
async def read_me(member: Annotated[Member, Depends(current_member)]) -> Member:
    return member


@members_router.post("/logout")
async def log_out(request: Request, response: Response, context: NoUserContext) -> None:
    await member_sessions.close(request, response, context.session)
```

The table has the columns of `CookieSessionColumns` and yours beside them: whose session it is, and whatever else you want to know, such as an address or the time of a second factor. Make its migration as for every model. `limited_attempt` puts the [login limit](authentication.md#limited-attempt) around the check of the password, if there is one.

## What each part does {#methods}

| | |
|---|---|
| `await open(request, response, session, **columns)` | Opens a session with your columns, sets the cookie and returns the row. If the browser had a session, that one ends, whoever it belongs to. |
| `Depends(member_sessions.current)` | Gives the route the row of the session. Without one that works it raises `NotSignedInError`, a `401`. |
| `await close(request, response, session)` | Ends the session and deletes the cookie. Returns the row that ended, as for your log, or `None`. |
| `await close_all(session, *where, keep=None)` | Ends all sessions that a condition finds, but for the row `keep`, and returns how many. |
| `await delete_ended(session, older_than=...)` | Deletes the rows of sessions that ended longer ago than that, and returns how many. |

- `open`, `close` and `close_all` work in the transaction of the request. A route that fails afterwards has opened no session and ended none.
- The time of the last use is committed before the route begins. So it counts also when the route fails, and a slow route holds up no other request of the same person. `current` therefore commits what it has read. If a dependency before it has begun a transaction already, that one goes on, and the time is written on a second connection. When the pool has none to give, a later request writes it.
- Every further argument of `open` is a column of yours.
- Open and close sessions with a `POST`. At a `GET` Kwik does not look [where a request comes from](authentication.md#other-origins). An identity provider that sends the browser back with a `POST` from its own site is refused: let it come back with a `GET`, check there that your application has begun this login, as with the `state` of OAuth2, and open the session.
- If your route returns a `Response` that it makes itself, give `open` and `close` that one. FastAPI drops the headers of the parameter then.
- Only a hash of the token is in the table: whoever reads the table cannot sign in with it.
- `route_access` lists a route with `current` as one with [a check of yours](writing-endpoints.md#declared-access).
- `current` is for HTTP requests. For a WebSocket it raises a `TypeError`.

## When a session ends {#limits}

| Argument | Ends a session |
|---|---|
| `idle` | that nobody has used for so long |
| `lifetime` | that was opened so long ago, in use or not |

Give one of them, or both: `CookieSessions(..., idle=timedelta(minutes=30), lifetime=timedelta(hours=12))` is for a page where much is at stake. The time of the last use is written when a thirtieth of `idle` has passed since the last time, and not at each request: about once a minute with 30 minutes, and twice a day with 14 days. With `lifetime` alone, `last_seen_at` stays the time of the login.

A new `idle` counts for the sessions that there are, and a new `lifetime` for those that are opened from then on. For a session that is to end sooner than the others, as without "keep me signed in", set `expires_at` on the row that `open` returns.

The browser gets the cookie once, at the login. With `idle` alone it lasts for 400 days, which is the most that Chrome keeps one: whoever comes back every day signs in again after that. Safari is reported to keep it for seven days only where the server of the API has an address in another network than the server of the page, as with a frontend on a CDN. We have not tried this. The same host for both avoids it.

## The cookie {#cookie}

It is `HttpOnly`, `Secure` and `SameSite=Strict`, so no script can read it, and no other site can send it. You choose the name and the path:

- **`__Host-` in front of the name**, with the path `/`, is the better choice. A browser takes such a cookie only from the host itself, so no other host of your domain can plant one.
- **A path of your own**, as in `cookie="member", path="/api/v1/members"`, keeps the cookie away from all other routes. Take it only for a domain whose hosts all run your own code. The path is the one that the browser sees, with the prefix of a proxy or a mounted application.

When a browser sends two cookies of the name, Kwik uses neither, and logs the name once. That happens when another host of the domain has planted one, and also when you change the path and the old cookie is still there: change the name along with the path.

Wherever the cookie counts, Kwik refuses a request that [a page of another origin](authentication.md#other-origins) has caused. A frontend on another host of your domain works once its origin is in [`KWIK_BACKEND_CORS_ORIGINS`](writing-endpoints.md#cors). `KWIK_COOKIE_SECURE=false` is for a development without `https`; it takes `__Host-` off the name, too.

`SameSite=Strict` has an effect that surprises: whoever follows a link from a mail or another site comes without the cookie. A page that then loads its data with JavaScript does not notice, since these requests have it again. A page that the server renders shows somebody who is signed out until the next click.

## The table {#table}

**Each object needs a table of its own.** Two on one table would accept each other's sessions.

A base class of yours with `MappedAsDataclass` does not take `CookieSessionColumns`, which is no dataclass. Declare the five columns in the model itself then: `key`, `created_at`, `last_seen_at`, `expires_at` and `revoked_at`, with the types that `CookieSessionColumns` has.

## A new password {#new-password}

```python
async def end_other_sessions(row: MemberSession, session: AsyncSession) -> int:
    return await member_sessions.close_all(session, MemberSession.member_id == row.member_id, keep=row)
```

Without `keep` the session of the request ends too, as for a member whom somebody locks out. A login that has checked the old password at the same moment can still open a session after this. To rule that out, lock the row of the member in both places, as with `session.get(Member, member_id, with_for_update=True)`, and compare the hash of the password once more in the login before `open`.

## Old rows {#old-rows}

Kwik deletes no row by itself, since the table may be your record of who has signed in. If another table points at the rows, the database refuses to delete those, unless the foreign key says what to do. A [task](database.md#tasks-and-scripts) of yours does:

```python
async def _delete_old_sessions() -> int:
    async with runner.transaction() as session:
        return await member_sessions.delete_ended(session, older_than=timedelta(days=30))
```

## Sessions that you have already {#existing}

If your application has made such sessions itself, nobody has to sign in again. `key` is the SHA-256 of the cookie's value in hexadecimal, so a table with that hash can move into the new one with an `INSERT ... SELECT` in the migration: `created_at`, `last_seen_at` and, with a `lifetime`, `expires_at` need values, and `revoked_at` is `NULL` for a session that goes on. The object then has to have the name and the path of the cookie that the browsers have, and that one must have been set without a `Domain`. If only the name is the same, the browser keeps both cookies after the next login, Kwik uses neither, and nobody gets in. So take a new name if anything else differs, and people sign in once more.

## Tests {#tests}

The test client keeps the cookie, also a `Secure` one, so a test signs in as a browser does:

```python
async def test_logout(client: KwikClient, member: Member) -> None:
    form = {"email": member.email, "password": PASSWORD}
    assert (await client.post("/api/v1/members/login", json=form)).is_success
    assert (await client.post("/api/v1/members/logout")).is_success
    assert (await client.get("/api/v1/members/me")).status_code == HTTPStatus.UNAUTHORIZED
```
