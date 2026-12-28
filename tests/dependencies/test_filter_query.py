"""Tests for filter query dependency parsing."""

from __future__ import annotations

import pytest
from fastapi.exceptions import RequestValidationError

from kwik.dependencies.filter_query import _filters
from kwik.exceptions import BadRequestError


class TestFilters:
    """Test cases for the _filters function."""

    async def test_filters_both_parameters_provided(self) -> None:
        """Test that both filter_key and value provided returns correct dict."""
        result = await _filters(filter_key="name", value="john")
        assert result == {"name": "john"}

    async def test_filters_both_parameters_none(self) -> None:
        """Test that both None parameters return empty dict."""
        result = await _filters(filter_key=None, value=None)
        assert result == {}

    async def test_filters_empty_string_filter_key(self) -> None:
        """Test that empty string filter_key with value returns correct dict."""
        result = await _filters(filter_key="", value="john")
        assert result == {"": "john"}

    async def test_filters_empty_string_value(self) -> None:
        """Test that filter_key with empty string value returns correct dict."""
        result = await _filters(filter_key="name", value="")
        assert result == {"name": ""}

    async def test_filters_both_empty_strings(self) -> None:
        """Test that both empty string parameters return correct dict."""
        result = await _filters(filter_key="", value="")
        assert result == {"": ""}

    async def test_filters_no_parameters(self) -> None:
        """Test that default parameters (None, None) return empty dict."""
        result = await _filters()
        assert result == {}

    @pytest.mark.parametrize(
        ("filter_key", "value", "expected"),
        [
            ("status", "active", {"status": "active"}),
            ("type", "user", {"type": "user"}),
            ("category", "premium", {"category": "premium"}),
            ("age", "25", {"age": "25"}),
            ("id", "123", {"id": "123"}),
        ],
    )
    async def test_filters_various_valid_combinations(
        self,
        filter_key: str,
        value: str,
        expected: dict[str, str],
    ) -> None:
        """Test various valid filter_key and value combinations."""
        result = await _filters(filter_key=filter_key, value=value)
        assert result == expected

    @pytest.mark.parametrize(
        ("filter_key", "value", "missing"),
        [
            (None, "any_value", "filter_key"),
            (None, "", "filter_key"),
            ("any_key", None, "value"),
            ("", None, "value"),
        ],
    )
    async def test_half_a_pair_is_refused_as_a_missing_parameter(
        self, filter_key: str | None, value: str | None, missing: str
    ) -> None:
        """Whoever sends one of the two believes to filter, and got every row."""
        with pytest.raises(RequestValidationError) as caught:
            await _filters(filter_key=filter_key, value=value)

        (error,) = caught.value.errors()
        assert (error["type"], error["loc"]) == ("missing", ("query", missing))

    @pytest.mark.parametrize("reserved", ["skip", "limit", "sort", "search", "context", "self"])
    async def test_the_name_of_a_parameter_of_a_list_is_no_filter(self, reserved: str) -> None:
        """A route hands the filters on as keywords, where it would be a second value for the parameter."""
        with pytest.raises(BadRequestError, match=f"^Invalid filter field '{reserved}'$"):
            await _filters(filter_key=reserved, value="1")

    async def test_filters_special_characters_in_values(self) -> None:
        """Test filter_key and value with special characters."""
        result = await _filters(filter_key="search_query", value="user@example.com")
        assert result == {"search_query": "user@example.com"}

        result = await _filters(filter_key="tag", value="high-priority")
        assert result == {"tag": "high-priority"}

        result = await _filters(filter_key="path", value="/api/v1/users")
        assert result == {"path": "/api/v1/users"}
