import json
from typing import Any

import pytest
from mcp_types import Tool

from toolparity.config import Mapping, Normalize
from toolparity.schema import (
    canonical,
    compare_tool_versions,
    compare_with_operation,
    find_operation,
)


def tool(properties: dict[str, Any], required=(), output=None) -> Tool:
    return Tool(
        name="t",
        input_schema={"type": "object", "properties": properties, "required": list(required)},
        output_schema=output,
    )


def codes(openapi, tool_, **mapping):
    entry = Mapping.model_validate(
        {"name": "m", "rest": {"path": "/a/{id}"}, "mcp": {"tool": "t"}} | mapping
    )
    operation = find_operation(openapi, entry.rest)
    findings = compare_with_operation(openapi, operation, tool_, entry, entry.normalize)
    return [(finding.code, finding.path) for finding in findings]


OPENAPI = {
    "paths": {
        "/a/{item_id}": {
            "parameters": [{"$ref": "#/components/parameters/Id"}],
            "get": {
                "parameters": [
                    {"in": "query", "name": "size", "schema": {"$ref": "#/components/schemas/S"}},
                    {"in": "header", "name": "authorization", "schema": {"type": "string"}},
                ],
                "responses": {},
            },
        }
    },
    "components": {
        "parameters": {
            "Id": {
                "in": "path",
                "name": "id",
                "required": True,
                "schema": {"type": "integer", "title": "Id", "minimum": 1},
            }
        },
        "schemas": {"S": {"type": "string", "enum": ["s", "l"], "description": "size"}},
    },
}
ID = {"type": "integer", "minimum": 1}


def test_equivalent_schemas_match_despite_references_titles_and_enum_order():
    assert codes(OPENAPI, tool({"id": ID, "size": {"enum": ["l", "s"]}}, ["id"])) == []


def test_every_kind_of_input_difference_is_reported():
    assert codes(OPENAPI, tool({"id": {"type": "integer"}, "principal": {"type": "object"}})) == [
        ("required", "arguments.id"),
        ("argument_schema", "arguments.id"),
        ("extra_argument", "arguments.principal"),
        ("missing_argument", "arguments.size"),
    ]


def test_intentional_differences_can_be_ignored():
    subject = tool({"id": ID, "trace": {"type": "string"}}, ["id"])
    assert codes(OPENAPI, subject, schema_ignore=["trace", "size"]) == []


def changes(old: Tool, new: Tool):
    result = compare_tool_versions(old, new)
    return [finding.path for finding in result.breaking], len(result.compatible)


def test_breaking_input_changes():
    old = tool({"id": ID, "gone": {}}, ["id"])
    new = tool({"id": {"type": "integer", "minimum": 5}, "added": {}}, ["id", "added"])
    assert changes(old, new) == (["arguments.id", "arguments.gone", "arguments.added"], 0)


def test_compatible_input_changes():
    old = tool({"id": ID, "size": {"enum": ["s"]}}, ["id"])
    new = tool({"id": {"type": "integer"}, "size": {"enum": ["s", "l"]}, "added": {}})
    assert changes(old, new) == ([], 4)


def test_output_changes():
    def output(**properties):
        return {"type": "object", "properties": properties}

    old = tool({}, output=output(id={"type": "integer"}, gone={"type": "string"}))
    new = tool({}, output=output(id={"type": "string"}, added={"type": "string"}))
    assert changes(old, new) == (["output.id", "output.gone"], 1)


def test_recursive_schemas_terminate():
    node = {"type": "object", "properties": {"child": {"$ref": "#/$defs/Node"}}}
    schema = {"$defs": {"Node": node}, "$ref": "#/$defs/Node"}
    recursive = Tool(name="t", input_schema=schema)
    assert changes(recursive, recursive) == ([], 0)


STRING, NULL = {"type": "string"}, {"type": "null"}


