"""Tests for the ``session.query`` to ``select`` rewrite and the ``prepare query`` command."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import libcst
import pytest
from kwik_migrate.cli import main
from kwik_migrate.prepare import query
from kwik_migrate.prepare.query import rewrite_module
from libcst.codemod import CodemodContext
from libcst.codemod.visitors import AddImportsVisitor

from .conftest import FULL, apply_diff, command, write

if TYPE_CHECKING:
    from collections.abc import Sequence

    from kwik_migrate.report import Report

PATH = Path("m.py")
NESTED_SITES = 2
USAGE_ERROR = 2

CASES = [
    ("session.query(A).filter(A.x == 1).all()", "session.execute(select(A).filter(A.x == 1)).scalars().unique().all()"),
    ("session.query(A, B).join(B).all()", "session.execute(select(A, B).join(B)).unique().all()"),
    ("session.query(A.id).first()", "session.execute(select(A.id).limit(1)).first()"),
    ("session.query(A).count()", "session.scalar(select(func.count()).select_from(select(A).subquery()))"),
    ("context.session.query(A).get(5)", "context.session.get(A, 5)"),
    (
        "n = session.query(A).filter(A.x == 1).update({A.y: 2})",
        "n = session.execute(update(A).where(A.x == 1).values({A.y: 2})).rowcount",
    ),
    ("session.query(A).filter(A.x == 1).delete()", "session.execute(delete(A).where(A.x == 1))"),
    ("return len(session.query(A).all())", "return len(session.execute(select(A)).scalars().unique().all())"),
    ("[a for a in session.query(A)]", "[a for a in session.execute(select(A)).scalars().unique()]"),
]

TABLE = [
    # .all()
    ("session.query(A.id, A.x).all()", "session.execute(select(A.id, A.x)).all()"),
    ("session.query(A.Rank).all()", "session.execute(select(A.Rank)).all()"),
    # .first()
    ("session.query(A).first()", "session.execute(select(A).limit(1)).scalars().unique().first()"),
    ("session.query(A, B).first()", "session.execute(select(A, B).limit(1)).unique().first()"),
    # .one() / .one_or_none()
    ("session.query(A).one()", "session.execute(select(A)).scalars().unique().one()"),
    ("session.query(A).one_or_none()", "session.execute(select(A)).scalars().unique().one_or_none()"),
    ("session.query(A, B).one()", "session.execute(select(A, B)).unique().one()"),
    ("session.query(A, B).one_or_none()", "session.execute(select(A, B)).unique().one_or_none()"),
    ("session.query(A.id).one()", "session.execute(select(A.id)).one()"),
    ("session.query(A.id).one_or_none()", "session.execute(select(A.id)).one_or_none()"),
    # .scalar()
    ("session.query(A).scalar()", "session.execute(select(A)).scalars().unique().one_or_none()"),
    # row: unique() as for the other row forms; without it a joined collection raises where Query returns
    ("session.query(A, B).scalar()", "session.execute(select(A, B)).unique().scalar_one_or_none()"),
    ("session.query(func.max(A.id)).scalar()", "session.execute(select(func.max(A.id))).scalar_one_or_none()"),
    # .count()
    (
        "session.query(A, B).join(B).count()",
        "session.scalar(select(func.count()).select_from(select(A, B).join(B).subquery()))",
    ),
    ("session.query(A.id).count()", "session.scalar(select(func.count()).select_from(select(A.id).subquery()))"),
    # .exists()
    ("session.query(A).filter(A.x == 1).exists()", "select(A).filter(A.x == 1).exists()"),
    ("session.query(A.id).exists()", "select(A.id).exists()"),
    # .subquery() / .scalar_subquery()
    ("sub = session.query(A).filter(A.x == 1).subquery()", "sub = select(A).filter(A.x == 1).subquery()"),
    ("session.query(A, B).join(B).subquery('n').c.id", "select(A, B).join(B).subquery('n').c.id"),
    ("session.query(A.id).subquery(name='n')", "select(A.id).subquery(name='n')"),
    ("top = session.query(func.max(A.id)).scalar_subquery()", "top = select(func.max(A.id)).scalar_subquery()"),
    # .execution_options()
    (
        "session.query(A).execution_options(autoflush=False).filter(A.x == 1).all()",
        "session.execute(select(A).execution_options(autoflush=False).filter(A.x == 1)).scalars().unique().all()",
    ),
    (
        "session.query(A.id).execution_options(**options).first()",
        "session.execute(select(A.id).execution_options(**options).limit(1)).first()",
    ),
    # .with_for_update()
    (
        "session.query(A).filter(A.x == 1).with_for_update().one()",
        "session.execute(select(A).filter(A.x == 1).with_for_update()).scalars().unique().one()",
    ),
    (
        "session.query(A.id).with_for_update(of=A, skip_locked=True).order_by(A.id).first()",
        "session.execute(select(A.id).with_for_update(of=A, skip_locked=True).order_by(A.id).limit(1)).first()",
    ),
    # .update() / .delete()
    (
        "session.query(A).filter_by(x=1).update({A.y: 2}, synchronize_session=False)",
        "session.execute(update(A).filter_by(x=1).values({A.y: 2}).execution_options(synchronize_session=False))",
    ),
    (
        "session.query(A).where(A.x == 1).filter(A.y > 0).delete(synchronize_session='fetch')",
        "session.execute(delete(A).where(A.x == 1).where(A.y > 0).execution_options(synchronize_session='fetch'))",
    ),
    ("n = session.query(A).delete()", "n = session.execute(delete(A)).rowcount"),
    ("session.query(A).update({A.y: 2})", "session.execute(update(A).values({A.y: 2}))"),
    # iteration
    (
        "for a in session.query(A).order_by(A.id):\n    pass",
        "for a in session.execute(select(A).order_by(A.id)).scalars().unique():\n    pass",
    ),
    ("for a, b in session.query(A, B):\n    pass", "for a, b in session.execute(select(A, B)).unique():\n    pass"),
    ("for (i,) in session.query(A.id):\n    pass", "for (i,) in session.execute(select(A.id)):\n    pass"),
    ("{p for p in session.query(A, B)}", "{p for p in session.execute(select(A, B)).unique()}"),
    # inside larger expressions
    (
        "x = session.query(A).first() or default",
        "x = session.execute(select(A).limit(1)).scalars().unique().first() or default",
    ),
    (
        "y = session.query(A).count() > 0",
        "y = session.scalar(select(func.count()).select_from(select(A).subquery())) > 0",
    ),
    (
        "name = session.query(A).first().name",
        "name = session.execute(select(A).limit(1)).scalars().unique().first().name",
    ),
    ("z = (session.query(A).all())", "z = (session.execute(select(A)).scalars().unique().all())"),
]


def _rewrite(source: str) -> tuple[str, list[str]]:
    out, entries = rewrite_module(libcst.parse_module(source + "\n"), path=PATH)
    return out.code, [e.code for e in entries]


@pytest.mark.parametrize(("before", "after"), CASES + TABLE)
def test_translation(before: str, after: str) -> None:
    """Each chain becomes the form of the translation table, with one QY001."""
    code, codes = _rewrite(before)
    assert code.strip().endswith(after)
    assert codes == ["QY001"]


@pytest.mark.parametrize(("before", "_after"), CASES + TABLE)
def test_rewrite_is_idempotent(before: str, _after: str) -> None:
    """A second rewrite changes nothing and reports nothing."""
    once, _ = rewrite_module(libcst.parse_module(before + "\n"), path=PATH)
    twice, entries = rewrite_module(once, path=PATH)
    assert twice.code == once.code
    assert entries == []


@pytest.mark.parametrize(("before", "_after"), CASES + TABLE)
def test_output_compiles(before: str, _after: str) -> None:
    """The rewritten module is valid Python."""
    code, _ = _rewrite(f"def f():\n    {before.replace(chr(10), chr(10) + '    ')}")
    compile(code, "m.py", "exec")


def test_entry_is_info_with_line() -> None:
    """QY001 is an info entry at the line of the query."""
    expected_line = 2
    _, entries = rewrite_module(libcst.parse_module("x = 1\nsession.query(A).all()\n"), path=PATH)
    [entry] = entries
    assert (entry.code, entry.severity, entry.line, entry.path) == ("QY001", "info", expected_line, PATH)


# -- imports ---------------------------------------------------------------------------------------------------------


def test_imports_added_only_when_used() -> None:
    """Only the names the translation uses are imported, once."""
    code, _ = _rewrite("session.query(A).all()\nsession.query(A).first()")
    assert code.startswith("from sqlalchemy import select\n")
    assert code.count("import") == 1
    code, _ = _rewrite("session.query(A).get(1)")
    assert "import" not in code
    code, _ = _rewrite("session.query(A).count()")
    assert code.startswith("from sqlalchemy import func, select\n")


MODULE_SHAPES = [
    "",
    "x = 1\n",
    '"""Doc."""\n',
    '"""Doc."""\nfrom __future__ import annotations\n',
    '"""Doc."""\n\nimport os\nfrom sqlalchemy import update\n# a comment\nx = 1\ndef f():\n    return 2\n',
    "import os\nimport sys\n",
    "from sqlalchemy.orm import Session\nif flag:\n    from sqlalchemy import select\ny = 2\n",
    "__strict__ = True\nimport os\nx = 1\n",
]


@pytest.mark.parametrize("source", MODULE_SHAPES)
def test_imports_land_where_the_whole_module_visitor_puts_them(source: str) -> None:
    """Adding the imports on the head of the module gives the module libcst's visitor gives on the whole module."""
    module = libcst.parse_module(source)
    context = CodemodContext()
    for name in ("func", "select"):
        AddImportsVisitor.add_needed_import(context, "sqlalchemy", name)
    expected = AddImportsVisitor(context).transform_module(module).code
    assert query._add_imports(module, ["func", "select"]).code == expected


