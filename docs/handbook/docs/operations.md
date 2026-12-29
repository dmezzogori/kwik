---
title: In production
description: A request id in the log and in the answers, and what else an application needs when it runs for others
---

# In production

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

The log gets a line with the class of the error, the method and the template of the route, and not the path, which may have something in it that is nobody's business. The traceback that the server logs ends with `request id: ...`.

```
2026-12-29 08:53:00.232 | ERROR    | kwik._request_id [_request_id.py:120] | d1700bdb6b7f4f1e8c0c5a3a7e1d2f90 | Unhandled RuntimeError in GET /api/v1/projects/{project_id}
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
- **Your own handler for `Exception`** answers in the place of Kwik’s, as before. It runs outside too: take the id from `request.state.request_id`, not from `current_request_id()`, and add the header and the CORS headers yourself. The line in the log is there in any case.
- **With `KWIK_DEBUG=true`** the answer to an error is the page with the traceback.

If a tracing hook or another middleware settles an id before Kwik does, put it into `scope["state"]["request_id"]`. Kwik takes it from there first, if it is well formed.

### With Sentry {#request-id-sentry}

sentry-sdk 2 makes an event of each line at `ERROR`, so the line above is one more beside the error itself. To have only the error:

```python
import sentry_sdk
from sentry_sdk.integrations.loguru import LoguruIntegration

sentry_sdk.init(dsn=..., integrations=[LoguruIntegration(event_level=None)])
```

Your own lines at `ERROR` are no events any more then either.
