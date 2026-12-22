"""Tests for the manifest loader."""

from pathlib import Path

import pytest
from kwik_migrate.convert.manifest import Manifest

from tests.conftest import write

from .conftest import symbol_row

PACKAGED_ALIAS = "kwik.crud.crud_users"


def test_manifest_aliases_instances_params() -> None:
    """Names are found by every alias; instances, added parameters, session methods and blocking names are read."""
    m = Manifest.load()
    assert m.is_coroutine("kwik.crud.crud_users.has_permissions")
    assert m.class_of_instance("kwik.crud.users.crud_users") == "kwik.crud.users._CRUDUsers"
    assert m.added_params("kwik.crud.users._CRUDUsers.has_permissions") == ("context",)
    assert m.symbols["kwik.crud.users._CRUDUsers.has_permissions"].optional_params == ()
    assert m.symbols["kwik.Kwik"].optional_params == m.added_params("kwik.Kwik") == ("auth_session_store_factory",)
    assert m.session_methods[("AsyncSession", "execute")].awaitable
    assert m.session_methods[("AsyncSession", "begin_nested")].context_manager
    assert m.is_blocking("kwik.security.get_password_hash")


def test_symbols_keep_every_column_and_unknown_names_are_nothing() -> None:
    """A row is one object under its name and aliases; a name the table does not hold has no property."""
    m = Manifest.load()
    symbol = m.symbols["kwik.crud.crud_users"]
    assert symbol is m.symbols["kwik.crud.users.crud_users"]
    assert (symbol.kind, symbol.name) == ("instance", "kwik.crud.users.crud_users")
    removed = m.symbols["kwik.testing.fixtures.worker_client.WorkerClient"]
    assert (removed.fate, removed.replacement) == ("removed", "")
    assert removed.note
    assert "revoke_user" in m.protocols["kwik.auth.store.AuthSessionStore"]
    assert not m.is_coroutine("app.unknown")
    assert not m.is_blocking("app.unknown")
    assert m.class_of_instance("kwik.crud.users._CRUDUsers") is None
    assert m.added_params("app.unknown") == ()


@pytest.mark.parametrize(
    ("name", "use", "value_type"),
    [
        ("user_factory", "await_call", "kwik.models.user.User"),
        ("role_factory", "await_call", "kwik.models.user.Role"),
        ("permission_factory", "await_call", "kwik.models.user.Permission"),
        ("sibling_session", "async_with", "kwik.database.KwikAsyncSession"),
        ("session", "value", "kwik.database.KwikAsyncSession"),
        ("admin_context", "value", "kwik.crud.context.Context"),
    ],
)
def test_fixture_use_and_value_type_come_from_the_type(name: str, use: str, value_type: str) -> None:
    """A factory is awaited when called, a context manager is entered with ``async with``, the rest are values."""
    fixture = Manifest.load().fixtures[name]
    assert (fixture.use, fixture.value_type) == (use, value_type)


def test_fixtures_keep_scope_and_asyncness() -> None:
    """A fixture row gives its scope, whether it is async and its fate."""
    session = Manifest.load().fixtures["session"]
    assert (session.scope, session.is_async, session.fate) == ("function", True, "retyped")