def test_existing_import_is_reused() -> None:
    """A name already imported from sqlalchemy is not imported again; others join the existing statement."""
    code, _ = _rewrite("from sqlalchemy import select\nsession.query(A).all()")
    assert code.count("select") == len(["import", "call"])
    code, _ = _rewrite("from sqlalchemy.sql import func\nsession.query(A).count()")
    assert code.count("func") == len(["import", "call"])
    code, _ = _rewrite("from sqlalchemy import Column\nsession.query(A).all()")
    assert code.startswith("from sqlalchemy import select, Column\n")


@pytest.mark.parametrize(
    "source",
    [
        "def f(session, update):\n    session.query(A).filter(A.x == 1).update({A.y: 2})",
        "def select():\n    pass\n\n\nsession.query(A).all()",
        "from app.crud import delete\nsession.query(A).delete()",
        "from sqlalchemy import delete as select\nsession.query(A).all()",
        "def f(session):\n    func = 1\n    return session.query(A).count()",
        "from app.models import *\nsession.query(A).all()",
    ],
)
def test_name_bound_to_something_else_is_refused(source: str) -> None:
    """A translation needing a name bound to something other than sqlalchemy's is reported, not applied."""
    code, codes = _rewrite(source)
    assert code == source + "\n"
    assert codes == ["QY011"]


