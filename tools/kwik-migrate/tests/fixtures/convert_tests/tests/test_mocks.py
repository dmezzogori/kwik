import asyncio
from unittest.mock import patch

import pytest
from app.crud import crud_books
from app.models import Book

BOOK = Book(title="four")


@pytest.fixture
def seeded(admin_context):
    async def seed():
        return crud_books.create(obj_in=BOOK, context=admin_context)

    book = asyncio.run(seed())
    return crud_books.get(entity_id=book.id, context=admin_context)


def test_patch_object(admin_context):
    with patch.object(crud_books, "create", return_value=BOOK):
        assert crud_books.create(obj_in=BOOK, context=admin_context) is BOOK


def test_monkeypatch(monkeypatch, admin_context):
    monkeypatch.setattr(crud_books, "create", lambda **_: BOOK)
    assert crud_books.create(obj_in=BOOK, context=admin_context) is BOOK


def test_patch_string():
    with patch("kwik.crud.users.get_password_hash") as hashed:
        assert not hashed.called


def test_getfixturevalue(request, make_book):
    book = request.getfixturevalue("db_book")
    assert make_book().title != book.title