def test_overlay_rows_merge_and_conflicts_raise(tmp_path: Path) -> None:
    """A new ``[[symbol]]`` row is visible, under its aliases too; a name the table has raises."""
    overlay = write(tmp_path / "extra.toml", symbol_row("app.lib.fetch", aliases=["app.fetch"]))
    module = write(tmp_path / "module.toml", symbol_row("app.lib", kind="module", fate="unchanged"))
    merged = Manifest.load(overlays=[overlay, module])
    assert merged.is_coroutine("app.fetch")
    assert merged.symbols["app.lib"].kind == "module"
    assert merged.is_coroutine("app.lib.fetch")
    duplicate = write(tmp_path / "duplicate.toml", symbol_row("kwik.security.get_password_hash"))
    with pytest.raises(ValueError, match=r"kwik\.security\.get_password_hash"):
        Manifest.load(overlays=[duplicate])


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (symbol_row("app.f", kind="procedure"), r"app\.f.*unknown kind 'procedure'"),
        (symbol_row("app.f", fate="gone"), r"app\.f.*unknown fate 'gone'"),
        (symbol_row("app.f", blocking=None), r"app\.f.*missing key.*blocking"),
        (symbol_row("app.f", optional_params="x"), r"app\.f.*optional_params"),
        (symbol_row("app.f", added_params=["y"], optional_params=["x"]), r"app\.f.*unknown added parameter 'x'"),
        (symbol_row("app.f", block=True), r"app\.f.*unknown key.*block"),
        (symbol_row("app.f", aliases="app.g"), r"app\.f.*aliases"),
        (symbol_row("app.f", context_manager="yes"), r"app\.f.*context_manager"),
        (symbol_row("app.f") + symbol_row("app.f"), r"app\.f.*duplicate"),
        (symbol_row("app.f", aliases=["app.f"]), r"app\.f.*duplicate"),
        (symbol_row("app.f", aliases=[PACKAGED_ALIAS]), r"app\.f.*duplicate name 'kwik\.crud\.crud_users'"),
        (symbol_row(PACKAGED_ALIAS), r"duplicate name 'kwik\.crud\.crud_users'"),
        ("[[protocol]]\nname = 'app.P'\nmethods = []\n", r"only \[\[symbol\]\]"),
        ("[symbol]\nname = 'app.f'\n", r"symbol"),
        ("[[symbol]\n", r"rows\.toml"),
    ],
)
def test_invalid_overlay_rows_name_the_row(tmp_path: Path, text: str, message: str) -> None:
    """A row that does not fit the schema, or repeats a name, is a ValueError naming it."""
    overlay = write(tmp_path / "rows.toml", text)
    with pytest.raises(ValueError, match=message):
        Manifest.load(overlays=[overlay])


def test_names_repeated_between_overlays_raise(tmp_path: Path) -> None:
    """Two overlay files cannot give the same name."""
    first = write(tmp_path / "first.toml", symbol_row("app.f"))
    second = write(tmp_path / "second.toml", symbol_row("app.g", aliases=["app.f"]))
    with pytest.raises(ValueError, match=r"second\.toml.*duplicate name 'app\.f'"):
        Manifest.load(overlays=[first, second])


def test_missing_overlay_file_raises_value_error(tmp_path: Path) -> None:
    """A file that cannot be read is reported like any other manifest error."""
    with pytest.raises(ValueError, match=r"nope\.toml"):
        Manifest.load(overlays=[tmp_path / "nope.toml"])


def _fixture_row(value_type: str, scope: str = "function") -> str:
    return (
        f"[[fixture]]\nname = 'thing'\nscope = '{scope}'\nasync = false\ntype = '{value_type}'\n"
        "fate = 'new'\nnote = ''\n"
    )


SESSION_ROW = (
    "[[asyncsession]]\nowner = 'AsyncSession'\nmethod = 'add'\nawaitable = false\ncontext_manager = false\n"
    "hand = false\n"
)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (_fixture_row("not a type"), r"thing.*type"),
        (_fixture_row("f()"), r"thing.*type"),
        (_fixture_row("collections.abc.Callable[int]"), r"thing.*type"),
        (_fixture_row("int", scope="forever"), r"thing.*unknown scope"),
        (_fixture_row("int") * 2, r"thing.*duplicate"),
        (SESSION_ROW * 2, r"AsyncSession\.add.*duplicate"),
        ("[[protocol]]\nname = 'app.P'\n", r"app\.P.*missing key.*methods"),
        ("[[surprise]]\nname = 'app.P'\n", r"surprise"),
    ],
)
def test_invalid_table_rows_name_the_row(tmp_path: Path, text: str, message: str) -> None:
    """The other sections of a table are validated as the symbol rows are."""
    table = write(tmp_path / "table.toml", text)
    with pytest.raises(ValueError, match=message):
        Manifest.load(table)


def test_the_packaged_table_is_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every load has tables of its own, so what one caller does to them does not reach another."""
    first = Manifest.load()

    def fail(*_: object, **__: object) -> str:
        raise AssertionError

    monkeypatch.setattr(Path, "read_text", fail)
    second = Manifest.load()
    assert second == first
    for table in (second.symbols, second.protocols, second.fixtures, second.session_methods):
        table.clear()
    assert Manifest.load() == first