# -- refusals --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "code"),
    [
        # .get() on a column or row query, with other methods, or with other arguments
        ("session.query(A.id).get(1)", "QY011"),
        ("session.query(A, B).get(1)", "QY011"),
        ("session.query(A).filter(A.x == 1).get(1)", "QY011"),
        ("session.query(A).options(load_only(A.x)).get(1)", "QY011"),
        ("session.query(A).get()", "QY011"),
        ("session.query(A).get(*pk)", "QY011"),
        # update/delete on row or column queries
        ("session.query(A, B).update({A.y: 2})", "QY011"),
        ("session.query(A.id).delete()", "QY011"),
        # update/delete after methods other than filter/where/filter_by
        ("session.query(A).limit(1).update({A.y: 2})", "QY011"),
        ("session.query(A).offset(1).delete()", "QY011"),
        ("session.query(A).order_by(A.id).delete()", "QY011"),
        ("session.query(A).join(B).filter(B.x == 1).update({A.y: 2})", "QY011"),
        # update/delete arguments that are not execution options
        ("session.query(A).update({A.y: 2}, update_args={'mysql_limit': 1})", "QY011"),
        ("session.query(A).delete(delete_args={'mysql_limit': 1})", "QY011"),
        ("session.query(A).update({A.y: 2}, False)", "QY011"),
        ("session.query(A).delete(False)", "QY011"),
        ("session.query(A).update()", "QY011"),
        ("session.query(A).update(values={A.y: 2})", "QY011"),
        # terminators that take no arguments, given some
        ("session.query(A).all(1)", "QY011"),
        ("session.query(A).first(x=1)", "QY011"),
        # .subquery() and .scalar_subquery() with what select() does not take
        ("session.query(A).subquery(with_labels=True)", "QY011"),
        ("session.query(A).subquery('n', True)", "QY011"),
        ("session.query(A).subquery(*names)", "QY011"),
        ("session.query(A.id).scalar_subquery(1)", "QY011"),
        # options of the query that would become those of the subquery that is counted, or that get() has not
        ("session.query(A).execution_options(x=1).count()", "QY011"),
        ("session.query(A).execution_options(x=1).get(1)", "QY011"),
        ("session.query(A).execution_options(x=1).update({A.y: 2})", "QY011"),
        ("session.query(A).with_for_update().get(1)", "QY011"),
        ("session.query(A).with_for_update().count()", "QY011"),
        ("session.query(A).with_for_update().delete()", "QY011"),
        # filter_by on several entities or on columns
        ("session.query(A, B).filter_by(x=1).all()", "QY016"),
        ("session.query(A.id).filter_by(x=1).all()", "QY016"),
    ],
)
def test_refused(source: str, code: str) -> None:
    """Shapes whose translation cannot be proven are reported and left unchanged."""
    out, codes = _rewrite(source)
    assert out == source + "\n"
    assert codes == [code]


def test_refusal_message_names_the_reason() -> None:
    """The refusal message tells why the chain was left unchanged."""
    _, entries = rewrite_module(libcst.parse_module("session.query(A).limit(1).delete()\n"), path=PATH)
    [entry] = entries
    assert "limit" in entry.message
    assert entry.severity == "edit"


