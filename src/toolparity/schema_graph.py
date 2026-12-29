"""JSON Schemas as graphs, in which every referenced schema exists only once.

Models that refer to each other cannot be written out as a tree: with ten models that each refer to
four others, the tree would have millions of parts, and a recursive model has no end at all. Here,
such references simply lead to the same node.
"""

import itertools
import json
from collections.abc import Callable, Iterable, Iterator
from typing import Any

Schema = dict[str, Any]
# Keywords that do not affect which values are valid. Everything else is compared, so that a
# keyword this module does not know shows up as a difference instead of being overlooked.
_ANNOTATIONS = {
    *("title", "description", "example", "examples", "deprecated", "readOnly", "writeOnly"),
    *("$schema", "$id", "$comment", "$defs", "definitions", "discriminator", "externalDocs", "xml"),
}
# Keywords that contain other schemas: one, a list, or one for each name.
_ONE = {
    *("items", "additionalProperties", "propertyNames", "contains", "not", "if", "then", "else"),
    *("unevaluatedItems", "unevaluatedProperties", "contentSchema"),
}
_MANY = {"anyOf", "oneOf", "allOf", "prefixItems"}
_NAMED = {"properties", "patternProperties", "dependentSchemas"}
# Formats that Google's OpenAPI generator adds. They repeat what the schema or description says.
_GENERATOR_FORMATS = {"enum", "field-mask"}
LOWER_BOUNDS = {"minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties"}
UPPER_BOUNDS = {"maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties"}
# Values that restrict nothing, which is the same as leaving the keyword out.
_DEFAULTS: Schema = {"minLength": 0, "minItems": 0, "minProperties": 0, "uniqueItems": False}
# The same for keywords that contain a schema, if every value is valid for it.
_OPEN = ("items", "additionalProperties", "propertyNames")
_node_numbers = itertools.count()


class Node:
    """A schema in one consistent form, whose parts are nodes as well.

    The content is worked out when it is first needed, so that a schema can refer to itself.
    """

    def __init__(self, read: Callable[[], Schema], parts: tuple["Node", ...] = ()) -> None:
        self._read: Callable[[], Schema] | None = read
        self._content: Schema | None = None
        self._options: list[Node] | None = None
        self._beside: dict[str, Node] = {}
        self.number = next(_node_numbers)
        # The schemas that this one combines, and all combinations that start with this one.
        self.parts = parts or (self,)
        self.combined: dict[tuple[Node, ...], Node] = {}

    @property
    def content(self) -> Schema:
        if self._content is None:
            if self._read is None:  # Defined as itself, which has no meaning.
                return {"$ref": "#"}
            read, self._read = self._read, None
            self._content = read()
        return self._content

    @property
    def options(self) -> list["Node"]:
        """The alternatives of `anyOf`, each combined with the keywords next to it.

        An alternative that is a choice itself is replaced by its own alternatives.
        """
        if self._options is None:
            self._options = []
            seen, waiting = {self}, [self]
            while waiting:
                node = waiting.pop()
                if "anyOf" not in node.content:
                    self._options.append(node)
                    continue
                shared = {key: value for key, value in node.content.items() if key != "anyOf"}
                for option in node.content["anyOf"]:
                    narrowed = option._narrowed_by(shared) if shared else option
                    if narrowed not in seen:
                        seen.add(narrowed)
                        waiting.append(narrowed)
        return self._options

    def _narrowed_by(self, shared: Schema) -> "Node":
        # The same keywords must lead to the same node, or a union that contains itself never ends.
        return combine([self._beside.setdefault(_identity(shared), _fixed(shared)), self])


def _fixed(content: Schema) -> Node:
    return Node(lambda: content)


ANYTHING = _fixed({})


def _nothing() -> Schema:
    return {"enum": []}


def accepts_nothing(node: Node) -> bool:
    return node.content == _nothing()


def with_children(content: Schema, change: Callable[[Any], Any]) -> Schema:
    """Replace every schema directly inside another one."""
    result = dict(content)
    for key, value in content.items():
        if key in _ONE:
            result[key] = change(value)
        elif key in _MANY and isinstance(value, list):
            result[key] = [change(item) for item in value]
        elif key in _NAMED and isinstance(value, dict):
            result[key] = {name: change(item) for name, item in value.items()}
    return result


def _children(content: Schema) -> list[Node]:
    found: list[Node] = []
    with_children(content, found.append)
    return found


def as_text(value: Any) -> str:
    """JSON text, in which True and 1 differ. For Python they are equal."""
    return json.dumps(value, sort_keys=True, default=str)


def _identity(content: Schema) -> str:
    return as_text(with_children(content, lambda child: child.number))


# --- Reading a document ---------------------------------------------------------------------


