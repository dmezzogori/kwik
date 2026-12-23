"""Tests for the ``session.query`` chain matcher."""

from __future__ import annotations

from pathlib import Path

import libcst
import pytest
from kwik_migrate.prepare.query_match import Chain, match_chains
from kwik_migrate.report import Entry
from libcst.metadata import MetadataWrapper

PATH = Path("m.py")
EXPECTED_LINE = 2
EXPECTED_METHODS = ["filter", "order_by"]


def _match(source: str) -> list[Chain | Entry]:
    return match_chains(MetadataWrapper(libcst.parse_module(source + "\n")), path=PATH)


def _codes(source: str) -> list[str]:
    return [r.code for r in _match(source) if isinstance(r, Entry)]


def _chains(source: str) -> list[Chain]:
    return [r for r in _match(source) if isinstance(r, Chain)]


@pytest.mark.parametrize(
    ("source", "kind", "terminator"),
    [
        ("session.query(A).filter(A.x == 1).all()", "entity", "all"),
        ("session.query(A, B).join(B).all()", "row", "all"),
        ("session.query(A.id).first()", "column", "first"),
        ("for a in session.query(A).order_by(A.id):\n    pass", "entity", None),
        ("[a for a in context.session.query(A)]", "entity", None),
    ],
)
def test_chains_classified(source: str, kind: str, terminator: str | None) -> None:
    """Chains classified."""
    [chain] = _match(source)
    assert isinstance(chain, Chain)
    assert (chain.kind, chain.terminator) == (kind, terminator)


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("q = session.query(A)\nq.all()", "QY010"),
        ("session.query(A).with_entities(A.id).all()", "QY011"),
        ("session.query(model).all()", "QY012"),
        ("session.query(A, B.id).all()", "QY012"),
        ("self.api.query(A).all()", "QY013"),
        ("def f(q: Query[A]) -> None: ...", "QY014"),
        ("session.query(A).join(B).filter_by(x=1).all()", "QY016"),
    ],
)
def test_reported(source: str, code: str) -> None:
    """Reported."""
    assert code in _codes(source)


def test_pandas_query_ignored() -> None:
    """Pandas query ignored."""
    assert _match('df.query("a > 1")') == []


def test_non_session_receiver_with_non_entity_argument_ignored() -> None:
    """Non session receiver with non entity argument ignored."""
    assert _match("client.query(text)") == []
    assert _match("client.query()") == []


@pytest.mark.parametrize("receiver", ["session", "db", "db_session", "self.session", "ctx.session", "self.db"])
def test_session_receivers(receiver: str) -> None:
    """Session receivers."""
    [chain] = _chains(f"{receiver}.query(A).all()")
    assert chain.kind == "entity"


def test_annotated_session_parameter_is_a_session() -> None:
    """Annotated session parameter is a session."""
    source = "def f(s: Session) -> None:\n    s.query(A).all()"
    assert len(_chains(source)) == 1
    source = "def f(s: sqlalchemy.orm.Session) -> None:\n    s.query(A).all()"
    assert len(_chains(source)) == 1


def test_unannotated_parameter_is_not_a_session() -> None:
    """Unannotated parameter is not a session."""
    source = "def f(s) -> None:\n    s.query(A).all()"
    assert _chains(source) == []
    assert _codes(source) == ["QY013"]


def test_session_annotation_is_scoped_to_the_function() -> None:
    """Session annotation is scoped to the function."""
    source = "def f(s: Session) -> None: ...\n\n\ndef g(s) -> None:\n    s.query(A).all()"
    assert _chains(source) == []


def test_chain_fields() -> None:
    """Chain fields."""
    source = "x = 1\nsession.query(A).filter(A.x == 1).order_by(A.id).all()"
    [chain] = _chains(source)
    assert chain.line == EXPECTED_LINE
    assert [name for name, _ in chain.methods] == EXPECTED_METHODS
    assert chain.context == "call"
    assert isinstance(chain.node, libcst.Call)
    assert len(chain.args) == 1


def test_contexts() -> None:
    """Contexts."""
    assert _chains("for a in session.query(A):\n    pass")[0].context == "for"
    assert isinstance(_chains("for a in session.query(A):\n    pass")[0].node, libcst.For)
    assert _chains("[a for a in session.query(A)]")[0].context == "comprehension"
    assert isinstance(_chains("[a for a in session.query(A)]")[0].node, libcst.CompFor)