def test_matcher_entries_are_passed_through() -> None:
    """Entries of the matcher are part of the result, next to the translated sites."""
    _, codes = _rewrite("q = session.query(A)\nsession.query(B).all()")
    assert sorted(codes) == ["QY001", "QY010"]


# -- nested chains ---------------------------------------------------------------------------------------------------


def test_nested_chains_are_both_translated() -> None:
    """A chain inside the arguments of another chain is translated inside the outer translation."""
    code, codes = _rewrite("session.query(A).filter(A.id == session.query(B.id).scalar()).all()")
    assert code.endswith(
        "session.execute(select(A).filter(A.id == session.execute(select(B.id)).scalar_one_or_none()))"
        ".scalars().unique().all()\n"
    )
    assert codes == ["QY001"] * NESTED_SITES


def test_nested_chain_in_for_and_get() -> None:
    """Nested chains in an iterated query and in a get() argument are translated."""
    code, codes = _rewrite("for a in session.query(A).filter(A.id.in_(session.query(B.id).all())):\n    pass")
    assert "for a in session.execute(select(A).filter(A.id.in_(session.execute(select(B.id)).all())))" in code
    assert codes == ["QY001"] * NESTED_SITES
    code, codes = _rewrite("session.query(A).get(session.query(B.id).scalar())")
    assert code.endswith("session.get(A, session.execute(select(B.id)).scalar_one_or_none())\n")
    assert codes == ["QY001"] * NESTED_SITES
    code, codes = _rewrite("session.query(A).filter(A.id == session.query(B.id).limit(1).scalar_subquery()).one()")
    assert "session.execute(select(A).filter(A.id == select(B.id).limit(1).scalar_subquery()))" in code
    assert codes == ["QY001"] * NESTED_SITES


def test_nested_refused_inner_keeps_outer_translation() -> None:
    """An inner chain left as it is does not stop the outer translation."""
    code, codes = _rewrite("session.query(A).filter(A.id.in_(session.query(B.id).cte())).all()")
    assert "session.execute(select(A).filter(A.id.in_(session.query(B.id).cte())))" in code
    assert sorted(codes) == ["QY001", "QY011"]


def test_inner_chain_translated_when_outer_refused() -> None:
    """A refused outer chain still has its inner chain translated."""
    code, codes = _rewrite("session.query(A).filter(A.id == session.query(B.id).scalar()).limit(1).delete()")
    assert "session.query(A).filter(A.id == session.execute(select(B.id)).scalar_one_or_none())" in code
    assert sorted(codes) == ["QY001", "QY011"]


# -- receivers that are not sessions ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "codes"),
    [
        ("self.api.query(A).all()", ["QY013"]),
        ('df.query("a > 1")', []),
        ('df.query("a > 1").all()', []),
    ],
)
def test_non_session_receiver_is_never_rewritten(source: str, codes: list[str]) -> None:
    """``.query(`` on a receiver that is not a session is left unchanged."""
    out, found = _rewrite(source)
    assert out == source + "\n"
    assert found == codes


# -- formatting ------------------------------------------------------------------------------------------------------


def test_multi_line_chain_keeps_layout_and_comments() -> None:
    """A parenthesised multi-line chain keeps its line breaks and comments and still compiles."""
    source = "x = (\n    session.query(A)\n    .filter(A.x == 1)  # only ones\n    .order_by(A.id)\n    .all()\n)"
    code, codes = _rewrite(source)
    assert codes == ["QY001"]
    assert "# only ones" in code
    assert "\n    .order_by(A.id)" in code
    compile(code, "m.py", "exec")


def test_chain_whose_shape_changed_is_reported_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    """A chain whose transformed shape no longer matches is left unchanged as QY011; the other chains translate."""
    original = query._spine

    def spine(end: libcst.BaseExpression, methods: int) -> query._Spine:
        if methods:
            raise query._ShapeError
        return original(end, methods)

    monkeypatch.setattr(query, "_spine", spine)
    source = "session.query(A).filter(A.x == 1).all()\nsession.query(B).all()"
    code, codes = _rewrite(source)
    assert sorted(codes) == ["QY001", "QY011"]
    assert "session.query(A).filter(A.x == 1).all()" in code
    assert "session.execute(select(B)).scalars().unique().all()" in code


# -- run and CLI -----------------------------------------------------------------------------------------------------


def run(
    paths: Sequence[Path], *, root: Path, dry_run: bool, allow_query_hooks: bool = False
) -> tuple[Report, dict[Path, str]]:
    """Translate the files below ``paths`` as the command does; return the report and the diffs."""
    report, diffs, files = query.run(paths, root=root, allow_query_hooks=allow_query_hooks)
    if not dry_run:
        files.write()
    return report, diffs