@pytest.mark.parametrize(
    ("left", "right"),
    [
        # OpenAPI 3.0 and JSON Schema write optional values differently.
        ({**STRING, "nullable": True}, {"anyOf": [STRING, NULL]}),
        ({**STRING, "nullable": False}, STRING),
        ({"type": ["string", "null"], "maxLength": 5},
         {"anyOf": [{**STRING, "maxLength": 5}, NULL]}),
        ({"type": ["string"]}, STRING),
        ({"nullable": True, "anyOf": [STRING, {"type": "integer"}]},
         {"anyOf": [STRING, {"type": "integer"}, NULL]}),
        ({**STRING, "nullable": True, "enum": ["a", None]}, {"anyOf": [{"enum": ["a"]}, NULL]}),
        ({"nullable": True, "allOf": [STRING], "default": "x"},
         {"anyOf": [STRING, NULL], "default": "x"}),
        ({"type": "integer", "minimum": 0, "exclusiveMinimum": True},
         {"type": "integer", "exclusiveMinimum": 0}),
        ({"type": "integer", "minimum": 0, "exclusiveMinimum": False},
         {"type": "integer", "minimum": 0}),
        # Every part of allOf applies.
        ({"allOf": [STRING, {"maxLength": 5}]}, {**STRING, "maxLength": 5}),
        ({"type": "array", "items": [STRING, {"type": "integer"}], "additionalItems": False},
         {"type": "array", "prefixItems": [STRING, {"type": "integer"}], "items": False}),
        ({"type": "array", "items": {}, "uniqueItems": False, "minItems": 0}, {"type": "array"}),
        ({"type": "object", "additionalProperties": True, "x-order": 1}, {"type": "object"}),
        ({"allOf": [{"minimum": 1}, {"minimum": 3}], "type": "integer"},
         {"type": "integer", "minimum": 3}),
        ({"allOf": [{"type": "object", "properties": {"a": STRING}, "required": ["a"]},
                    {"type": "object", "properties": {"b": STRING}, "required": ["b"]}]},
         {"type": "object", "properties": {"a": STRING, "b": STRING}, "required": ["a", "b"]}),
    ],
)  # fmt: skip
def test_different_spellings_of_one_schema(left, right):
    assert canonical(left, {}) == canonical(right, {})


def test_parts_of_all_of_that_cannot_be_combined_stay_visible():
    both = canonical({"allOf": [{"pattern": "^a"}, {"pattern": "b$"}]}, {})
    assert both != canonical({"pattern": "^a"}, {})
    assert both == canonical({"allOf": [{"pattern": "^a"}, {"pattern": "b$"}]}, {})


INTEGER, OPTIONAL = {"type": "integer"}, {"anyOf": [STRING, NULL]}
OBJECT = {"type": "object", "properties": {"a": STRING}, "required": ["a"]}


@pytest.mark.parametrize(
    ("narrow", "wide"),
    [
        ({**STRING, "pattern": "^a"}, STRING),
        ({**STRING, "maxLength": 3}, {**STRING, "maxLength": 5}),
        (INTEGER, {"type": "number"}),
        ({"enum": ["a"]}, STRING),
        ({"enum": ["a"]}, {"enum": ["a", "b"]}),
        (STRING, OPTIONAL),
        (STRING, {}),
        ({"type": "array", "items": INTEGER}, {"type": "array", "items": {"type": "number"}}),
        (OBJECT, {**OBJECT, "required": []}),
        (OBJECT, {**OBJECT, "properties": {"a": OPTIONAL, "b": STRING}}),
    ],
)
def test_only_changes_that_reject_earlier_values_are_breaking(narrow, wide):
    assert changes(tool({"x": narrow}), tool({"x": wide})) == ([], 1)
    assert changes(tool({"x": wide}), tool({"x": narrow})) == (["arguments.x"], 0)


def test_a_changed_default_is_breaking():
    old, new = {**INTEGER, "default": 10}, {**INTEGER, "default": 100}
    assert changes(tool({"x": old}), tool({"x": new})) == (["arguments.x"], 0)


def dictionary(value):
    return {"type": "object", "additionalProperties": value}


def listed(items):
    return {"type": "array", "items": items}