def test_nodes_belong_to_the_wrapper_module() -> None:
    """Nodes belong to the wrapper module."""
    wrapper = MetadataWrapper(libcst.parse_module("session.query(A).all()\n"))
    [chain] = match_chains(wrapper, path=PATH)
    assert isinstance(chain, Chain)
    found = []

    class Finder(libcst.CSTVisitor):
        def on_visit(self, node: libcst.CSTNode) -> bool:
            found.append(node is chain.node)
            return True

    wrapper.module.visit(Finder())
    assert any(found)


TERMINATORS = ["get", "count", "exists", "one", "one_or_none", "scalar", "first", "all", "subquery", "scalar_subquery"]


@pytest.mark.parametrize("method", TERMINATORS)
def test_terminators(method: str) -> None:
    """Terminators."""
    [chain] = _chains(f"session.query(A).{method}()")
    assert chain.terminator == method


@pytest.mark.parametrize("method", ["update", "delete"])
def test_bulk_terminators(method: str) -> None:
    """Bulk terminators."""
    [chain] = _chains(f"session.query(A).filter(A.id == 1).{method}()")
    assert chain.terminator == method


@pytest.mark.parametrize(
    "source",
    [
        "def f():\n    return session.query(A).filter(A.x == 1)",
        "foo(session.query(A))",
        "x = [session.query(A)]",
        "A.id.in_(session.query(B.id))",
    ],
)
def test_unterminated(source: str) -> None:
    """Unterminated."""
    assert _codes(source) == ["QY010"]
    assert _chains(source) == []


@pytest.mark.parametrize(
    "method",
    [
        "with_entities(A.id)",
        "from_self()",
        "yield_per(10)",
        "cte()",
        "correlate(A)",
        "with_for_update()",
        "select_from(A)",
        "union(B)",
    ],
)
def test_unsupported_methods_named(method: str) -> None:
    """Unsupported methods named."""
    results = _match(f"session.query(A).{method}")
    [entry] = results
    assert isinstance(entry, Entry)
    assert entry.code == "QY011"
    assert method.split("(", maxsplit=1)[0] in entry.message
    assert entry.severity == "edit"


def test_slicing_is_unsupported() -> None:
    """Slicing is unsupported."""
    [entry] = _match("session.query(A).order_by(A.id)[0:10]")
    assert isinstance(entry, Entry)
    assert entry.code == "QY011"
    assert "slicing" in entry.message


def test_unsupported_method_on_nested_query_does_not_hide_outer_chain() -> None:
    """Unsupported method on nested query does not hide outer chain."""
    source = "session.query(A).filter(A.id.in_(session.query(B.id).cte())).all()"
    assert len(_chains(source)) == 1
    assert _codes(source) == ["QY011"]


def test_model_attribute_is_undecidable_not_a_column() -> None:
    """Model attribute is undecidable not a column."""
    assert _codes("session.query(self.model).all()") == ["QY012"]


def test_lower_case_alias_of_a_class_is_an_entity() -> None:
    """Lower case alias of a class is an entity."""
    [chain] = _chains("model = A\nsession.query(model).all()")
    assert chain.kind == "entity"


def test_name_bound_to_a_column_is_a_column() -> None:
    """Name bound to a column is a column."""
    [chain] = _chains("Col = A.id\nsession.query(Col).all()")
    assert chain.kind == "column"
    assert _codes("Col = A.id\nsession.query(A, Col).all()") == ["QY012"]


def test_qualified_entity_and_function_columns() -> None:
    """Qualified entity and function columns."""
    assert _chains("session.query(models.A).all()")[0].kind == "entity"
    assert _chains("session.query(func.count(A.id)).scalar()")[0].kind == "column"
    assert _chains("session.query(A.id.label('i'), A.name).all()")[0].kind == "column"


def test_unknown_call_argument_is_undecidable() -> None:
    """Unknown call argument is undecidable."""
    assert _codes("session.query(aliased(A)).all()") == ["QY012"]
    assert _codes("session.query().all()") == ["QY012"]
    assert _codes("session.query(*models).all()") == ["QY012"]


@pytest.mark.parametrize("annotation", ["Query[A]", "orm.Query[A]", "Optional[Query[A]]", "Query[A] | None"])
def test_query_annotations(annotation: str) -> None:
    """Query annotations."""
    assert _codes(f"def f(q: {annotation}) -> None: ...") == ["QY014"]
    assert _codes(f"def f() -> {annotation}: ...") == ["QY014"]


def test_filter_by_before_join_is_fine() -> None:
    """Filter by before join is fine."""
    [chain] = _chains("session.query(A).filter_by(x=1).join(B).all()")
    assert chain.terminator == "all"
    assert _codes("session.query(A).outerjoin(B).filter_by(x=1).all()") == ["QY016"]


