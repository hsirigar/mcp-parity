"""Semantic comparison of normalized values."""

import json
import math
import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Any

from mcp_parity.config import Normalize

_INDEX = re.compile(r"\[\d+\]")


class _Missing:
    def __repr__(self) -> str:
        return "(missing)"


MISSING = _Missing()


@dataclass(frozen=True)
class Difference:
    path: str
    message: str
    expected: Any
    actual: Any


def is_ignored(path: str, ignore: list[str]) -> bool:
    """`updated_at` matches at any depth; `customer.updated_at` matches that suffix."""
    parts = _INDEX.sub("", path).split(".")[1:]
    return any(parts[-len(entry.split(".")) :] == entry.split(".") for entry in ignore if parts)


def compare(
    expected: Any, actual: Any, options: Normalize, *, subset: bool = False, path: str = "$"
) -> list[Difference]:
    """List the differences. With `subset`, extra object fields in `actual` are allowed."""
    if is_ignored(path, options.ignore_fields):
        return []
    if options.null_equals_missing is not False:
        expected = None if expected is MISSING else expected
        actual = None if actual is MISSING else actual

    if isinstance(expected, dict) and isinstance(actual, dict):
        keys = [*expected, *([] if subset else [key for key in actual if key not in expected])]
        return [
            difference
            for key in keys
            for difference in compare(
                expected.get(key, MISSING),
                actual.get(key, MISSING),
                options,
                subset=subset,
                path=f"{path}.{key}",
            )
        ]
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            message = f"has {len(actual)} item(s) instead of {len(expected)}"
            return [Difference(path, message, expected, actual)]
        pairs = [(index, index) for index in range(len(expected))]
        if options.ignore_order:

            @cache
            def same(left: int, right: int) -> bool:
                item = f"{path}[{left}]"
                return not compare(expected[left], actual[right], options, subset=subset, path=item)

            pairs = _pair_up(_sorted_indexes(expected), _sorted_indexes(actual), same)
        return [
            difference
            for left, right in pairs
            for difference in compare(
                expected[left], actual[right], options, subset=subset, path=f"{path}[{left}]"
            )
        ]
    if _equal(expected, actual, options.float_tolerance or 0):
        return []
    return [Difference(path, _describe(expected, actual), expected, actual)]


def _sorted_indexes(items: list[Any]) -> list[int]:
    keys = [json.dumps(item, sort_keys=True, default=str) for item in items]
    return sorted(range(len(items)), key=keys.__getitem__)


def _pair_up(
    lefts: list[int], rights: list[int], same: Callable[[int, int], bool]
) -> list[tuple[int, int]]:
    """Pair as many equal items as possible, and the remaining ones with each other.

    Sorting alone is not enough: ignored fields, tolerances, and fields that only one side has
    all affect the order. This is maximum bipartite matching. Items at the same position are
    tried first, which makes the usual case fast.
    """
    left_of: dict[int, int] = {}
    right_of: dict[int, int] = {}
    position = dict(zip(lefts, rights, strict=True))
    for start in lefts:
        reached_from: dict[int, int] = {}
        queue = deque([start])
        end: int | None = None
        while queue and end is None:
            left = queue.popleft()
            for right in (position[left], *rights):
                if right in reached_from or not same(left, right):
                    continue
                reached_from[right] = left
                if right not in left_of:
                    end = right
                    break
                queue.append(left_of[right])
        while end is not None:  # Shift every pair on the way to the free item.
            left = reached_from[end]
            previous = right_of.get(left)
            left_of[end], right_of[left] = left, end
            end = previous
    unpaired = iter(sorted(right for right in rights if right not in left_of))
    return [
        (left, right_of[left] if left in right_of else next(unpaired)) for left in sorted(lefts)
    ]


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _equal(left: Any, right: Any, tolerance: float) -> bool:
    if _is_number(left) and _is_number(right):
        # Python compares integers and floats exactly. Converting to float first would make
        # neighbouring 64-bit ids equal.
        if left == right or not tolerance:
            return bool(left == right)
        if isinstance(left, int) and isinstance(right, int):
            return abs(left - right) <= tolerance
        try:
            return math.isclose(left, right, rel_tol=0, abs_tol=tolerance)
        except OverflowError:  # An integer too large for a float.
            return False
    # `True == 1` in Python, but not in JSON.
    return type(left) is type(right) and bool(left == right)


def _describe(expected: Any, actual: Any) -> str:
    if actual is MISSING or (actual is None and expected is not None):
        return "is missing or null"
    if expected is MISSING or expected is None:
        return "is unexpected"
    if type(expected) is not type(actual) and not (_is_number(expected) and _is_number(actual)):
        return f"is {_type_name(actual)} instead of {_type_name(expected)}"
    return "has a different value"


def _type_name(value: Any) -> str:
    names = {dict: "an object", list: "an array", str: "a string", bool: "a boolean"}
    return names.get(type(value), "a number" if _is_number(value) else type(value).__name__)
