# Files

Kwik stores the files that clients upload in a directory, and gives you a name for each, which belongs in a row of your own. By that name you serve the file and delete it. The functions are in `kwik.utils`.

| Setting | Default | Meaning |
|---|---|---|
| `KWIK_UPLOADS_DIR` | `./uploads` | The directory. In a container it belongs on a volume. |
| `KWIK_UPLOADS_MAX_BYTES` | 104857600 | The largest file, 100 MiB. A larger one is answered with `413`. `0` accepts any size. |

The functions read the two from the settings that you gave to [`use_settings`](writing-endpoints.md#use-settings), and in a request from those of the application that serves it. Other settings that you give to a function as `settings=` win, and the object that `use_settings` has returned counts as no argument. In a test, `with using(settings=Settings(UPLOADS_DIR=str(tmp_path))):` keeps the files out of your directory.

Without `use_settings` they read them from the environment, also in an application whose `Kwik` got other settings. Give each function `settings=` then. In a test, `monkeypatch.setenv("KWIK_UPLOADS_DIR", str(tmp_path))` does what `using` does above.

## From the upload to the deletion {#files}

A manual of this example is a row with a `title` and a `path`:

```python
from fastapi import UploadFile
from fastapi.responses import FileResponse

from kwik.dependencies import UserContext
from kwik.routers import AuthenticatedRouter
from kwik.utils import delete_file, file_response, store_file

from myapp.crud import crud_manuals
from myapp.models import Manual
from myapp.schemas import ManualProfile

manuals_router = AuthenticatedRouter(prefix="/manuals")


@manuals_router.post("/", response_model=ManualProfile)
async def upload_manual(file: UploadFile, context: UserContext) -> Manual:
    path, _size = await store_file(in_file=file, path="manuals", session=context.session)
    return await crud_manuals.create_from_values(values={"title": file.filename, "path": path}, context=context)


@manuals_router.get("/{manual_id}/file")
async def download_manual(manual_id: int, context: UserContext) -> FileResponse:
    manual = await crud_manuals.get_if_exist(entity_id=manual_id, context=context)
    return await file_response(manual.path, filename=manual.title)


@manuals_router.delete("/{manual_id}", response_model=ManualProfile)
async def delete_manual(manual_id: int, context: UserContext) -> Manual:
    manual = await crud_manuals.delete(entity_id=manual_id, context=context)
    await delete_file(manual.path, session=context.session)
    return manual
```

Who may read which manual is for your routes to say. The functions know names and no users.

## The file and its row {#transaction}

With the `session` a file goes the way of its row:

- `store_file(..., session=session)` removes the file again when the transaction is rolled back, as after an error later in the request.
- `delete_file(..., session=session)` deletes the file when the transaction has committed. When it is rolled back, the row is still there, and so is the file.

When nobody can know whether the commit took effect, because it was cancelled or the connection was lost, both leave the file, and the log has a warning with its name. This is [`after_rollback`](database.md#after-rollback) and [`after_commit`](database.md#after-commit) at work, which you can use for other things.

Without a session, `store_file` leaves the file where it is, and `delete_file` deletes it at once.

A process that is killed between the two steps leaves a file without a row. If that matters, let a script look from time to time for files that are older than a day and that no row names.

## What the client gets {#download}

`file_response` sends the file as a download with the name that you give. Of a name with slashes the last part counts. The browser is told to look for no other type in the content, and to keep no copy: after signing out nobody finds the file in its cache. For pictures that are shown again and again, set another header on the response, as `response.headers["Cache-Control"] = "private, max-age=3600"`.

The type is that of the `filename`, or the `media_type` that you give, which may be what the uploader said.

`inline=True` lets the browser show the file in place of saving it. That holds for the kinds that browsers show without running a script of the file: PDF, plain text, the images AVIF, GIF, JPEG, PNG and WebP, sound as AAC, FLAC, MP3, MP4, Ogg, WAV and WebM, and video as MP4, Ogg, QuickTime and WebM. Everything else is a download all the same, HTML and SVG above all.

A file that is missing is a `404`, and a warning in the log with its name.

## Names {#names}

A name is relative to the directory, as `manuals/5f0c…`, and has no extension: it is random, so nobody can guess it. A name that leads out of the directory is answered with `400`, whether by `..`, as an absolute path, or by a link. Links inside of the directory are followed.

`find_file(name)` returns the path, for code that reads the file itself. It raises `StoredFileNotFoundError` when there is none.

A file that your application makes itself, such as a report, can be in the same directory. Write it under a name of your own in a thread, and register what removes it with `after_rollback`.
