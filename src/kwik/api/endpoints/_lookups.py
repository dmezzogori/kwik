"""How the endpoints look up a role, a permission or a user that a request names, and that the answer is not about."""

from kwik.crud import crud_permissions, crud_roles, crud_users

__all__ = ["options_to_look_up"]


def options_to_look_up() -> tuple[()] | None:
    """
    Return the ``options`` for such a lookup: the columns alone, if the application has replaced no method of kwik.

    kwik reads nothing else of these rows. A method of the application may: one that finds the row, or one that a route
    or the privilege escalation guard gives it. Without what the `select_options` load it could fail, or let something
    pass without an error, so then they count. Which method reads what, kwik does not know. So it asks about all of them
    and of all three classes, since the options of one class can load into the rows of another. It does not ask about
    what is no method of these, as a handler of a flush or a property of the model, which finds the row without them.
    """
    # A mock answers with another mock, which is true and says nothing.
    is_plain = all(crud._is_kwiks_own() is True for crud in (crud_users, crud_roles, crud_permissions))  # noqa: SLF001
    return () if is_plain else None
