from collections import Counter
from itertools import permutations
from random import Random

import pytest

import toolparity.compare as compare_module
from toolparity.compare import compare
from toolparity.config import Normalize


def paths(expected, actual, *, subset=False, **options):
    return [
        d.path
        for d in compare_module.compare(expected, actual, Normalize(**options), subset=subset)
    ]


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


def test_large_integers_are_compared_exactly():
    assert paths(1234567890123456789, 1234567890123456788) == ["$"]
    assert paths(2**53 + 1, float(2**53)) == ["$"]
    assert paths(10**400, 1.5, float_tolerance=1) == ["$"]
    assert paths(1234567890123456789, 1234567890123456788, float_tolerance=1) == []


@pytest.mark.parametrize(
    ("whole", "other", "tolerance", "equal"),
    [
        (2**53 + 1, float(2**53), 0.01, False),  # float(2**53 + 1) is 2**53.
        (2**63 - 1, float(2**63), 0.5, False),
        (2**63 - 1, float(2**63), 1, True),
        (10**400, 1.5, 0.01, False),
        (100, 100.004, 0.01, True),
        (100, 100.02, 0.01, False),
        (3, float("inf"), 0.01, False),
        (3, float("nan"), 0.01, False),
    ],
)
def test_a_tolerance_does_not_make_large_ids_equal(whole, other, tolerance, equal):
    expected = [] if equal else ["$.v"]
    for left, right in ((whole, other), (other, whole), (-whole, -other)):
        assert paths({"v": left}, {"v": right}, float_tolerance=tolerance) == expected
    rows = [{"v": whole}, {"v": 0}], [{"v": 0}, {"v": other}]
    assert (paths(*rows, float_tolerance=tolerance, ignore_order=True) == []) == equal


def test_ignore_order_pairs_items_by_what_is_compared():
    left = [{"at": 5, "id": 1}, {"at": 1, "id": 2}]
    right = [{"at": 1, "id": 1}, {"at": 2, "id": 2}]
    assert paths(left, right, ignore_order=True, ignore_fields=["at"]) == []
    actual = [{"a": 1, "id": 2}, {"a": 9, "id": 1}]
    assert paths([{"id": 1}, {"id": 2}], actual, subset=True, ignore_order=True) == []
    # The first item matches both. It must leave the only match of the second one free.
    assert paths([{}, {"id": 1}], [{"id": 1}, {"id": 2}], subset=True, ignore_order=True) == []
    assert paths([1.0, 1.01], [1.018, 1.009], ignore_order=True, float_tolerance=0.0095) == []


def test_ignore_order_still_reports_real_differences_at_their_own_index():
    assert paths([3, 1, 2], [2, 9, 3], ignore_order=True) == ["$[1]"]
    assert paths([1, 1, 2], [1, 2, 2], ignore_order=True) == ["$[1]"]


def test_changed_rows_are_compared_with_their_own_earlier_version():
    left = [{"id": 1, "total": 10}, {"id": 2, "total": 20}, {"id": 3, "total": 30}]
    right = [{"id": 3, "total": 30}, {"id": 2, "total": 21}, {"id": 1, "total": 11}]
    for options in ({}, {"float_tolerance": 0.1}, {"ignore_fields": ["x"]}):
        assert paths(left, right, ignore_order=True, **options) == ["$[0].total", "$[1].total"]
    assert paths(left, right, ignore_order=True, subset=True) == ["$[0].total", "$[1].total"]


def test_an_identifier_outweighs_other_values_that_happen_to_match():
    # The new total of each order is the old total of the other one, or of the next one.
    left = [{"total": 10, "orderId": 1}, {"total": 20, "orderId": 2}]
    swapped = [{"total": 10, "orderId": 2}, {"total": 20, "orderId": 1}]
    assert paths(left, swapped, ignore_order=True) == ["$[0].total", "$[1].total"]
    shifted = [{"total": 30, "orderId": 2}, {"total": 20, "orderId": 1}]
    assert paths(left, shifted, ignore_order=True) == ["$[0].total", "$[1].total"]


def test_rows_are_recognised_by_nested_and_unnamed_identifiers():
    left = [{"order": {"ref": "a", "n": 1}}, {"order": {"ref": "b", "n": 1}}]
    right = [{"order": {"ref": "b", "n": 2}}, {"order": {"ref": "a", "n": 3}}]
    assert paths(left, right, ignore_order=True) == ["$[0].order.n", "$[1].order.n"]


def test_unordered_lists_are_equal_exactly_if_some_order_makes_them_equal():
    random = Random(1)
    choices = [None, 0, 1, 1.005, 1.01, True, "a", [], [1, 2], [2, 1], {"b": 1}, {"b": None}]

    def row():
        return {key: random.choice(choices) for key in "abc" if random.random() < 0.7}

    verdicts = set()
    for _ in range(1500):
        options = Normalize(
            ignore_order=True,
            float_tolerance=random.choice([None, 0.006]),
            null_equals_missing=random.choice([None, False]),
            ignore_fields=random.choice([[], ["b"], ["a.b"]]),
        )
        subset = random.random() < 0.5
        left = [row() for _ in range(random.randint(1, 4))]
        right = [dict(random.choice([item, row()])) for item in left]
        random.shuffle(right)
        equal = any(
            not any(compare(a, b, options, subset=subset) for a, b in zip(left, order, strict=True))
            for order in permutations(right)
        )
        assert (compare(left, right, options, subset=subset) == []) is equal, (left, right)
        verdicts.add(equal)
    assert verdicts == {True, False}


@pytest.mark.parametrize(
    "options",
    [{}, {"float_tolerance": 0.01}, {"subset": True}],
    ids=["exact", "tolerance", "subset"],
)
def test_the_work_for_large_lists_that_differ_everywhere_is_limited(options, monkeypatch):
    calls = Counter()

    def count(name):
        original = getattr(compare_module, name)

        def counted(*args, **kwargs):
            calls[name] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(compare_module, name, counted)

    count("compare")
    count("_equal")
    size = 200
    left = [{"tenant": "a", "id": n, "total": n * 7} for n in range(size)]
    right = [row | {"total": row["total"] + 0.5} for row in reversed(left)]
    found = paths(left, right, ignore_order=True, **options)
    assert {path.rpartition(".")[2] for path in found} == {"total"}
    assert len(found) == size
    # Counting work instead of time gives the same result on every computer. Comparing two rows
    # in full takes four calls, and only a few rows for each row may need that.
    assert calls["compare"] <= 10 * size
    assert calls["_equal"] <= 4 * size**2

    calls.clear()
    same = [{"tenant": "a", "id": 0, "total": 1}] * size
    assert paths(same, same[: size // 2] + right[: size // 2], ignore_order=True, **options)
    assert calls["compare"] <= 10 * size
    assert calls["_equal"] <= 4 * size**2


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


@pytest.mark.parametrize("options", [{"float_tolerance": 0.1}, {"subset": True}])
@pytest.mark.parametrize("change", [0, 1])
def test_the_work_for_lists_inside_lists_does_not_multiply_with_every_level(
    options, change, monkeypatch
):
    calls = 0
    original = compare_module.compare

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(compare_module, "compare", counted)
    levels = 12
    left, right = [1], [1 + change]
    for _ in range(levels):
        left, right = [left], [right]
    subset = options.get("subset", False)
    settings = {key: value for key, value in options.items() if key != "subset"}
    found = counted(left, right, Normalize(ignore_order=True, **settings), subset=subset)
    assert [difference.path for difference in found] == ["$" + "[0]" * (levels + 1)] * change
    assert calls <= 2 * levels + 4
