"""Tests for sorting query dependency parsing."""

from __future__ import annotations

import pytest

from kwik.dependencies.sorting_query import _parse_sorting_query
from kwik.exceptions import BadRequestError


class TestParseSortingQuery:
    """Test cases for the _parse_sorting_query function."""

    async def test_parse_sorting_query_none_input(self) -> None:
        """Test that None input returns empty list."""
        result = await _parse_sorting_query(None)
        assert result == []

    async def test_parse_sorting_query_empty_string(self) -> None:
        """Test that empty string returns empty list."""
        result = await _parse_sorting_query("")
        assert result == []

    async def test_parse_sorting_query_single_field_no_direction(self) -> None:
        """Test single field without direction defaults to asc."""
        result = await _parse_sorting_query("id")
        assert result == [("id", "asc")]

    async def test_parse_sorting_query_single_field_asc(self) -> None:
        """Test single field with explicit asc direction."""
        result = await _parse_sorting_query("id:asc")
        assert result == [("id", "asc")]

    async def test_parse_sorting_query_single_field_desc(self) -> None:
        """Test single field with desc direction."""
        result = await _parse_sorting_query("id:desc")
        assert result == [("id", "desc")]

    async def test_parse_sorting_query_multiple_fields_mixed(self) -> None:
        """Test multiple fields with mixed directions."""
        result = await _parse_sorting_query("id:desc,name,created_at:asc")
        expected = [("id", "desc"), ("name", "asc"), ("created_at", "asc")]
        assert result == expected

    async def test_parse_sorting_query_multiple_fields_all_desc(self) -> None:
        """Test multiple fields all with desc direction."""
        result = await _parse_sorting_query("id:desc,name:desc")
        expected = [("id", "desc"), ("name", "desc")]
        assert result == expected

    async def test_parse_sorting_query_multiple_fields_no_direction(self) -> None:
        """Test multiple fields without directions default to asc."""
        result = await _parse_sorting_query("id,name,created_at")
        expected = [("id", "asc"), ("name", "asc"), ("created_at", "asc")]
        assert result == expected

    @pytest.mark.parametrize(
        ("sorting", "refused"),
        [
            ("-name", "-name"),
            ("+name", "+name"),
            ("name:DESC", "name:DESC"),
            ("name:descending", "name:descending"),
            ("creation-time", "creation-time"),
            ("name:asc:desc", "name:asc:desc"),
            ("name desc", "name desc"),
            (":desc", ":desc"),
            ("id:desc, name:wrong ,created_at:asc", "name:wrong"),
        ],
    )
    async def test_a_part_that_is_no_field_with_a_direction_is_refused(self, sorting: str, refused: str) -> None:
        """What was read as something else before, such as `-name` as ascending, is an error that names the part."""
        with pytest.raises(BadRequestError) as caught:
            await _parse_sorting_query(sorting)

        assert caught.value.detail == f"Invalid sorting '{refused}'"

    @pytest.mark.parametrize("sorting", ["id:desc, name,", " id:desc ,name", ",id:desc,,name"])
    async def test_spaces_and_empty_parts_are_passed_over(self, sorting: str) -> None:
        """A space after a comma, or a comma too many, says nothing else than the list without it."""
        assert await _parse_sorting_query(sorting) == [("id", "desc"), ("name", "asc")]

    @pytest.mark.parametrize(
        "field_name",
        [
            "simple_field",
            "field_with_underscores",
            "field123",
            "field_123_test",
            "a",
            "Field",
            "FIELD",
        ],
    )
    async def test_parse_sorting_query_various_field_names(self, field_name: str) -> None:
        """Test various valid field names."""
        result = await _parse_sorting_query(f"{field_name}:desc")
        assert result == [(field_name, "desc")]

    @pytest.mark.parametrize(
        ("sorting_string", "expected"),
        [
            ("field1:asc,field2:desc,field3", [("field1", "asc"), ("field2", "desc"), ("field3", "asc")]),
            ("a:desc,b:asc,c:desc,d", [("a", "desc"), ("b", "asc"), ("c", "desc"), ("d", "asc")]),
            ("single", [("single", "asc")]),
            ("single:desc", [("single", "desc")]),
        ],
    )
    async def test_parse_sorting_query_parametrized_cases(
        self,
        sorting_string: str,
        expected: list[tuple[str, str]],
    ) -> None:
        """Test various sorting string combinations."""
        result = await _parse_sorting_query(sorting_string)
        assert result == expected

    async def test_parse_sorting_query_regex_boundary_cases(self) -> None:
        """Test regex pattern edge cases."""
        result = await _parse_sorting_query("field1,field2:asc,field3:desc")
        expected = [("field1", "asc"), ("field2", "asc"), ("field3", "desc")]
        assert result == expected

    async def test_parse_sorting_query_complex_field_names(self) -> None:
        """Test complex but valid field names."""
        result = await _parse_sorting_query("user_id:desc,created_at_timestamp:asc,status_code")
        expected = [
            ("user_id", "desc"),
            ("created_at_timestamp", "asc"),
            ("status_code", "asc"),
        ]
        assert result == expected
