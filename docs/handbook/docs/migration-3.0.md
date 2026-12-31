---
title: Migrating to kwik 3.0
---

# Migrating to kwik 3.0

This page is about what an application changes to move from kwik 2.9 to 3.0.

## Before you begin

Start from kwik 2.9, with the tests of your application passing. An application on an earlier version goes there first:
the [changelog][changelog] has the steps.

## Python 3.14

kwik 3.0 needs Python 3.14 or later. Move your application to Python 3.14 first, while it is still on kwik 2.9, whose
test suite passes there, and to kwik 3.0 afterwards. If your lock file is from the time of Python 3.12, update it before
that: some of its packages may have no wheel for 3.14.

The lowest versions of some packages rose with Python 3.14: `pydantic` 2.12, `greenlet` 3.2.3, `psycopg` 3.2.10, and,
for the extra `testing`, `pytest` 8.4.2.

Your own code can keep `from __future__ import annotations`.

Code that reads the annotations of kwik may need a change. Some of them name what kwik imports for type checkers only,
and for a function of kwik that has such a name:

- `inspect.signature` and `typing.get_type_hints` raise a `NameError`. `annotationlib.get_annotations(function,
  format=Format.FORWARDREF)` reads the annotations, with `Format` from `annotationlib`.
- On Python 3.14.0, `mock` with `autospec=True` on something of kwik fails for the same reason. It works on 3.14.4, so
  use the newest 3.14.

## Parts of kwik that you replace {#parts}

An application whose users follow another rule set the class of `crud_users`. In 3.0 it gives kwik an instance of its
class, and setting `crud_users.__class__` is a `TypeError` that has the line to write:

```python
# kwik 2.9
crud_users.__class__ = AppUsers

# kwik 3.0
from kwik.crud import use_crud_users

crud_users = use_crud_users(AppUsers())
```

`use_crud_roles`, `use_crud_permissions` and `use_crud_api_keys` do the same for the other three. What the call returns
and `kwik.crud.crud_users` are one object, which hands on to yours, so your imports of `crud_users` can stay.

- **Where the call belongs.** Write it beside your models. It counts for the whole process, is made once, and has to run
  before anything uses `crud_users`: a later call is a `RuntimeError` that names the file and the line of the first use.
  An import of `crud_users`, or `isinstance`, is no use of it, and neither is that pytest collects a test module which
  imports it.
- **The class to derive from** is `CRUDUsers`, `CRUDRoles`, `CRUDPermissions` or `CRUDApiKeys`, all in `kwik.crud`.
  `class AppUsers(type(crud_users))` is a `TypeError`, since `type(crud_users)` is now the class of the object that
  hands on. Where you read or patch a method of `type(crud_users)`, write `CRUDUsers` for kwik's own class, or
  `crud_users.__class__` for the one in use.
- **An `__init__` of your class runs now**, as for every instance. It did not when only the class was set.
- **Tests** that set the class for a while use `kwik.testing.using`:

    ```python
    from kwik.testing import using


    async def test_a_login_with_another_rule(client):
        with using(crud_users=StrictUsers()):
            response = await client.post("/api/v1/login/access-token", data=credentials)
    ```

    Setting an attribute, as `monkeypatch.setattr(crud_users, "get", ...)`, works as before outside of such a block. In
    one, [patch the object that you give][using].

    `mock.patch("app.routes.crud_users", spec=True)` makes a mock whose methods cannot be awaited, since `mock` looks at
    `type(crud_users)`. Write `spec=CRUDUsers`, or `spec=crud_users.__class__` for the methods of your own class too.

## Removed names {#removed-names}

The table has each name that kwik 3.0 removes, with what to use instead. An import of a removed name raises an
`ImportError` that names the replacement, if there is one, and links to this section.

| Name | Use |
|---|---|
| `kwik.crud.api_keys._CRUDApiKeys` | `kwik.crud.CRUDApiKeys` |
| `kwik.crud.permissions.CRUDPermission` | `kwik.crud.CRUDPermissions` |
| `kwik.crud.roles.CRUDRole` | `kwik.crud.CRUDRoles` |
| `kwik.crud.users._CRUDUsers` | `kwik.crud.CRUDUsers` |

The methods of these classes are the same.

[using]: autocrud.md#replacing-in-tests
[changelog]: https://github.com/dmezzogori/kwik/blob/main/CHANGELOG.md