def pair(*items):
    return {"type": "array", "prefixItems": list(items), "minItems": 2, "maxItems": 2}


def rest_with(argument=None, output=None):
    """An OpenAPI document with one optional argument, `x`, and a response."""
    parameters = [{"in": "query", "name": "x", "schema": argument}] if argument else []
    content = {"application/json": {"schema": output}} if output else {}
    operation = {"parameters": parameters, "responses": {"200": {"content": content}}}
    return {"paths": {"/a/{id}": {"get": operation}}}


@pytest.mark.parametrize(
    ("one", "other"),
    [
        (dictionary(INTEGER), dictionary(STRING)),
        (dictionary(INTEGER), {"type": "object"}),
        (pair(INTEGER, STRING), pair(STRING, STRING)),
        (listed([INTEGER, STRING]), listed([STRING, STRING])),
        (listed(dictionary(INTEGER)), listed(dictionary(STRING))),
        ({**OBJECT, "additionalProperties": INTEGER}, {**OBJECT, "additionalProperties": STRING}),
        ({"anyOf": [dictionary(INTEGER), NULL]}, {"anyOf": [dictionary(STRING), NULL]}),
        ({"oneOf": [STRING, INTEGER], "anyOf": [{}]}, {"oneOf": [STRING, NULL], "anyOf": [{}]}),
        ({"enum": [0, 1]}, {"enum": [False, True]}),
        ({"$ref": "#/components/schemas/Missing"}, {"$ref": "other.json#/Order"}),
        ({"$ref": "#/components/schemas/Missing"}, STRING),
    ],
)  # fmt: skip
def test_a_different_type_is_noticed_everywhere(one, other):
    for left, right in ((one, other), (other, one)):
        assert codes(rest_with(left), tool({"x": right})) == [("argument_schema", "arguments.x")]
        [(code, _)] = codes(rest_with(output=left), tool({}, output=right))
        assert code == "output_schema"
        assert changes(tool({}, output=left), tool({}, output=right))[0] != []
    # At least one direction rejects earlier values. Both do unless one is a wider type.
    breaking = [
        changes(tool({"x": left}), tool({"x": right}))[0]
        for left, right in ((one, other), (other, one))
    ]
    assert ["arguments.x"] in breaking


@pytest.mark.parametrize(
    "keyword",
    [{"propertyNames": {"enum": ["a"]}}, {"maxProperties": 3}, {"not": OBJECT}, {"madeUp": 1}],
)
def test_a_keyword_that_only_one_schema_has_is_a_difference(keyword):
    plain, limited = dictionary(INTEGER), dictionary(INTEGER) | keyword
    assert codes(rest_with(plain), tool({"x": limited})) == [("argument_schema", "arguments.x")]
    assert changes(tool({"x": plain}), tool({"x": limited})) == (["arguments.x"], 0)
    # Without a limit more values are accepted, but nobody can say that of an unknown keyword.
    relaxed = ([], 1) if "madeUp" not in keyword else (["arguments.x"], 0)
    assert changes(tool({"x": limited}), tool({"x": plain})) == relaxed


@pytest.mark.parametrize("group", ["$ref", "anyOf", "allOf"])
def test_keywords_next_to_a_group_apply_as_well(group):
    text = {"type": "string", "minLength": 1}
    schema = {"$ref": "#/$defs/T"} if group == "$ref" else {group: [text]}

    def with_limit(number):
        properties = {"x": {**schema, "minLength": number}}
        return tool({}).model_copy(
            update={"input_schema": {"properties": properties, "$defs": {"T": text}}}
        )

    assert changes(with_limit(5), with_limit(3)) == ([], 1)
    assert changes(with_limit(3), with_limit(5)) == (["arguments.x"], 0)
    # The limit of the group itself is the stricter one here.
    assert canonical(with_limit(0).input_schema["properties"]["x"], {"$defs": {"T": text}}) in (
        text,
        {"anyOf": [text]},
    )


