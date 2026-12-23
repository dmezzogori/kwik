import json

from app.crud import crud_books

from .base import ApiTestBase


def test_list_books(db_book, client, admin_context):
    assert crud_books.get(entity_id=db_book.id, context=admin_context) == db_book
    assert client.get("/books").json()


def test_parse_json():
    assert json.loads("[1]") == [1]


def test_make(make_book):
    book = make_book()
    assert book.title == "two"


class TestBooks(ApiTestBase):
    def test_create(self, admin_context):
        assert self.create_book(admin_context).title == "three"