class Document:
    """Reads the schemas of one document. Every reference is followed once.

    With `for_requests`, fields that are `readOnly` are left out: only the server sets them, and
    OpenAPI requires them in responses only.
    """

    def __init__(self, root: Schema, *, for_requests: bool = False) -> None:
        self._root = root
        self._for_requests = for_requests
        self._referenced: dict[str, Node] = {}

    def node(self, schema: Any) -> Node:
        # The mark can be next to a reference or in one part of `allOf`, so it is used only now.
        if self._for_requests:
            return transform(self._node(schema), _without_read_only)
        return _copy(self._node(schema), _simplified)

    def _is_ignored(self, key: str, value: Any) -> bool:
        if key == "readOnly" and value is True:
            return not self._for_requests
        return _is_annotation(key)

    def _node(self, schema: Any) -> Node:
        if isinstance(schema, dict) and isinstance(ref := schema.get("$ref"), str):
            others = {key: value for key, value in schema.items() if key != "$ref"}
            if all(self._is_ignored(*other) for other in others.items()):
                return self._target(ref)
            return combine([self._target(ref), self._node(others)])
        return Node(lambda: self._content(schema))

    def _target(self, ref: str) -> Node:
        if ref not in self._referenced:
            schema = self._resolve(ref)
            self._referenced[ref] = Node(
                lambda: {"$ref": ref} if schema is None else self._node(schema).content
            )
        return self._referenced[ref]

    def _resolve(self, ref: str) -> Any:
        """Follow a reference within the document. Anything else stays visible as a reference."""
        if not ref.startswith("#"):
            return None
        target: Any = self._root
        for part in ref.removeprefix("#").split("/")[1:]:
            name = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(target, dict) or name not in target:
                return None
            target = target[name]
        return target

    def _content(self, schema: Any) -> Schema:
        if schema is False:
            return _nothing()
        if not isinstance(schema, dict):
            return {}
        if schema.get("nullable") is True:
            return self._content(_with_null(schema))
        if isinstance(names := schema.get("type"), list):
            return self._content(_one_type_each(schema, names))
        if members := schema.get("allOf"):
            outer = {key: value for key, value in schema.items() if key != "allOf"}
            return combine([self._node(item) for item in [*members, outer]]).content
        # An array of schemas under `items` is how JSON Schema used to write `prefixItems`.
        if isinstance(schema.get("items"), list):
            rest = {k: v for k, v in schema.items() if k not in ("items", "additionalItems")}
            rest["prefixItems"] = schema["items"]
            if "additionalItems" in schema:
                rest["items"] = schema["additionalItems"]
            return self._content(rest)

        result: Schema = {
            key: value if key in _ONE | _MANY | _NAMED else _plain(value)
            for key, value in schema.items()
            if not (self._is_ignored(key, value) or key == "nullable" or value is None)
        }
        # In OpenAPI 3.0 an exclusive bound is a flag next to the bound itself.
        for flag, bound in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
            if isinstance(result.get(flag), bool) and result.pop(flag) and bound in result:
                result[flag] = result.pop(bound)
        if result.get("format") in _GENERATOR_FORMATS:
            del result["format"]
        elif result.get("format") in ("byte", "bytes"):  # OpenAPI 3.0 and the same generator.
            del result["format"]
            result["contentEncoding"] = "base64"
        if "const" in schema:
            result.pop("const", None)
            result["enum"] = [_plain(schema["const"])]
        if "enum" in result:
            result = _with_possible_values(result)
        if "oneOf" in result and "anyOf" not in result and "discriminator" in schema:
            result["anyOf"] = result.pop("oneOf")  # One field decides, so only one can match.
        if "properties" in result or "required" in result:
            result["required"] = sorted(result.get("required", []))
        for key, nothing in _DEFAULTS.items():
            if key in result and result[key] == nothing:
                del result[key]
        return with_children(result, self._node)


def _is_annotation(key: str) -> bool:
    return key in _ANNOTATIONS or key.startswith("x-")