def test_a_type_that_contradicts_some_enum_values():
    root = {}
    assert canonical({"allOf": [{"enum": ["a", 0]}, STRING]}, root) == {"enum": ["a"]}
    text, number = ({"allOf": [{"enum": ["a", 0]}, kind]} for kind in (STRING, INTEGER))
    assert changes(tool({"x": text}), tool({"x": number})) == (["arguments.x"], 0)


CLOSED = {**OBJECT, "additionalProperties": False}


@pytest.mark.parametrize(
    ("narrow", "wide"),
    [
        (dictionary(INTEGER), dictionary({"type": "number"})),
        (dictionary(INTEGER), {"type": "object"}),
        (CLOSED, OBJECT),
        (CLOSED, {**OBJECT, "additionalProperties": INTEGER}),
        (pair(INTEGER, STRING), pair({"type": "number"}, STRING)),
        (pair(INTEGER, STRING), {"type": "array"}),
    ],
)
def test_wider_dictionaries_and_tuples_are_compatible(narrow, wide):
    assert changes(tool({"x": narrow}), tool({"x": wide})) == ([], 1)
    assert changes(tool({"x": wide}), tool({"x": narrow})) == (["arguments.x"], 0)


def test_naming_a_field_is_breaking_if_it_changes_its_type():
    def fields(**properties):
        return {**dictionary(INTEGER), "properties": properties, "required": []}

    old, same, different = fields(a=STRING), fields(a=STRING, b=INTEGER), fields(a=STRING, b=STRING)
    assert changes(tool({"x": old}), tool({"x": same})) == ([], 1)
    assert changes(tool({"x": old}), tool({"x": different})) == (["arguments.x"], 0)
    assert changes(tool({}, output=old), tool({}, output=same)) == ([], 1)
    assert changes(tool({}, output=old), tool({}, output=different)) == (["output.b"], 0)


@pytest.mark.parametrize(
    ("wrap", "path"),
    [
        (lambda schema: schema, "output.a"),
        (listed, "output[].a"),
        (dictionary, "output.*.a"),
        (lambda schema: {"properties": {"m": {"anyOf": [schema, NULL]}}}, "output.m.a"),
    ],
    ids=["object", "list", "dictionary", "optional"],
)  # fmt: skip
def test_an_output_field_that_can_be_missing(wrap, path):
    always, maybe = wrap(OBJECT), wrap({**OBJECT, "required": []})
    assert changes(tool({}, output=always), tool({}, output=maybe)) == ([path], 0)
    assert changes(tool({}, output=maybe), tool({}, output=always)) == ([], 1)
    assert codes(rest_with(output=always), tool({}, output=maybe)) == [("output_schema", path)]
    assert codes(rest_with(output=maybe), tool({}, output=always)) == [("output_schema", path)]


def test_a_field_that_can_be_null_can_also_be_missing_unless_configured_otherwise():
    nullable = {**OBJECT, "properties": {"a": OPTIONAL}}
    openapi, subject = rest_with(output=nullable), tool({}, output={**nullable, "required": []})
    entry = Mapping.model_validate({"name": "m", "rest": {"path": "/a/{id}"}, "mcp": {"tool": "t"}})
    operation = find_operation(openapi, entry.rest)
    for setting, count in ((None, 0), (False, 1)):
        options = Normalize(null_equals_missing=setting)
        assert len(compare_with_operation(openapi, operation, subject, entry, options)) == count


def test_renamed_and_ignored_output_fields():
    openapi = rest_with(output={"type": "array", "items": OBJECT | {"required": ["a"]}})
    renamed = {"type": "object", "properties": {"b": STRING}, "required": ["b"]}
    subject = tool({}, output={"type": "array", "items": renamed})
    assert codes(openapi, subject) != []
    assert codes(openapi, subject, normalize={"rename_mcp_fields": {"b": "a"}}) == []
    assert codes(openapi, subject, normalize={"ignore_fields": ["a", "b"]}) == []


