---
title: In production
description: Four settings and three calls that make an application ready for others to use
---

# In production

Four settings and three calls make an application ready for others to use:

```bash title="environment"
KWIK_REQUEST_ID_HEADER=X-Request-ID
KWIK_EVENT_LOOP_STALL_SECONDS=1
KWIK_REQUEST_MAX_BYTES=10000000
KWIK_API_CACHE_CONTROL=no-store
```

```python title="myapp/main.py"
from kwik import Kwik, api_router
from kwik.api import build_health_router
from kwik.logging import capture_stdlib

import myapp.models  # noqa: F401 - with the classes for the tables of Kwik, too
from myapp.settings import settings

capture_stdlib()

api_router.include_router(build_health_router())

kwik_app = Kwik(settings=settings, api_router=api_router)
```

`myapp/models.py` has the [models of your application](own-models.md), those for users, roles and permissions among them.

```python title="myapp/wait.py"
import asyncio

from kwik.database import wait_for_database

from myapp.settings import settings

asyncio.run(wait_for_database(settings))
```

```bash title="start"
python -m myapp.wait && alembic upgrade head && exec kwik myapp.main:kwik_app
```

| You get | From |
|---|---|
| An error that a user reports can be [found in the log](#request-id) | `KWIK_REQUEST_ID_HEADER` |
| The lines of the server and of libraries are in [the same log](#one-log) | `capture_stdlib` |
| Docker and the proxy know [how the application is](#health) | `build_health_router` |
| The migrations [wait for the database](#waiting) | `wait_for_database` |
| The log says [which line blocks](#blocked-loop) all other requests | `KWIK_EVENT_LOOP_STALL_SECONDS` |
| Nobody [fills the memory](#max-body-size) with one request | `KWIK_REQUEST_MAX_BYTES` |
| No browser [keeps an answer](#cache-control) for the next person | `KWIK_API_CACHE_CONTROL` |

Each part works without the others, and none is there until you ask for it. `off` as the value of one of the four settings is the same as leaving it out.

In front of the application stands [a proxy](proxy.md), and `KWIK_APP_ENV=production` with a `KWIK_SECRET_KEY` of your own turns off what is for development.

## A request id {#request-id}

A user reports an error, and you have to find it in the log. With

```bash
KWIK_REQUEST_ID_HEADER=X-Request-ID
```

each request has an id. It is in the header of that name of every answer, and in each line that the request writes into the log of Kwik:

```
2026-12-29 08:53:00.231 | INFO     | myapp.exports [exports.py:42] | d1700bdb6b7f4f1e8c0c5a3a7e1d2f90 | Export of 3 projects
```

When nobody catches an error, the client gets the id in the body too, so that a frontend can show it:

```json
{"detail": "Internal Server Error", "request_id": "d1700bdb6b7f4f1e8c0c5a3a7e1d2f90"}
```

Without the setting this answer is the text `Internal Server Error`, without CORS headers, so a page of [another origin](writing-endpoints.md#cors) cannot even read that it was an error. With it the answer has them, and the header with the id is exposed to the page without another setting.

The log gets a line with the class of the error, the method and the template of the route, and not the path, which may have something in it that is nobody's business. The traceback that the server logs ends with `request id: ...`. When the error only says that the client has left, the line is at `INFO`.

```
2026-12-29 08:53:00.232 | ERROR    | kwik._request_id [_request_id.py:133] | d1700bdb6b7f4f1e8c0c5a3a7e1d2f90 | Unhandled RuntimeError in GET /api/v1/projects/{project_id}
```

If the proxy or the client sends the header, Kwik takes that id, so that the log of the proxy has the same one. It has to be 1 to 128 letters, digits and `-_.`; in the place of another one there is a new id. Anybody can choose the id of their requests. So use it to find lines, and not to decide anything.

| In your code | |
|---|---|
| `request.state.request_id` | The id, wherever there is a request |
| `kwik.logging.current_request_id()` | The same where there is none, as in a function that writes an audit row. None outside a request |
| `kwik.logging.bind_request_id(value)` | A context manager for work outside a request |
| `kwik.logging.RequestIdFilter` | For a handler of the standard library, whose format can have `%(request_id)s` then |

A handler that you add to loguru finds the id in `extra["request_id"]`. A format that you give to `configure_logging` can name it, as `{extra[request_id]}`; outside a request it is `-` there.

### In a task {#request-id-in-a-task}

A worker of tasks is another process. Send the id along, and bind it there:

```python
from kwik.logging import bind_request_id, current_request_id, logger


async def export_projects(user_id: int, request_id: str | None) -> None:
    with bind_request_id(request_id):
        logger.info("Export of the projects of {}", user_id)  # with the id of the request that asked for it


@projects_router.post("/export", status_code=202)
async def start_export(context: UserContext) -> None:
    await task_queue.send(export_projects, context.user.id, current_request_id())
```

Without an id, as in a task that a timetable starts, `bind_request_id()` makes one. What a request starts with `asyncio.create_task` has its id already, and keeps it when the request is over.

### What has no id {#without-request-id}

- **A middleware that you add yourself** runs around the ids. Its lines have none, and it finds the id in `request.state` when `call_next` has returned. An error in it still gets the JSON above, with a new id if there was none.
- **Your own handler for `Exception`** answers in the place of Kwik’s, as before. It runs outside too: take the id from `getattr(request.state, "request_id", None)`, not from `current_request_id()`, and add the header and the CORS headers yourself. The line in the log is there, unless a middleware of yours has failed before the request got an id.
- **With `KWIK_DEBUG=true`** the answer to an error is the page with the traceback.
- **The answer to a preflight**, the `OPTIONS` request that a browser sends before a request to [another origin](writing-endpoints.md#cors), has no id, nor has its line in the access log.

If a tracing hook or another middleware settles an id before Kwik does, put it into `scope["state"]["request_id"]`. Kwik takes it from there first, if it is well formed.

### With Sentry {#request-id-sentry}

sentry-sdk 2 makes an event of each line at `ERROR`, so the line above is one more beside the error itself. To have only the error:

```python
import sentry_sdk
from sentry_sdk.integrations.loguru import LoguruIntegration

sentry_sdk.init(dsn=..., integrations=[LoguruIntegration(event_level=None)])
```

Your own lines at `ERROR` are no events any more then either.

## One log {#one-log}

Kwik logs with [loguru](writing-endpoints.md#logging). The server and most libraries log with `logging` of the standard library, so an application has two logs with two formats. One call makes one of them:

```python
# myapp/main.py
from kwik.logging import capture_stdlib

capture_stdlib()

kwik_app = Kwik(settings=settings, api_router=api_router)
```

What the standard library gets then goes through the log of Kwik, with its format, its level and the [request id](#request-id):

```
2026-12-29 09:12:44.120 | INFO     | stripe [http_client.py:204] | d1700bdb6b7f4f1e8c0c5a3a7e1d2f90 | Request to /v1/refunds
2026-12-29 09:12:44.391 | INFO     | uvicorn.access [httptools_impl.py:493] | d1700bdb6b7f4f1e8c0c5a3a7e1d2f90 | 10.0.0.7:51514 - "POST /api/v1/refunds HTTP/1.1" 200
```

Without a level it takes what the handler of Kwik takes; `capture_stdlib(level="WARNING")` takes less. A library that is too talkative gets a level of its own, as always: `logging.getLogger("httpx").setLevel("WARNING")`. The handlers that you have on the root logger stay. The root logger lets through what Kwik takes, `INFO` and above unless you say otherwise, where it was `WARNING`. So httpx, for one, logs each request that you send, with its whole address. If you configure `logging` yourself, do it before the call.

If you have added a sink to loguru that sends lines away, keep the library that it sends with from logging, as with `logging.getLogger("httpx").setLevel("WARNING")`. Otherwise each line that goes out makes a new one for the same sink.

The servers keep nothing for themselves: neither uvicorn nor the workers of gunicorn. The master of gunicorn logs what it does with its workers in its own format, except with `--preload`, where it has imported the application. So does the process that watches the files in development.

**The access log.** Gunicorn has none unless it is asked for one, and with `capture_stdlib` there is one, also where uvicorn was started with `--no-access-log`. A filter leaves out what you do not want, here the health checks:

```python
import logging

logging.getLogger("uvicorn.access").addFilter(lambda record: "/health" not in record.getMessage())
```

With `lambda record: False` there is no access log.

### The other direction {#forward-to-stdlib}

If the handlers of your application are in `logging`, as those of an error tracker or of telemetry, let the lines of Kwik go there:

```python
from kwik.logging import forward_to_stdlib

forward_to_stdlib()
```

Each line goes to the logger with the name of its module, as `kwik.exceptions.handler` or `myapp.projects`, and the level of that logger decides. Kwik writes nothing by itself any more: without a handler of yours nothing below a warning is shown. For the request id in your format, add `kwik.logging.RequestIdFilter()` to the handler.

Take this direction in a worker of Celery too, which puts its own handlers in the place of all others when it starts.

The two directions exclude each other: the second call raises `RuntimeError`.

With sentry-sdk 2, which watches both logs, a line at `ERROR` that goes through both is two events. [Switch off](#request-id-sentry) those of one integration.

## Health and readiness {#health}

Whatever runs your application asks it from time to time how it is. One router answers:

```python
from redis.asyncio import Redis

from kwik.api import build_health_router

redis = Redis(host="redis")

api_router.include_router(build_health_router(version="2.4.1", checks={"redis": redis.ping}))
```

| Route | Asks | Answers | For |
|---|---|---|---|
| `GET /api/v1/health` | Nobody | `200` as long as the process answers: `{"status": "ok", "version": "2.4.1"}` | A restart, as the health check of Docker or the liveness probe of Kubernetes |
| `GET /api/v1/ready` | The database, and each of your `checks` | `200`, or `503` when one of them fails | A proxy or Kubernetes, which send the requests to another server meanwhile |

Do not restart by `/ready`: a new process does not bring the database back. Both routes answer everybody, and `HEAD` too. The answers have `Cache-Control: no-store`.

```json
{"status": "failed", "checks": {"database": "failed", "redis": "ok"}}
```

Why a check has failed is in the log and not in the answer. There is one line when it begins to fail and one when it is good again, however often somebody asks.

A check is a function without arguments whose result is awaited. It fails when it raises; what it returns does not count. All checks run at the same time, each with 2 seconds, or the `timeout` that you give. The answer comes within this time, also when the database hangs.

**When all connections of the [pool](database.md#database-connection-pool) are in use**, the database counts as ready for 30 seconds after its last answer. A busy moment does not take your only server out of its proxy. After that the check waits for a connection like every request, and fails if it gets none.

In Docker Compose, with a health check that needs neither `curl` nor `wget` in the image:

```yaml
services:
  app:
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8080/api/v1/health', timeout=2)"]
      interval: 10s
      timeout: 3s
      retries: 3
```

Where you include the router decides the path. For `/health` without the prefix, include it into the application itself: `kwik_app.app.include_router(build_health_router())`.

## Waiting for the database {#waiting}

When all containers start at the same time, PostgreSQL is not up yet when the migrations begin. The script `myapp/wait.py` at the top of this page waits for it.

`wait_for_database` returns when the database answers. After 60 seconds, or the `timeout` that you give, it raises `TimeoutError` with the last reason. The log has one line for each reason, and not for each attempt:

```
2026-12-29 08:12:01.402 | WARNING  | kwik.database [database.py:376] | Waiting for the database postgresql://db:5432/myapp: OperationalError: connection failed: connection to server at "172.18.0.2", port 5432 failed: Connection refused Is the server running on that host and accepting TCP/IP connections?
2026-12-29 08:12:04.417 | INFO     | kwik.database [database.py:389] | The database postgresql://db:5432/myapp answers after 3.0 seconds
```

A wrong password, or a database that does not exist, looks like a server that is not up yet, and is tried again until the time is up. Look at the line: it has what PostgreSQL says.

## Two limits {#limits}

### The body of a request {#max-body-size}

```bash
KWIK_REQUEST_MAX_BYTES=10000000
```

A request with a larger body is answered with `413 Content Too Large`, and Kwik reads no more of it than that. A client that sends on without reading the answer, as `urllib` of Python does, may see a closed connection instead. Without the setting there is no limit but that of your proxy.

A route or a router may take more than the application, or less:

```python
from kwik.routers import AuthenticatedRouter

imports_router = AuthenticatedRouter(prefix="/imports", max_body_size=200_000_000)


@projects_router.post("/{project_id}/note", max_body_size=20_000)
async def add_note(project_id: int, note: Note, context: UserContext) -> None: ...
```

- The limit counts the whole body, so a form with files needs a little more than the files have. [`store_file`](files.md) has a limit of its own for each file, `KWIK_UPLOADS_MAX_BYTES`, 100 MiB unless you change it: a limit for all requests that is lower than that comes first, so give the routes that take files a `max_body_size`.
- A route that does not read its body has run when the `413` goes out, and what it has written is committed.
- A route that begins its answer before it has the whole body, as a stream may do, cannot take the answer back when the body gets too large. The answer is cut then, and the log has a warning. A client that says the length of its body gets the `413` here too.
- The messages of a WebSocket are not limited by it. The server does that, uvicorn at 16 MiB.

### Who keeps an answer {#cache-control}

```bash
KWIK_API_CACHE_CONTROL=no-store
```

Each answer below `KWIK_API_V1_STR` has this `Cache-Control` then, unless the route sets one itself. So no browser keeps data of somebody who has signed out, and shows it after a click on the back button. Files that you serve beside the API are not touched.

## A blocked event loop {#blocked-loop}

While something [blocks the event loop](writing-endpoints.md#async), every other request of the worker waits. The request that does it answers as always, so nobody sees who it was. With

```bash
KWIK_EVENT_LOOP_STALL_SECONDS=1
```

Kwik says so when the loop has not answered for that long, while it is still blocked:

```
2026-12-29 10:02:17.554 | WARNING  | kwik._loop_watch [_loop_watch.py:304] | d1700bdb6b7f4f1e8c0c5a3a7e1d2f90 | The event loop has been blocked for more than 1.0 s at myapp.reports.build:42, and everything else in this process waits. Give the call to kwik.concurrency.run_blocking. See https://davide.mezzogori.com/kwik/operations/#blocked-loop
```

A block that is a quarter of a second longer than the setting is seen for certain, and a shorter one often. The line is the innermost one of your own code: of the packages in which your endpoints are, and if none of them is running, the innermost one that is not of Python, Kwik or the server. There is one warning for each time that the loop is blocked, however long it takes, and it has the [request id](#request-id).

**When the text says that no other thread could run**, a thread does not help, and so `run_blocking` does not either. Something kept the lock of the interpreter all the time, as a slow regular expression does, on the loop or in a thread. It belongs in another process or in a task queue. The warning comes when the lock is free again, and has a line only if the code was on the loop. A container that gets no processor time looks the same.

**When the text says that no single call blocks the loop**, there is no line to correct. The worker has more to do than it can: many requests at once, each of which takes a little time. More workers help. This warning comes at most once a minute.

It costs a task and a thread in each worker, which look about four times a second.

For a worker of tasks, or for metrics, the same is a context manager:

```python
from kwik.concurrency import watch_loop

async with watch_loop(stall_seconds=1, packages={"myapp"}, on_lag=loop_lag.observe):
    await work()
```

`on_lag` is a plain function that gets four times a second how many seconds the loop was late, here a histogram of Prometheus.
