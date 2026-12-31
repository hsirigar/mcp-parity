"""Semantic comparison of normalized values."""

import json
import math
import re
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Hashable, Iterable, Iterator
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from toolparity.config import Normalize

_INDEX = re.compile(r"\[\d*\]")
# Names of fields that usually identify a row, such as `id`, `order_id`, and `orderId`.
_IDENTIFIER = re.compile(r"(?i:(^|[-_])(id|uuid|key)$)|[a-z](Id|ID|Uuid|UUID|Key)$")
# A value that this many pairs of rows have in common says little about which rows belong together.
_MAX_PAIRS_PER_VALUE = 10_000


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


def without_indexes(path: str) -> str:
    return _INDEX.sub("", path)


def new_names(fields: Iterable[str], rename: dict[str, str]) -> dict[str, str]:
    """The name of every field of one object after renaming.

    Two fields never get the same name, because one of their values would be lost. Those that
    would keep their own names instead, so that a comparison sees both.
    """
    names = {field: rename.get(field, field) for field in fields}
    while len(set(names.values())) < len(names):
        uses = Counter(names.values())
        names = {field: name if uses[name] == 1 else field for field, name in names.items()}
    return names


def is_ignored(path: str, ignore: list[str]) -> bool:
    """`updated_at` matches at any depth; `customer.updated_at` matches that suffix."""
    parts = without_indexes(path).split(".")[1:]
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
        known: Compared = {}
        if options.ignore_order:
            pairs, known = _pair_rows(expected, actual, options, subset, path)
        return [
            difference
            for left, right in pairs
            for difference in (
                known[left, right]
                if (left, right) in known
                else compare(
                    expected[left], actual[right], options, subset=subset, path=f"{path}[{left}]"
                )
            )
        ]
    if _equal(expected, actual, options.float_tolerance or 0):
        return []
    return [Difference(path, _describe(expected, actual), expected, actual)]


# --- Lists in any order ---------------------------------------------------------------------


Leaves = dict[tuple[str, ...], Any]
# The differences between pairs of rows, by their positions.
Compared = dict[tuple[int, int], list[Difference]]


def _pair_rows(
    expected: list[Any], actual: list[Any], options: Normalize, subset: bool, path: str
) -> tuple[list[tuple[int, int]], Compared]:
    """Decide which rows of two unordered lists to compare with each other.

    Rows without differences come first, because they decide whether the lists are equal. The
    others are paired by what they have in common, so that a report names what changed in a row.

    Comparisons that this takes are returned too. Repeating them would multiply the work with every
    level of lists inside lists.
    """
    known: Compared = {}
    left_leaves = [dict(_leaves(row, options, path)) for row in expected]
    right_leaves = [dict(_leaves(row, options, path)) for row in actual]
    if subset or options.float_tolerance:

        def same(left: int, right: int) -> bool:
            # Most rows differ in some plain value, which is much faster to find out.
            others, tolerance = right_leaves[right], options.float_tolerance or 0
            for at, value in left_leaves[left].items():
                if not isinstance(value, list) and not _equal(
                    value, others.get(at, MISSING), tolerance
                ):
                    return False
            if (left, right) not in known:
                known[left, right] = compare(
                    expected[left], actual[right], options, subset=subset, path=f"{path}[{left}]"
                )
            return not known[left, right]

        paired = _match(_sorted_indexes(expected), _sorted_indexes(actual), same)
    else:
        paired = {}
        rights: defaultdict[Hashable, deque[int]] = defaultdict(deque)
        for right, row in enumerate(actual):
            rights[_frozen(row, options, path)].append(right)
        for left, row in enumerate(expected):
            if candidates := rights.get(_frozen(row, options, path)):
                paired[left] = candidates.popleft()

    taken = set(paired.values())
    paired |= _most_alike(
        {left: row for left, row in enumerate(left_leaves) if left not in paired},
        {right: row for right, row in enumerate(right_leaves) if right not in taken},
        options,
        path,
    )
    return sorted(paired.items()), known


def _leaves(
    value: Any, options: Normalize, path: str, at: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], Any]]:
    """The plain values and lists of a row that are compared, without nulls."""
    if isinstance(value, dict):
        for key, item in value.items():
            child = f"{path}.{key}"
            if not is_ignored(child, options.ignore_fields):
                yield from _leaves(item, options, child, (*at, str(key)))
    elif value is not None:
        yield at, value