def test_entries_carry_path_line_and_severity() -> None:
    """Entries carry path line and severity."""
    [entry] = _match("x = 1\nself.api.query(A).all()")
    assert isinstance(entry, Entry)
    assert (entry.path, entry.line, entry.severity) == (PATH, EXPECTED_LINE, "review")


def test_name_bound_in_another_function_does_not_decide_a_parameter() -> None:
    """Name bound in another function does not decide a parameter."""
    entity = "def g():\n    model = A\n\n\ndef f(model):\n    session.query(model).all()"
    column = "def h():\n    model = A.id\n\n\ndef g(model):\n    session.query(model).all()"
    for source in (entity, column):
        assert _chains(source) == []
        assert _codes(source) == ["QY012"]


def test_name_bound_locally_is_resolved_at_the_use_site() -> None:
    """Name bound locally is resolved at the use site."""
    entity = "def f():\n    model = A\n    session.query(model).all()"
    column = "def f():\n    col = A.id\n    session.query(col).all()"
    assert _chains(entity)[0].kind == "entity"
    assert _chains(column)[0].kind == "column"


def test_module_binding_is_visible_from_a_function() -> None:
    """Module binding is visible from a function."""
    source = "model = A\n\n\ndef f():\n    session.query(model).all()"
    assert _chains(source)[0].kind == "entity"


def test_conflicting_assignments_are_undecidable() -> None:
    """Conflicting assignments are undecidable."""
    assert _codes("model = A\nmodel = A.id\nsession.query(model).all()") == ["QY012"]
    assert _codes("def f(model):\n    model = A\n    session.query(model).all()") == ["QY012"]


@pytest.mark.parametrize(
    "source",
    [
        "for model in models:\n    session.query(model).all()",
        "[session.query(model).all() for model in models]",
        "from app.models import model\nsession.query(model).all()",
        "import model\nsession.query(model).all()",
    ],
)
def test_loop_targets_and_imports_with_lower_case_names_are_undecidable(source: str) -> None:
    """Loop targets and lower-case imports are undecidable."""
    assert _codes(source) == ["QY012"]


def test_imported_class_is_an_entity() -> None:
    """Imported class is an entity."""
    assert _chains("from app.models import Book\nsession.query(Book).all()")[0].kind == "entity"


def test_class_defined_in_the_module_is_an_entity() -> None:
    """Class defined in the module is an entity."""
    assert _chains("class model:\n    pass\n\n\nsession.query(model).all()")[0].kind == "entity"


@pytest.mark.parametrize(
    "assignment",
    ["Total = A.id + 1", "Total: Any = A.id + 1", "Total = compute()", "Total: int"],
)
def test_upper_case_name_with_a_non_class_binding_is_undecidable(assignment: str) -> None:
    """Upper-case name with a non-class binding is undecidable."""
    assert _codes(f"{assignment}\nsession.query(Total).all()") == ["QY012"]


def test_annotated_column_binding_is_a_column() -> None:
    """Annotated column binding is a column."""
    assert _chains("Col: Any = A.id\nsession.query(Col).all()")[0].kind == "column"


def test_dunder_attribute_is_not_a_column() -> None:
    """Dunder attribute is not a column."""
    assert _codes("model = A.__class__\nsession.query(model).all()") == ["QY012"]
    assert _codes("session.query(A.__table__).all()") == ["QY012"]


def test_string_query_annotations() -> None:
    """String query annotations."""
    assert _codes('def f(q: "Query[A]") -> None: ...') == ["QY014"]
    assert _codes("def f() -> 'orm.Query[A]': ...") == ["QY014"]
    assert _codes('def f(q: Optional["Query[A]"]) -> None: ...') == ["QY014"]
    assert _codes('def f(q: "Other[A]") -> None: ...') == []
    assert _codes('def f(q: "not valid python (") -> None: ...') == []


@pytest.mark.parametrize(
    "source",
    [
        "model = None\nsession.query(model).all()",
        "session.query(int).all()",
        "M = int\nsession.query(M).all()",
        "Model = None\nsession.query(Model).all()",
        "session.query(None).all()",
    ],
)
def test_builtin_arguments_are_undecidable(source: str) -> None:
    """Builtin arguments are undecidable."""
    assert _codes(source) == ["QY012"]
    assert _chains(source) == []


def test_constant_style_names_are_undecidable() -> None:
    """Constant style names are undecidable."""
    assert _codes("from app.cols import ID_COL\nsession.query(ID_COL).all()") == ["QY012"]
    assert _codes("session.query(ID_COL).all()") == ["QY012"]


