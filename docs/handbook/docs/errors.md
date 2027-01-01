# Errors

An error that your code raises becomes the answer to the request. This page is about errors of your own, about the codes by which a client tells them apart, and about the places where an error is not answered over HTTP. Which errors Kwik has, and what it does with those of the database, is on the page about [endpoints](writing-endpoints.md#exceptions).

## An error of your own {#own-errors}

Derive a class from `KwikError` and say in it what the client gets:

```python
from kwik.exceptions import KwikError


class OrderClosedError(KwikError):
    status_code = 409
    detail = "The order is closed"
    code = "order_closed"


class StockTooLowError(KwikError):
    status_code = 409
    detail = "Not enough in stock"
    code = "stock_too_low"
```

A raise needs nothing more, and can say something else:

```python
raise OrderClosedError
raise OrderClosedError("The order is closed since May")  # another text
raise OrderClosedError({"closed_on": "2027-05-01"})  # a value instead of a text
raise OrderClosedError(code="order_paid")
```

One argument is the detail. Two are the status and the detail, as in `KwikError(409, "The order is closed")`, for an error that needs no class. `headers`, a dictionary, can be in the class or at the raise too. A class without a status raises `TypeError` where it is raised.

Derive from an error of Kwik to change what it says. `class OrderNotFoundError(EntityNotFoundError)` with a `detail` of its own is a `404` as well, and an `except EntityNotFoundError` catches it.

## A code for the client {#codes}

A client that has to react to one error and not to another cannot go by the status, which many share, nor by the text, which you may want to change. With this setting the answer has the code of the error beside its detail:

```shell
KWIK_ERROR_CODES=on
```

```json
{"detail": "The order is closed", "code": "order_closed"}
```

Without the setting the answers have no codes. An error without a code, or with one that is no text, as an `Enum`, has only the detail; a `StrEnum` is a text. So has the `422` of FastAPI for a request that does not match its schema, and an `HTTPException`: raise errors of Kwik or your own.

The errors of Kwik have the name of their class as the code:

| Code | Error | Status |
|---|---|---|
| `access_denied` | `AccessDeniedError` | 403 |
| `auth_sessions_not_configured` | `AuthSessionsNotConfiguredError` | 501 |
| `authentication_failed` | `AuthenticationFailedError`, whatever the reason | 401 |
| `bad_request` | `BadRequestError` | 400 |
| `duplicated_entity` | `DuplicatedEntityError` | 409 |
| `entity_not_found` | `EntityNotFoundError` | 404 |
| `file_too_large` | `FileTooLargeError` | 413 |
| `inactive_user` | `InactiveUserError` | 400 |
| `invalid_bearer_token` | `InvalidBearerTokenError` and `SessionRevokedError` | 401 |
| `last_login` | `LastLoginError` | 409 |
| `missing_bearer_token` | `MissingBearerTokenError` | 401 |
| `no_administrator_left` | `NoAdministratorLeftError` | 409 |
| `not_signed_in` | `NotSignedInError` | 401 |
| `other_origin` | `OtherOriginError` | 403 |
| `password_already_set` | `PasswordAlreadySetError` | 409 |
| `password_too_long` | `PasswordTooLongError` | 422 |
| `refresh_token_reused` | `RefreshTokenReusedError` | 401 |
| `stored_file_not_found` | `StoredFileNotFoundError` | 404 |
| `token_validation` | `TokenValidationError` | 400 |
| `too_many_requests` | `TooManyRequestsError` | 429 |
| `user_not_found` | `UserNotFoundError` | 404 |

The [errors of the database](writing-endpoints.md#database-errors) that Kwik answers have one too: `server_busy` when there is no connection, `conflict` for a violated foreign key, and `data_changed` for a row that is gone.

## In the OpenAPI document {#responses}

`error_responses` tells the document, and whoever generates a client from it, which errors a route raises:

```python
from kwik.exceptions import AccessDeniedError, error_responses

orders_router = AuthenticatedRouter(prefix="/orders", responses=error_responses(AccessDeniedError))


@orders_router.post("/{order_id}/lines", responses=error_responses(OrderClosedError, StockTooLowError))
async def add_line(order_id: int, line_in: LineDefinition, context: UserContext) -> LineProfile: ...
```

Errors with one status share an entry, with an example for each. When a router and its route have the same status, the entry of the route counts. The schema is `kwik.schemas.ErrorResponse`, with the detail and the code. The classes have to say their status and their detail themselves: what only an `__init__` knows raises a `TypeError`.

- Two errors with one status and one code share an example too, that of the second.
- An error with the status `422` takes the place of the entry that FastAPI has for a request that does not match its schema.
- If your application has a schema `ErrorResponse` of its own, FastAPI gives both a long name, with the module in it, and a generated client sees another name for yours.

## Where no response is sent {#answer-for}

A WebSocket that is open, a task and another protocol have no HTTP response. `answer_for` says what Kwik would answer an error with, so that you can say the same in another form:

```python
from fastapi import WebSocket, status

from kwik.exceptions import answer_for


async def close_with(websocket: WebSocket, error: Exception) -> None:
    answer = answer_for(error)
    if answer is None:
        raise error
    reason = answer.code or f"error {answer.status_code}"
    await websocket.close(code=status.WS_1008_POLICY_VIOLATION, reason=reason)
```

The reason of a WebSocket has at most 123 bytes, which a detail may exceed.

An `ErrorAnswer` has the `status_code`, the `detail`, the `code` and the `headers`. It is None for an error that nobody answers, and those belong in the log. `answer_for` writes no log.

It can differ from what your application answers over HTTP in three ways:

- A plain `ValueError` is None here. Over HTTP it is a `400` until kwik 3.
- A handler that you have registered, for `KwikError` or `SQLAlchemyError` for example, is not asked.
- The code is there without the setting too.
