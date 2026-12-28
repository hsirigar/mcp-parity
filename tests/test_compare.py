import pytest

from mcp_parity.compare import compare
from mcp_parity.config import Normalize


def paths(expected, actual, *, subset=False, **options):
    return [d.path for d in compare(expected, actual, Normalize(**options), subset=subset)]


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
        ({"total": 5}, {"total": 5.0}),
        ({"a": 1, "note": None}, {"a": 1}),
    ],
)
def test_equal_meaning(left, right):
    assert paths(left, right) == []
    assert paths(right, left) == []


@pytest.mark.parametrize(
    ("left", "right"),
    [(1, "1"), (1, True), (0, False), (0, None), ([], None), ("", None), ({}, [])],
)
def test_different_types_are_different(left, right):
    assert paths({"v": left}, {"v": right}) == ["$.v"]
    assert paths({"v": right}, {"v": left}) == ["$.v"]


def test_nested_paths_and_list_lengths():
    assert paths({"items": [{"q": 1}, {"q": 2}]}, {"items": [{"q": 1}, {"q": 3}]}) == [
        "$.items[1].q"
    ]
    assert paths([1, 2], [1]) == ["$"]


def test_null_can_be_distinguished_from_missing():
    assert paths({"a": None}, {}, null_equals_missing=False) == ["$.a"]


def test_order_and_tolerance_are_opt_in():
    assert paths([1, 2], [2, 1]) != []
    assert paths([{"id": 2}, {"id": 1}], [{"id": 1}, {"id": 2}], ignore_order=True) == []
    assert paths(1.0, 1.004) != []
    assert paths(1.0, 1.004, float_tolerance=0.01) == []


def test_ignored_fields_match_by_name_or_path_suffix():
    left = {"at": 1, "order": {"at": 1, "id": 1}}
    right = {"at": 2, "order": {"at": 2, "id": 1}}
    assert paths(left, right, ignore_fields=["at"]) == []
    assert paths(left, right, ignore_fields=["order.at"]) == ["$.at"]


def test_subset_allows_extra_fields_but_not_wrong_or_missing_ones():
    actual = {"id": 1, "extra": True, "items": [{"a": 1, "b": 2}]}
    assert paths({"id": 1, "items": [{"a": 1}]}, actual, subset=True) == []
    assert paths({"id": 2}, actual, subset=True) == ["$.id"]
    assert paths({"missing": 1}, actual, subset=True) == ["$.missing"]
    assert paths({"extra": None}, actual, subset=True) == ["$.extra"]