def test_parts_of_all_of_that_forbid_other_fields_are_not_merged():
    parts = {"allOf": [CLOSED, {"type": "object", "properties": {"b": STRING}}]}
    merged = {"type": "object", "properties": {"a": STRING, "b": STRING}, "required": ["a"]}
    assert canonical(parts, {}) != canonical({**merged, "additionalProperties": False}, {})
    assert canonical(parts, {}) != canonical(merged, {})
    # Such parts must not get in the way of renaming.
    assert codes(rest_with(output=parts), tool({}, output=parts)) == []


def document(defs, name, output=None):
    """An OpenAPI document and a tool that use the same definitions."""
    text = json.dumps(defs)
    openapi = rest_with({"$ref": f"#/$defs/{name}"}, {"$ref": f"#/$defs/{name}"})
    return openapi | {"$defs": json.loads(text)}


def recursive_tool(defs, schema):
    return Tool(
        name="t",
        input_schema={"type": "object", "properties": {"x": schema}, "$defs": defs},
        output_schema={**schema, "$defs": defs},
    )


def tree(name, value=INTEGER, wrap=lambda ref: {"type": "array", "items": ref}, **more):
    ref = {"$ref": f"#/$defs/{name}"}
    return {
        "type": "object",
        "properties": {"value": value, "next": wrap(ref), **more},
        "required": ["value"],
    }


@pytest.mark.parametrize(
    "wrap",
    [
        lambda ref: {"type": "array", "items": ref},
        lambda ref: {"anyOf": [ref, NULL]},
        lambda ref: {"type": "object", "additionalProperties": ref},
        lambda ref: {"type": "array", "prefixItems": [ref, STRING]},
    ],
    ids=["list", "optional", "dictionary", "tuple"],
)
def test_recursive_types_match_whatever_they_are_called(wrap):
    rest = document({"Tree-Output": tree("Tree-Output", wrap=wrap)}, "Tree-Output")
    defs = {"Tree": tree("Tree", wrap=wrap)}
    # FastMCP writes the outermost level out, and refers to the definition below it.
    for schema in ({"$ref": "#/$defs/Tree"}, defs["Tree"]):
        assert codes(rest, recursive_tool(defs, schema)) == []
        for other in ({"$ref": "#/$defs/Tree"}, defs["Tree"]):
            assert changes(recursive_tool(defs, schema), recursive_tool(defs, other)) == ([], 0)


def test_a_difference_inside_a_recursive_type_is_found():
    rest = document({"T": tree("T")}, "T")
    different = {"Tree": tree("Tree", value=STRING)}
    ref = {"$ref": "#/$defs/Tree"}
    assert codes(rest, recursive_tool(different, ref)) == [
        ("argument_schema", "arguments.x"),
        ("output_schema", "output.value"),
    ]
    # The same at the top, but not below it.
    top = tree("Tree")
    assert codes(rest, recursive_tool(different, top)) == [
        ("argument_schema", "arguments.x"),
        ("output_schema", "output.next[]"),
    ]
    # The list contains texts and lists, not only lists.
    json_like = {"J": {"anyOf": [STRING, {"type": "array", "items": {"$ref": "#/$defs/J"}}]}}
    only_lists = {"J": {"type": "array", "items": {"$ref": "#/$defs/J"}}}
    assert codes(document(json_like, "J"), recursive_tool(only_lists, {"$ref": "#/$defs/J"})) != []