def test_run_writes_then_no_op(tmp_path: Path) -> None:
    """The first run writes the translation, the second run changes nothing and reports no QY001."""
    write(
        tmp_path / "m.py",
        "from sqlalchemy.orm import Session\ndef f(session: Session):\n    return session.query(A).all()\n",
    )
    report, diffs = run([tmp_path], root=tmp_path, dry_run=False)
    assert report.counts() == {"QY001": 1}
    assert list(diffs) == [tmp_path / "m.py"]
    first = (tmp_path / "m.py").read_text()
    assert "session.execute(select(A)).scalars().unique().all()" in first
    report, diffs = run([tmp_path], root=tmp_path, dry_run=False)
    assert (tmp_path / "m.py").read_text() == first
    assert diffs == {}
    assert "QY001" not in report.counts()


def test_dry_run_does_not_write(tmp_path: Path) -> None:
    """A dry run returns the diff and leaves the file unchanged."""
    source = "def f(session):\n    return session.query(A).all()\n"
    write(tmp_path / "m.py", source)
    report, diffs = run([tmp_path], root=tmp_path, dry_run=True)
    assert (tmp_path / "m.py").read_text() == source
    assert report.counts() == {"QY001": 1}
    assert "+    return session.execute(select(A)).scalars().unique().all()" in diffs[tmp_path / "m.py"]


def test_unparsable_file_is_reported_and_the_run_continues(tmp_path: Path) -> None:
    """A file that cannot be parsed gives a PARSE entry; the other files are still rewritten."""
    write(tmp_path / "bad.py", "def f(:\n")
    write(tmp_path / "good.py", "session.query(A).all()\n")
    report, diffs = run([tmp_path], root=tmp_path, dry_run=False)
    assert report.counts() == {"PARSE": 1, "QY001": 1}
    assert list(diffs) == [tmp_path / "good.py"]


UNDECODABLE_SOURCES = {
    "no coding line": b"name = '\xe9\xff'\n",
    "unknown coding cookie": b"# -*- coding: nope -*-\nx = 1\n",
}


@pytest.mark.parametrize("source", UNDECODABLE_SOURCES.values(), ids=UNDECODABLE_SOURCES.keys())
def test_undecodable_file_is_reported_and_the_run_continues(tmp_path: Path, source: bytes) -> None:
    """A file libcst cannot decode gives a PARSE entry; the other files are still rewritten."""
    (tmp_path / "bad.py").write_bytes(source)
    write(tmp_path / "good.py", "session.query(A).all()\n")
    report, diffs = run([tmp_path], root=tmp_path, dry_run=False)
    assert report.counts() == {"PARSE": 1, "QY001": 1}
    assert list(diffs) == [tmp_path / "good.py"]


@pytest.mark.parametrize("source", UNDECODABLE_SOURCES.values(), ids=UNDECODABLE_SOURCES.keys())
def test_undecodable_file_does_not_abort_the_cli(tmp_path: Path, source: bytes) -> None:
    """The command reports the file, finishes the diff file and exits normally."""
    (tmp_path / "bad.py").write_bytes(source)
    write(tmp_path / "good.py", "session.query(A).all()\n")
    diff = tmp_path.parent / f"{tmp_path.name}.diff"
    assert main(["prepare", "query", str(tmp_path), "--dry-run", "--diff-out", str(diff)]) == 0
    assert "+session.execute(select(A)).scalars().unique().all()" in diff.read_text()


def test_line_endings_are_preserved(tmp_path: Path) -> None:
    """A file with CRLF line endings keeps them."""
    (tmp_path / "m.py").write_bytes(b"x = 1\r\nsession.query(A).all()\r\n")
    run([tmp_path], root=tmp_path, dry_run=False)
    data = (tmp_path / "m.py").read_bytes()
    assert b"session.execute(select(A)).scalars().unique().all()\r\n" in data
    assert b"\n" not in data.replace(b"\r\n", b"")


