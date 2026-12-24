"""Tests of the links in the pages of the handbook, the changelog and the READMEs, which `mkdocs --strict` lets pass."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HANDBOOK = ROOT / "docs" / "handbook" / "docs"
README = ROOT / "README.md"
TOOL_README = ROOT / "tools" / "kwik-migrate" / "README.md"
OTHERS = [page for page in (README, ROOT / "CHANGELOG.md", TOOL_README) if page.is_file()]
PAGES = [*sorted(HANDBOOK.rglob("*.md")), *OTHERS]

if not HANDBOOK.is_dir():
    pytest.skip("the handbook is not part of this distribution", allow_module_level=True)

FENCED = r"^(?P<indent> *)(?P<fence>`{3,}|~{3,}).*?^(?P=indent)(?P=fence)"
IN_LINE = r"(?<!`)(?P<ticks>`+)(?!`)(?:(?!\n\n).)+?(?<!`)(?P=ticks)(?!`)"
CODE = re.compile(f"{FENCED}|{IN_LINE}", re.MULTILINE | re.DOTALL)
# `[text][label]`, where one space or line end may be between the two, and `[label][]`. `[^1]` is a footnote.
WITH_LABEL = re.compile(r"\]\s?\[(?P<label>[^\]\[^][^\]\[]*)\](?![(:])")
WITHOUT_LABEL = re.compile(r"\[(?P<label>[^\]\[]+)\]\[\]")
DEFINITION = re.compile(r"^ {0,3}\[(?P<label>[^\]\[^][^\]\[]*)\]:\s*\S", re.MULTILINE)


def undefined_labels(text: str) -> list[str]:
    """Return the labels of the reference links of a page that no line of it defines: it shows them as they are."""
    text = CODE.sub(lambda code: code[0].translate({ord("["): "(", ord("]"): ")"}), text)

    def labels(pattern: re.Pattern[str]) -> list[str]:
        return [" ".join(found["label"].lower().split()) for found in pattern.finditer(text)]

    defined = set(labels(DEFINITION))
    return sorted({*labels(WITH_LABEL), *labels(WITHOUT_LABEL)} - defined)


@pytest.mark.parametrize("page", PAGES, ids=lambda page: str(page.relative_to(ROOT)))
def test_every_reference_link_has_its_definition(page: Path) -> None:
    """A link without one is no error for `mkdocs`: the reader sees its brackets."""
    assert undefined_labels(page.read_text("utf-8")) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("the [guide][lost]", ["lost"]),
        ("the [`kwik` guide][lost] and [this][Lost]", ["lost"]),
        ("the [guide]\n[lost page]", ["lost page"]),
        ("the [guide][]", ["guide"]),
        ("the [guide][known] and [Known][]\n\n[known]: https://example.com", []),
        ("- [ ] [guide](page.md) and [one](a.md)[two](b.md)", []),
        ("a value `rows[a][b]`\n\n```python\nrows[a][b]\n```\n", []),
        ("    ```python\n    rows[a][b]\n    ```\n\nthe [guide][lost]", ["lost"]),
        ("a note[^1][^2]", []),
    ],
)
def test_what_counts_as_a_link_without_its_definition(text: str, expected: list[str]) -> None:
    """Code and other links have brackets too."""
    assert undefined_labels(text) == expected