def test_mutually_recursive_types_and_nested_unions():
    def defs(a, b):
        return {
            a: tree(a, wrap=lambda _: {"anyOf": [{"$ref": f"#/$defs/{b}"}, NULL]}),
            b: {"anyOf": [STRING, {"type": "array", "items": {"$ref": f"#/$defs/{a}"}}]},
        }

    for first, second in (("A", "Q"), ("B", "P")):
        subject = recursive_tool(defs("Q", "P"), {"$ref": f"#/$defs/{second}"})
        assert codes(document(defs("A", "B"), first), subject) == []
        other = "P" if second == "Q" else "Q"
        assert (
            codes(
                document(defs("A", "B"), first),
                recursive_tool(defs("Q", "P"), {"$ref": f"#/$defs/{other}"}),
            )
            != []
        )


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"value": {"type": "number"}}, ([], 1)),
        ({"extra": STRING}, ([], 1)),
        ({"value": STRING}, (["arguments.x"], 0)),
        ({"wrap": lambda ref: ref}, (["arguments.x"], 0)),
        ({"wrap": lambda ref: {"type": "array", "items": {"anyOf": [ref, NULL]}}}, ([], 1)),
    ],
)
def test_changes_of_a_recursive_argument(change, expected):
    def subject(schema):
        ref = {"$ref": "#/$defs/T"}
        return tool({"x": ref}).model_copy(
            update={"input_schema": {"properties": {"x": ref}, "$defs": {"T": schema}}}
        )

    old, new = subject(tree("T")), subject(tree("T", **change))
    assert changes(old, new) == expected
    if expected[1]:
        assert changes(new, old) == (["arguments.x"], 0)


def test_a_rule_next_to_a_recursive_reference_is_kept():
    def nested(limit):
        ref = {"$ref": "#/$defs/T", "minProperties": limit}
        return {"T": tree("T", wrap=lambda _: {"type": "array", "items": ref})}

    ref = {"$ref": "#/$defs/T"}
    assert codes(document(nested(1), "T"), recursive_tool(nested(1), ref)) == []
    assert codes(document(nested(1), "T"), recursive_tool(nested(2), ref)) != []
    # A type that is defined as itself has no meaning, but must not cause an endless loop.
    assert codes(document({"T": ref}, "T"), recursive_tool({"T": ref}, ref)) == []


CAT = {"properties": {"kind": {"const": "cat", "default": "cat"}, "a": INTEGER}, "type": "object"}
DOG = {"properties": {"kind": {"const": "dog", "default": "dog"}, "a": INTEGER}, "type": "object"}


def test_a_field_with_one_possible_value_need_not_be_required_by_both():
    def union(*required):
        return {"oneOf": [{**kind, "required": [*required]} for kind in (CAT, DOG)]}

    # FastMCP requires the discriminator and FastAPI does not.
    for wrap in (lambda schema: schema, listed, dictionary):
        rest = rest_with(wrap(union("a")), wrap(union("a")))
        same = wrap(union("a", "kind"))
        assert codes(rest, tool({"x": same}, output=same)) == []
        different = wrap(union("kind"))
        assert len(codes(rest, tool({"x": different}, output=different))) == 2
    # Two values are a choice, which a caller has to know about.
    choice = {"properties": {"kind": {"enum": ["cat", "dog"]}}, "type": "object"}
    assert codes(rest_with(choice), tool({"x": {**choice, "required": ["kind"]}})) != []
    # In a new version of a tool it is still a change.
    assert changes(tool({"x": union("a")}), tool({"x": union("a", "kind")})) == (["arguments.x"], 0)


@pytest.mark.parametrize(
    ("rest", "mcp", "same"),
    [
        ({"type": "string", "enum": ["a"], "format": "enum"}, {"enum": ["a"]}, True),
        ({"type": "string", "format": "field-mask"}, STRING, True),
        ({"type": "string", "format": "bytes"}, {**STRING, "contentEncoding": "base64"}, True),
        ({"type": "string", "format": "byte"}, {**STRING, "contentEncoding": "base64"}, True),
        ({"type": "string", "format": "bytes"}, STRING, False),
        ({"type": "string", "format": "date-time"}, STRING, False),
    ],
)
def test_formats_of_openapi_generators(rest, mcp, same):
    found = codes(rest_with(rest, rest), tool({"x": mcp}, output=mcp))
    assert len(found) == (0 if same else 2)


def test_types_that_exclude_each_other_accept_nothing():
    assert canonical({"allOf": [STRING, INTEGER]}, {}) == canonical(False, {})
    assert canonical({"allOf": [{"enum": [1]}, {"enum": [True, 1]}]}, {}) == {"enum": [1]}