def _plain(value: Any) -> Any:
    """Write 5.0 as 5, which is the same number in JSON."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    return [_plain(item) for item in value] if isinstance(value, list) else value


def _without_read_only(content: Schema) -> Schema:
    result = {key: value for key, value in content.items() if key != "readOnly"}
    fields = result.get("properties", {})
    if hidden := {name for name, field in fields.items() if "readOnly" in field.content}:
        result["properties"] = {n: field for n, field in fields.items() if n not in hidden}
        result["required"] = [name for name in result["required"] if name not in hidden]
    return result


def _split_outer(schema: Schema, *without: str) -> tuple[Schema, Schema]:
    """Separate what is about the field as a whole from what is about one of its types."""
    outer: Schema = {key: schema[key] for key in ("default", "readOnly") if key in schema}
    dropped = {*outer, *without}
    return outer, {key: value for key, value in schema.items() if key not in dropped}


def _with_null(schema: Schema) -> Schema:
    """OpenAPI 3.0 writes `nullable: true` where JSON Schema has a null type."""
    outer, inner = _split_outer(schema, "nullable")
    return {**outer, "anyOf": [_without_null(inner), {"type": "null"}]}


def _one_type_each(schema: Schema, names: list[str]) -> Schema:
    """Write `type: [string, null]` as `anyOf`, which is what pydantic generates."""
    if len(names) == 1:
        return {**schema, "type": names[0]}
    outer, inner = _split_outer(schema, "type")
    if "null" in names:
        inner = _without_null(inner)
    return {
        **outer,
        "anyOf": [{"type": "null"} if n == "null" else {**inner, "type": n} for n in names],
    }


def _without_null(schema: Schema) -> Schema:
    if None not in schema.get("enum", []):
        return schema
    return {**schema, "enum": [value for value in schema["enum"] if value is not None]}


# --- Combining schemas ----------------------------------------------------------------------


def combine(nodes: Iterable[Node]) -> Node:
    """The schema for values that are valid for all of these, as in `allOf`."""
    parts = tuple(dict.fromkeys(part for node in nodes for part in node.parts))
    if len(parts) == 1:
        return parts[0]
    known = parts[0].combined
    if parts not in known:
        known[parts] = Node(lambda: _intersection([part.content for part in parts]), parts)
    return known[parts]


def _intersection(schemas: list[Schema]) -> Schema:
    result: Schema = {}
    # Rules that cannot be merged, two patterns for example. Both are kept in `allOf`, so that a
    # difference stays visible.
    separate: dict[str, Node] = {}
    describe_fields = sum("properties" in s or "additionalProperties" in s for s in schemas)
    prefixes = {
        len(s.get("prefixItems", [])) for s in schemas if s.keys() & {"items", "prefixItems"}
    }

    def keep(rule: Schema) -> None:
        separate.setdefault(_identity(rule), _fixed(rule))

    for schema in schemas:
        for key, value in schema.items():
            current: Any = result.get(key)
            if key == "allOf":
                separate.update({_identity(rule.content): rule for rule in value})
            elif key == "additionalProperties" and describe_fields > 1:
                # It is about the fields of its own part only, not of the combination.
                keep({key: value, "fields": sorted(schema.get("properties", {}))})
            elif key == "items" and len(prefixes) > 1:  # The same for the items of an array.
                keep({key: value, "after": len(schema.get("prefixItems", []))})
            elif key not in result or key == "default":
                result[key] = value
            elif key == "enum":
                result[key] = [item for item in current if is_one_of(item, value)]
            elif current == value:
                continue
            elif key == "properties":
                result[key] = {
                    name: combine([part[name] for part in (current, value) if name in part])
                    for name in {**current, **value}
                }
            elif key == "required":
                result[key] = sorted({*current, *value})
            elif key == "items":
                result[key] = combine([current, value])
            elif key in LOWER_BOUNDS:
                result[key] = max(current, value)
            elif key in UPPER_BOUNDS:
                result[key] = min(current, value)
            elif key == "type":
                if {current, value} != {"integer", "number"}:
                    return _nothing()
                result[key] = "integer"
            else:
                keep({key: value})
    if separate:
        result["allOf"] = list(separate.values())
    return _with_possible_values(result) if "enum" in result else result


def _with_possible_values(schema: Schema) -> Schema:
    """Keep the values of an `enum` that have the right type, which is then implied."""
    result = dict(schema)
    name = result.pop("type", None)
    values = [item for item in result["enum"] if name is None or has_type(item, name)]
    if not values:
        return _nothing()
    result["enum"] = sorted(values, key=as_text)
    return result


def is_one_of(value: Any, values: list[Any]) -> bool:
    return as_text(value) in map(as_text, values)


def has_type(value: Any, name: str) -> bool:
    if isinstance(value, bool) or value is None:
        return name == ("null" if value is None else "boolean")
    if name == "number":
        return isinstance(value, int | float)
    types: dict[str, type] = {"string": str, "integer": int, "array": list, "object": dict}
    return name in types and isinstance(value, types[name])


# --- Changing and comparing graphs ----------------------------------------------------------


def transform(node: Node, change: Callable[[Schema], Schema]) -> Node:
    """A copy of a graph in which the content of every node has been changed."""
    return _copy(_copy(node, change), _simplified)


def _copy(node: Node, change: Callable[[Schema], Schema]) -> Node:
    copies: dict[Node, Node] = {}

    def copy(original: Node) -> Node:
        if original not in copies:
            copies[original] = Node(lambda: with_children(change(original.content), copy))
        return copies[original]

    return copy(node)


def _simplified(content: Schema) -> Schema:
    if "not" in content and content["not"].content == {}:
        return _nothing()
    result = {
        key: value for key, value in content.items() if not (key in _OPEN and value.content == {})
    }
    result = with_any_of(result)
    if "anyOf" in result:
        result["anyOf"] = list(_alternatives(result["anyOf"], set()))
    return result


def with_any_of(content: Schema, *, implied: bool = False) -> Schema:
    """Write `oneOf` as `anyOf` if no value can match two of its options. Then they mean the same.

    Models usually differ in a field such as `kind`. In each pair of them, one has to require it,
    unless a field with only one possible value is `implied` when it is left out.
    """
    if "oneOf" not in content or "anyOf" in content:
        return content
    for one, other in itertools.combinations(content["oneOf"], 2):
        if not (
            _different_values(one.content, other.content)
            or _different_fields(one.content, other.content, implied)
        ):
            return content
    result = dict(content)
    result["anyOf"] = result.pop("oneOf")
    return result


def _different_fields(one: Schema, other: Schema, implied: bool) -> bool:
    if "object" not in (one.get("type"), other.get("type")):
        return False
    required = {*one.get("required", []), *other.get("required", [])}
    fields, others = one.get("properties", {}), other.get("properties", {})
    return any(
        (name in required or (implied and has_one_value(fields[name]) and has_one_value(field)))
        and _different_values(fields[name].content, field.content)
        for name, field in others.items()
        if name in fields
    )


def _different_values(one: Schema, other: Schema) -> bool:
    if "enum" in one and "enum" in other:
        return not any(is_one_of(value, other["enum"]) for value in one["enum"])
    if "enum" in other:
        one, other = other, one
    if "enum" in one:
        return "type" in other and not any(has_type(value, other["type"]) for value in one["enum"])
    types = {one.get("type"), other.get("type")}
    return None not in types and len(types) == 2 and types != {"integer", "number"}


def has_one_value(node: Node) -> bool:
    return len(node.content.get("enum", [])) == 1


def _alternatives(options: list[Node], seen: set[Node]) -> Iterator[Node]:
    """The options of an `anyOf`, including those of others that are directly inside it."""
    for option in options:
        if option not in seen:
            seen.add(option)
            if set(option.content) == {"anyOf"}:
                yield from _alternatives(option.content["anyOf"], seen)
            else:
                yield option


class Groups:
    """Which nodes mean the same, whatever they are called and wherever they are.

    All nodes start in one group. Groups are then divided until the nodes in each of them have the
    same keywords and refer to the same groups.
    """

    def __init__(self, *roots: Node) -> None:
        self._numbers = dict.fromkeys(roots, 0)
        waiting = list(self._numbers)
        while waiting:
            for child in _children(waiting.pop().content):
                if child not in self._numbers:
                    self._numbers[child] = 0
                    waiting.append(child)
        count = 0
        while True:
            texts = {node: self._describe(node.content) for node in self._numbers}
            numbers = {text: number for number, text in enumerate(dict.fromkeys(texts.values()))}
            if len(numbers) == count:
                break
            count = len(numbers)
            self._numbers = {node: numbers[text] for node, text in texts.items()}

    def same(self, one: Node, other: Node) -> bool:
        number = self._numbers.get(one)
        return one is other or (number is not None and number == self._numbers.get(other))

    def same_content(self, one: Schema, other: Schema) -> bool:
        """The same for contents. The answer is no if they lead to nodes outside the groups."""
        known = all(child in self._numbers for child in _children(one) + _children(other))
        return known and self._describe(one) == self._describe(other)

    def _describe(self, content: Schema) -> str:
        """A text that is equal for contents that mean the same."""
        described = with_children(content, self._numbers.__getitem__)
        for key in ("anyOf", "allOf"):  # Neither order nor repetition matters.
            if key in described:
                described[key] = sorted(set(described[key]))
        if "oneOf" in described:
            # Repeating an alternative excludes values that match it.
            described["oneOf"] = sorted(described["oneOf"])
        return as_text(described)


def show(value: Any, limit: int = 40) -> Any:
    """Write out a node or its content for a report, without the parts beyond a limit."""
    left = limit

    def write(item: Any, above: tuple[Node, ...]) -> Any:
        nonlocal left
        if not isinstance(item, Node):
            return with_children(item, lambda child: write(child, above))
        if accepts_nothing(item):
            return False
        if item in above or left <= 0:
            return "…"
        left -= 1
        return write(item.content, (*above, item))

    return write(value, ()) if isinstance(value, Node | dict) else value