def test_json_output_is_pure_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """With --format json, stdout holds only the JSON report; the diff goes to stderr."""
    write(tmp_path / "m.py", "def f(session):\n    return session.query(A).all()\n")
    assert main(["prepare", "query", str(tmp_path), "--dry-run", "--format", "json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert captured.out.endswith("}\n")
    assert payload["counts"]["QY001"] == 1
    assert "+    return session.execute(select(A))" in captured.err


def test_diff_out_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """With --diff-out, the diff goes to the file and the text report to stdout; the source is written."""
    project = tmp_path / "project"
    write(project / "m.py", "def f(session):\n    return session.query(A).all()\n")
    diff_file = tmp_path / "query.diff"
    assert main(["prepare", "query", str(project), "--root", str(project), "--diff-out", str(diff_file)]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("m.py:2: QY001 ")
    assert captured.err == ""
    assert "+    return session.execute(select(A))" in diff_file.read_text()
    assert "select(A)" in (project / "m.py").read_text()


def test_diff_out_in_a_missing_directory_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A --diff-out file that cannot be opened exits with status 2 before any source is rewritten."""
    usage_error = 2
    source = "def f(session):\n    return session.query(A).all()\n"
    write(tmp_path / "m.py", source)
    diff_file = tmp_path / "missing" / "query.diff"
    assert (
        main(["prepare", "query", str(tmp_path), "--root", str(tmp_path), "--diff-out", str(diff_file)]) == usage_error
    )
    assert (tmp_path / "m.py").read_text() == source
    assert "query.diff" in capsys.readouterr().err


def test_diff_out_onto_a_source_file_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The file keeps its content, also in a dry run; one outside the project may have any name."""
    usage_error = 2
    source = write(tmp_path / "project/m.py", "session.query(A).all()\n")
    args = ["prepare", "query", str(source), "--root", str(source.parent), "--dry-run", "--diff-out"]
    assert main([*args, str(source)]) == usage_error
    assert "the diff cannot go to a Python file of the project" in capsys.readouterr().err
    assert source.read_text() == "session.query(A).all()\n"
    assert main([*args, str(tmp_path / "diff.py")]) == 0


def test_missing_path_is_a_usage_error(tmp_path: Path) -> None:
    """A path that does not exist exits with status 2."""
    usage_error = 2
    assert main(["prepare", "query", str(tmp_path / "nope")]) == usage_error


# -- comments --------------------------------------------------------------------------------------------------------

TYPED = "x = (\n    session.query(A)\n    .filter(A.x == 1)  # type: ignore[arg-type]\n"
UPDATE_ARGS = "session.query(A).filter(A.x == 1).update(\n    # explain\n    {A.y: 2},  # why\n"
COMMENTED = [
    TYPED + "    .delete()\n)",
    TYPED + "    .delete(synchronize_session=False)\n)",
    TYPED + "    .update({A.y: 2})\n)",
    TYPED + "    .count()\n)",
    "x = (\n    session.query(A)\n    .filter(A.x == 1)\n    # count the ones\n    .count()\n)",
    UPDATE_ARGS + "    synchronize_session=False,  # opt\n)",
    UPDATE_ARGS + ")",
    "session.query(A).delete(\n    # explain\n    synchronize_session=False,  # opt\n)",
]


def _comments(code: str) -> list[str]:
    return sorted(line.split("#", 1)[1] for line in code.splitlines() if "#" in line)


@pytest.mark.parametrize("source", COMMENTED)
def test_comments_survive_update_delete_and_count(source: str) -> None:
    """Comments inside update, delete and count chains are kept by the translation."""
    code, codes = _rewrite(source)
    assert codes == ["QY001"]
    assert _comments(code) == _comments(source)
    compile(code, "m.py", "exec")


def test_translation_that_would_drop_a_comment_is_refused() -> None:
    """A comment in a position the translation cannot keep leaves the chain unchanged with QY011."""
    source = "x = (\n    session  # the session\n    .query(A).all()\n)"
    code, codes = _rewrite(source)
    assert code == source + "\n"
    assert codes == ["QY011"]


def test_refused_comment_site_adds_no_import() -> None:
    """A chain refused for a comment does not leave an unused import behind."""
    source = "x = (\n    session  # the session\n    .query(A).count()\n)\nsession.query(A).get(1)"
    code, codes = _rewrite(source)
    assert "import" not in code
    assert sorted(codes) == ["QY001", "QY011"]


# -- conditional imports ---------------------------------------------------------------------------------------------


def test_type_checking_import_does_not_count() -> None:
    """An import under ``if TYPE_CHECKING`` is not available at run time; the import is added."""
    source = (
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from sqlalchemy import select\n"
        "def f(session):\n    return session.query(A).all()"
    )
    code, codes = _rewrite(source)
    assert codes == ["QY001"]
    assert code.count("from sqlalchemy import select") == len(["added", "type checking"])
    assert code.index("from sqlalchemy import select") < code.index("if TYPE_CHECKING")


def test_import_in_a_module_level_branch_does_not_count() -> None:
    """An import in one branch of a module-level ``if`` is not counted; the import is added."""
    source = "if flag:\n    from sqlalchemy import select\nsession.query(A).all()"
    code, codes = _rewrite(source)
    assert codes == ["QY001"]
    assert code.startswith("from sqlalchemy import select\n")


def test_import_in_a_function_branch_is_refused() -> None:
    """A conditional import in the function makes the name local there; a module import cannot help."""
    source = (
        "def f(session, flag):\n    if flag:\n        from sqlalchemy import select\n    return session.query(A).all()"
    )
    code, codes = _rewrite(source)
    assert code == source + "\n"
    assert codes == ["QY011"]


def test_module_import_after_a_module_level_use_is_refused() -> None:
    """A module-level import placed after a module-level chain would not be bound yet."""
    source = "session.query(A).all()\nfrom sqlalchemy import select"
    code, codes = _rewrite(source)
    assert code == source + "\n"
    assert codes == ["QY011"]


def test_module_import_after_a_function_is_available() -> None:
    """A module-level import below a function is bound by the time the function runs."""
    source = "def f(session):\n    return session.query(A).all()\nfrom sqlalchemy import select"
    code, codes = _rewrite(source)
    assert codes == ["QY001"]
    assert code.count("import") == 1


# -- legacy Query hooks ----------------------------------------------------------------------------------------------

HOOKS_SOURCE = """\
from sqlalchemy import event
from sqlalchemy.orm import Query, Session, sessionmaker


@event.listens_for(Query, "before_compile", retval=True)
def soft_delete(query):
    return query


event.listen(Query, "after_bulk_update", on_update)
event.listen(Query, "after_bulk_delete", on_delete)
event.listen(Query, "before_compile_update", on_compile_update)
listen(Query, "before_compile_delete", on_compile_delete)
event.listen(Session, "after_commit", on_commit)
name = "before_compile"
session = Session(engine, query_cls=BookQuery)
factory = sessionmaker(query_cls=BookQuery)
"""
HOOK_LINES = [5, 10, 11, 12, 13, 16, 17]


def test_legacy_query_hooks_are_reported(tmp_path: Path) -> None:
    """Every legacy Query hook and query_cls= gives one QY017 entry; the translation is still computed."""
    write(tmp_path / "hooks.py", HOOKS_SOURCE)
    write(tmp_path / "m.py", "session.query(A).all()\n")
    report, diffs = run([tmp_path], root=tmp_path, dry_run=True)
    hooks = [e for e in report.entries if e.code == "QY017"]
    assert [e.line for e in hooks] == HOOK_LINES
    assert {e.severity for e in hooks} == {"edit"}
    assert all(e.path == tmp_path / "hooks.py" for e in hooks)
    assert "before_compile" in hooks[0].message
    assert "query_cls" in hooks[-1].message
    assert list(diffs) == [tmp_path / "m.py"]


QUERY_CLASS_SOURCES = [
    "Session.query_cls = BookQuery\n",
    "class AppSession(Session):\n    query_cls = BookQuery\n",
    "class AppSession(Session):\n    query_cls: type = BookQuery\n",
]


@pytest.mark.parametrize("source", QUERY_CLASS_SOURCES)
def test_query_class_attribute_is_a_hook(tmp_path: Path, source: str) -> None:
    """Setting ``query_cls`` on Session or on a Session subclass is a legacy Query hook."""
    write(tmp_path / "hooks.py", source)
    report, _ = run([tmp_path], root=tmp_path, dry_run=True)
    assert report.counts() == {"QY017": 1}


def test_hooks_found_anywhere_block_every_write(tmp_path: Path) -> None:
    """A hook in any file makes QY017 an edit entry and no file is written; the diff is still returned."""
    source = "session.query(A).all()\n"
    write(tmp_path / "a.py", source)
    write(tmp_path / "z_hooks.py", "factory = sessionmaker(query_cls=BookQuery)\n")
    report, diffs = run([tmp_path], root=tmp_path, dry_run=False)
    assert (tmp_path / "a.py").read_text() == source
    assert [(e.code, e.severity) for e in report.entries if e.code == "QY017"] == [("QY017", "edit")]
    assert list(diffs) == [tmp_path / "a.py"]


def test_hooks_allowed_write_the_files(tmp_path: Path) -> None:
    """With ``allow_query_hooks`` the files are written and QY017 stays a review entry."""
    write(tmp_path / "a.py", "session.query(A).all()\n")
    write(tmp_path / "z_hooks.py", "factory = sessionmaker(query_cls=BookQuery)\n")
    report, _ = run([tmp_path], root=tmp_path, dry_run=False, allow_query_hooks=True)
    assert "select(A)" in (tmp_path / "a.py").read_text()
    assert [(e.code, e.severity) for e in report.entries if e.code == "QY017"] == [("QY017", "review")]


def test_cli_hooks_block_writes_and_say_why(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The command line writes nothing when hooks are found and says so on stderr, unless --allow-query-hooks."""
    source = "session.query(A).all()\n"
    write(tmp_path / "a.py", source)
    write(tmp_path / "hooks.py", "factory = sessionmaker(query_cls=BookQuery)\n")
    args = ["prepare", "query", str(tmp_path), "--root", str(tmp_path), "--diff-out", str(tmp_path / "q.diff")]
    assert main(args) == 0
    assert (tmp_path / "a.py").read_text() == source
    assert "--allow-query-hooks" in capsys.readouterr().err
    assert main([*args, "--allow-query-hooks"]) == 0
    assert "select(A)" in (tmp_path / "a.py").read_text()
    assert capsys.readouterr().err == ""


def test_a_dry_run_of_the_command_writes_no_source(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The report and the diff are those of the real run."""
    source = "session.query(A).all()\n"
    path = write(tmp_path / "a.py", source)
    args = ["prepare", "query", str(tmp_path), "--root", str(tmp_path)]
    assert main([*args, "--dry-run"]) == 0
    dry = capsys.readouterr()
    assert path.read_text() == source
    assert main(args) == 0
    assert capsys.readouterr() == dry
    assert "select(A)" in path.read_text()


@pytest.mark.skipif(not FULL.exists(), reason="there is no /dev/full here")
@pytest.mark.parametrize("stream", ["diff", "stdout"])
def test_an_output_that_fails_leaves_the_files_as_they_were(tmp_path: Path, stream: str) -> None:
    """The files are written last, once the diff and the report are out."""
    source = "session.query(A).all()\n"
    path = write(tmp_path / "a.py", source)
    args = ["prepare", "query", str(tmp_path), "--root", str(tmp_path)]
    with FULL.open("w") as full:
        done = command(*args, "--diff-out", str(FULL)) if stream == "diff" else command(*args, stdout=full)
    what = {"diff": f"the diff to {FULL}", "stdout": "the report"}[stream]
    message = f"kwik-migrate: cannot write {what}: No space left on device; no file was changed"
    assert (done.returncode, done.stderr.splitlines()[-1]) == (USAGE_ERROR, message)
    assert path.read_text() == source


def test_a_file_that_cannot_be_written_leaves_all_as_they_were(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The file before it gets its bytes back, and the command says which one it was."""
    source, write_bytes = "session.query(A).all()\n", Path.write_bytes
    first, second = (write(tmp_path / name, source) for name in ("a.py", "b.py"))

    def refuses(self: Path, data: bytes) -> int:
        if self == second:
            raise PermissionError(13, "Permission denied", str(self))
        return write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", refuses)
    args = ["prepare", "query", str(tmp_path), "--root", str(tmp_path), "--diff-out", str(tmp_path / "q.diff")]
    assert main(args) == USAGE_ERROR
    assert capsys.readouterr().err == (f"kwik-migrate: cannot write {second}: Permission denied; no file was changed\n")
    assert first.read_text() == second.read_text() == source


def test_duplicate_module_names_are_all_rewritten(tmp_path: Path) -> None:
    """Files that map to the same module name are each rewritten; none is skipped."""
    project = tmp_path / "project"
    project.mkdir()
    first = write(tmp_path / "one" / "m.py", "session.query(A).all()\n")
    second = write(tmp_path / "two" / "m.py", "session.query(B).all()\n")
    report, diffs = run([first, second], root=project, dry_run=False)
    assert report.counts() == {"QY001": 2}
    assert sorted(diffs) == [first, second]


# -- diffs -----------------------------------------------------------------------------------------------------------

DIFF_PREFIXES = ("--- ", "+++ ", "@@ ", " ", "+", "-", "\\ No newline at end of file")


def test_combined_diff_is_valid_without_trailing_newline(tmp_path: Path) -> None:
    """A file without a trailing newline gets the standard marker; the next file's header starts its own line."""
    project = tmp_path / "project"
    write(project / "a.py", "session.query(A).all()")
    write(project / "b.py", "session.query(B).all()\n")
    diff_file = tmp_path / "query.diff"
    assert (
        main(["prepare", "query", str(project), "--root", str(project), "--dry-run", "--diff-out", str(diff_file)]) == 0
    )
    diff = diff_file.read_text()
    assert diff.endswith("\n")
    lines = diff.splitlines()
    assert all(line.startswith(DIFF_PREFIXES) for line in lines)
    assert "\\ No newline at end of file" in lines
    assert [line for line in lines if line.startswith("--- ")] == ["--- a/a.py", "--- a/b.py"]


def test_the_diff_has_the_bytes_of_the_files(tmp_path: Path) -> None:
    """A diff of files with other encodings makes the same files with git as the command."""
    root, original, diff = tmp_path / "project", tmp_path / "original", tmp_path / "query.diff"
    root.mkdir()
    (root / "latin.py").write_bytes(b"# -*- coding: latin-1 -*-\nNAME = '\xe8'\nsession.query(A).all()\n")
    (root / "marked.py").write_bytes(b"\xef\xbb\xbfsession.query(A).all()\r\n")
    shutil.copytree(root, original)
    assert main(["prepare", "query", str(root), "--root", str(root), "--diff-out", str(diff)]) == 0
    apply_diff(diff, original)
    for name in ("latin.py", "marked.py"):
        assert b"select(A)" in (root / name).read_bytes()
        assert (original / name).read_bytes() == (root / name).read_bytes()