def test_cap_words_and_single_letter_names_stay_entities() -> None:
    """CapWords and single-letter names stay entities."""
    assert _chains("from app.models import BookShelf\nsession.query(BookShelf).all()")[0].kind == "entity"
    assert _chains("from app.models import A\nsession.query(A).all()")[0].kind == "entity"
    assert _chains("session.query(Book).all()")[0].kind == "entity"


@pytest.mark.parametrize(
    "source",
    [
        "session.query(tables.BOOKS).all()",
        "session.query(tables.BOOK_ID).all()",
        "session.query(Book, tables.BOOKS).all()",
        "session.query(models.BOOKS).all()",
        "session.query(Book.__table__).all()",
    ],
)
def test_constant_style_attributes_are_undecidable(source: str) -> None:
    """A CONSTANT_STYLE attribute may be a table or a column, not a mapped class: the query is not translated."""
    assert _codes(source) == ["QY012"]
    assert _chains(source) == []


def test_cap_words_attributes_stay_entities() -> None:
    """A CapWords attribute is taken as a mapped class, as a CapWords name is."""
    assert _chains("session.query(models.Book).all()")[0].kind == "entity"
    assert _chains("session.query(models.A).all()")[0].kind == "entity"


@pytest.mark.parametrize(
    "source",
    [
        "session.query(Book.Id).all()",
        "session.query(Book.Shelf_ID).all()",
        "session.query(Book.ID).all()",
        "session.query(models.Book.Id).all()",
        "session.query(app.models.Book.Shelf_ID).all()",
        "model = Book\nsession.query(model.Id).all()",
        "class Book:\n    pass\nsession.query(Book.Id).all()",
    ],
)
def test_attributes_of_a_mapped_class_are_columns_whatever_their_capitalisation(source: str) -> None:
    """An attribute of a name that resolves to a mapped class is a column, however it is capitalised."""
    assert _chains(source)[0].kind == "column"


@pytest.mark.parametrize("source", ["session.query(models.Book).all()", "session.query(app.models.Book).all()"])
def test_cap_words_attribute_of_a_module_like_receiver_is_an_entity(source: str) -> None:
    """A CapWords attribute of a module-like receiver (not itself a class name) is an entity."""
    assert _chains(source)[0].kind == "entity"


@pytest.mark.parametrize(
    "source",
    [
        "session.query(models.BOOKS).all()",
        "session.query(app.models.BOOKS).all()",
        "session.query(Book.id.Foo).all()",
        "session.query(make().Book).all()",
        "session.query(Book.__class__).all()",
    ],
)
def test_other_attributes_are_undecidable(source: str) -> None:
    """Anything that is neither a class attribute nor a CapWords attribute of a module-like receiver is QY012."""
    assert _codes(source) == ["QY012"]


@pytest.mark.parametrize(
    "source",
    [
        "def f(obj):\n    session.query(obj.Id).all()",
        "def f(self):\n    session.query(self.Id).all()",
        "def f(cls):\n    session.query(cls.Id).all()",
        "def f(self):\n    session.query(self.Model).all()",
        "def f(self):\n    session.query(self.Model.Id).all()",
        "def f(Book):\n    session.query(Book.Id).all()",
        "Book = get_model()\nsession.query(Book.Id).all()",
        "Book = Shelf = X\nsession.query(Book.Id).all()",
        "obj = make()\nsession.query(obj.Id).all()",
        "for obj in objs:\n    session.query(obj.Id).all()",
        "[session.query(obj.Id).all() for obj in objs]",
        "import models\nmodels = make()\nsession.query(models.Book).all()",
    ],
)
def test_attribute_of_a_non_import_receiver_is_undecidable(source: str) -> None:
    """A parameter, ``self``/``cls``, a loop target or a name bound by a non-import assignment is not a module."""
    assert _codes(source) == ["QY012"]
    assert _chains(source) == []


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("import models\nsession.query(models.Book).all()", "entity"),
        ("from app import models\nsession.query(models.Book).all()", "entity"),
        ("import app.models\nsession.query(app.models.Book).all()", "entity"),
        ("from app import models\nsession.query(models.Book.Id).all()", "column"),
        ("B = Book\nsession.query(B.Id).all()", "column"),
        ("def f(self):\n    session.query(Book.Id).all()", "column"),
    ],
)
def test_attribute_of_an_imported_module_or_a_class_alias(source: str, kind: str) -> None:
    """An import-bound receiver is a module; an alias assigned from a class stays a class."""
    assert _chains(source)[0].kind == kind
