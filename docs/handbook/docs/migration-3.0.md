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

## Removed names {#removed-names}

The table has each name that kwik 3.0 removes, with what to use instead. An import of a removed name raises an
`ImportError` that names the replacement, if there is one, and links to this section.

| Name | Use |
|---|---|

[changelog]: https://github.com/dmezzogori/kwik/blob/main/CHANGELOG.md