def _frozen(value: Any, options: Normalize, path: str) -> Hashable:
    """A hashable form. Without a tolerance it is equal if `compare` finds no difference."""
    if isinstance(value, dict):
        fields = ((key, item, f"{path}.{key}") for key, item in value.items())
        return "object", frozenset(
            (key, _frozen(item, options, child))
            for key, item, child in fields
            if not is_ignored(child, options.ignore_fields)
            and (item is not None or options.null_equals_missing is False)
        )
    if isinstance(value, list):
        items = [_frozen(item, options, path) for item in value]
        return "array", frozenset(Counter(items).items()) if options.ignore_order else tuple(items)
    # 5 and 5.0 are equal, but 1 and true are not.
    return "number" if _is_number(value) else type(value).__name__, value


def _sorted_indexes(items: list[Any]) -> list[int]:
    keys = [json.dumps(item, sort_keys=True, default=str) for item in items]
    return sorted(range(len(items)), key=keys.__getitem__)


def _match(lefts: list[int], rights: list[int], same: Callable[[int, int], bool]) -> dict[int, int]:
    """Pair as many equal rows as possible.

    With a tolerance or a subset, a row can equal several others that do not equal each other, so
    taking the first one is not enough. This is maximum bipartite matching. Rows at the same
    position are tried first, which makes the usual case fast.
    """
    left_of: dict[int, int] = {}
    right_of: dict[int, int] = {}
    exhausted: set[int] = set()  # Rows that a failed search has shown to lead nowhere.
    position = dict(zip(lefts, rights, strict=True))
    for start in lefts:
        reached_from: dict[int, int] = {}
        queue = deque([start])
        end: int | None = None
        while queue and end is None:
            left = queue.popleft()
            for right in (position[left], *rights):
                if right in reached_from or right in exhausted or not same(left, right):
                    continue
                reached_from[right] = left
                if right not in left_of:
                    end = right
                    break
                queue.append(left_of[right])
        if end is None:
            exhausted.update(reached_from)
        while end is not None:  # Shift every pair on the way to the free row.
            left = reached_from[end]
            previous = right_of.get(left)
            left_of[end], right_of[left] = left, end
            end = previous
    return right_of


def _most_alike(
    lefts: dict[int, Leaves], rights: dict[int, Leaves], options: Normalize, path: str
) -> dict[int, int]:
    """Pair rows that differ by the values they share, and the rest in order.

    A shared value counts for more if few rows have it, if its field also connects many other
    rows, and if the field is named like an identifier. An unchanged id therefore outweighs a
    total that happens to equal the total of another row.
    """
    left_rows = _rows_by_value(lefts, options, path)
    right_rows = _rows_by_value(rights, options, path)
    shared = [value for value in left_rows if value in right_rows]
    connects = Counter(at for at, _ in shared)
    scores: defaultdict[tuple[int, int], float] = defaultdict(float)
    for at, value in shared:
        with_left, with_right = left_rows[at, value], right_rows[at, value]
        pairs = len(with_left) * len(with_right)
        if pairs > _MAX_PAIRS_PER_VALUE:
            continue
        weight = connects[at] / pairs
        if at and _IDENTIFIER.search(at[-1]):
            weight *= 2
        for left in with_left:
            for right in with_right:
                scores[left, right] += weight

    paired: dict[int, int] = {}
    free = dict.fromkeys(rights)
    for left, right in sorted(scores, key=lambda pair: (-scores[pair], pair)):
        if left not in paired and right in free:
            paired[left] = right
            del free[right]
    return paired | dict(zip((left for left in lefts if left not in paired), free, strict=True))


def _rows_by_value(
    rows: dict[int, Leaves], options: Normalize, path: str
) -> dict[tuple[tuple[str, ...], Hashable], list[int]]:
    index: defaultdict[tuple[tuple[str, ...], Hashable], list[int]] = defaultdict(list)
    for row, leaves in rows.items():
        for at, value in leaves.items():
            index[at, _frozen(value, options, ".".join((path, *at)))].append(row)
    return index


# --- Single values --------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _equal(left: Any, right: Any, tolerance: float) -> bool:
    if _is_number(left) and _is_number(right):
        # Python compares integers and floats exactly. Converting an integer to a float would make
        # neighbouring 64-bit ids equal, with or without a tolerance.
        if left == right or not tolerance:
            return bool(left == right)
        if isinstance(left, float) and isinstance(right, float):
            return math.isclose(left, right, rel_tol=0, abs_tol=tolerance)
        try:
            return abs(Fraction(left) - Fraction(right)) <= tolerance
        except (OverflowError, ValueError):  # Infinity or NaN.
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
