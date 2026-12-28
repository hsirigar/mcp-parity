"""Semantic comparison of normalized values."""

import json
import math
import re
from dataclasses import dataclass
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
        if options.ignore_order:
            expected, actual = _sorted(expected), _sorted(actual)
        return [
            difference
            for index, (left, right) in enumerate(zip(expected, actual, strict=True))
            for difference in compare(left, right, options, subset=subset, path=f"{path}[{index}]")
        ]
    if _equal(expected, actual, options.float_tolerance or 0):
        return []
    return [Difference(path, _describe(expected, actual), expected, actual)]


def _sorted(items: list[Any]) -> list[Any]:
    return sorted(items, key=lambda item: json.dumps(item, sort_keys=True, default=str))


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _equal(left: Any, right: Any, tolerance: float) -> bool:
    if _is_number(left) and _is_number(right):
        return math.isclose(left, right, rel_tol=0, abs_tol=tolerance)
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
