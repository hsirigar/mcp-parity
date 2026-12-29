import json
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from jsonschema import Draft202012Validator
from mcp_types import Tool

from toolparity.config import Mapping, Normalize
from toolparity.schema import (
    compare_tool_versions,
    compare_with_operation,
    find_operation,
    fitting_path,
    requires_body,
)
from toolparity.schema_graph import Document, Groups


def tool(properties: dict[str, Any], required=(), output=None) -> Tool:
    return Tool(
        name="t",
        input_schema={"type": "object", "properties": properties, "required": list(required)},
        output_schema=output,
    )


def same(left, right, defs=None) -> bool:
    """Whether two schemas mean the same."""
    nodes = [Document({"$defs": defs or {}}).node(schema) for schema in (left, right)]
    return Groups(*nodes).same(*nodes)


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


TEXT = {"type": "string"}
# An API that describes every table separately and has one tool for all of them.
PER_TABLE = {
    "paths": {
        "/api/shop/tables": {"get": {"responses": {}}},
        "/api/shop/tables/orders": {
            "get": {
                "parameters": [{"in": "query", "name": "limit", "schema": {"type": "integer"}}],
                "responses": {},
            },
            "post": {"requestBody": {"required": True, "content": {}}, "responses": {}},
        },
    }
}
ANY_TABLE = "/api/{service}/tables/{table}"
ONE_TABLE = {"path": ANY_TABLE, "openapi_path": "/api/shop/tables/orders"}
TABLE_ARGS = {"service": TEXT, "table": TEXT, "limit": {"type": "integer"}}


def test_one_tool_can_be_compared_with_an_address_that_has_fixed_parts():
    def compared(properties, required=("service", "table"), **rest):
        return codes(PER_TABLE, tool(properties, required), rest=ONE_TABLE | rest)

    assert compared(TABLE_ARGS) == []
    # OpenAPI says nothing about these two, but every address contains them.
    assert compared(TABLE_ARGS, ["service"]) == [("required", "arguments.table")]
    without = {name: schema for name, schema in TABLE_ARGS.items() if name != "table"}
    assert compared(without, ["service"]) == [("missing_argument", "arguments.table")]
    # Everything else is compared as usual, and arg_names applies.
    assert compared(TABLE_ARGS | {"limit": TEXT}) == [("argument_schema", "arguments.limit")]
    renamed = {"db": TEXT, "table": TEXT, "limit": {"type": "integer"}}
    assert compared(renamed, ["db", "table"], arg_names={"db": "service"}) == []


def test_arguments_that_openapi_does_not_describe_are_mentioned():
    entry = Mapping.model_validate({"name": "m", "rest": ONE_TABLE, "mcp": {"tool": "t"}})
    operation = find_operation(PER_TABLE, entry.rest)
    subject, notes = tool(TABLE_ARGS, ["service", "table"]), []
    compare_with_operation(PER_TABLE, operation, subject, entry, entry.normalize, notes=notes)
    assert "'service', 'table'" in notes[0]


def test_an_address_with_fixed_parts_is_used_only_if_the_contract_names_it():
    general = Mapping.model_validate(
        {"name": "m", "rest": {"path": ANY_TABLE, "method": "POST"}, "mcp": {"tool": "t"}}
    ).rest
    assert find_operation(PER_TABLE, general) is None
    assert not requires_body(PER_TABLE, general)
    assert fitting_path(PER_TABLE, general) == "/api/shop/tables/orders"
    assert fitting_path(PER_TABLE, general.model_copy(update={"method": "DELETE"})) is None
    assert requires_body(PER_TABLE, general.model_copy(update=ONE_TABLE))


def test_advice_about_fastapi_is_given_only_for_a_fastapi_app():
    def hint(schemas):
        openapi = {**OPENAPI, "components": {**OPENAPI["components"], "schemas": schemas}}
        entry = Mapping.model_validate(
            {"name": "m", "rest": {"path": "/a/{id}"}, "mcp": {"tool": "t"}}
        )
        subject = tool({"id": ID, "size": schemas["S"], "principal": TEXT}, ["id"])
        operation = find_operation(openapi, entry.rest)
        [finding] = compare_with_operation(openapi, operation, subject, entry, entry.normalize)
        return finding.hint

    size = {"S": {"type": "string", "enum": ["s", "l"]}}
    assert "FastAPI" not in hint(size) and "FastMCP" not in hint(size)
    assert "schema_ignore" in hint(size)
    assert "Depends" in hint(size | {"HTTPValidationError": {"type": "object"}})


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
    assert changes(old, new) == (["output.gone", "output.id"], 1)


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
        ({"type": "array", "items": {"not": {}}}, {"type": "array", "items": False}),
        ({"type": "number", "minimum": 1.0, "enum": [2.0]}, {"minimum": 1, "enum": [2]}),
        ({"allOf": [{"minimum": 1}, {"minimum": 3}], "type": "integer"},
         {"type": "integer", "minimum": 3}),
        ({"allOf": [{"type": "object", "properties": {"a": STRING}, "required": ["a"]},
                    {"type": "object", "properties": {"b": STRING}, "required": ["b"]}]},
         {"type": "object", "properties": {"a": STRING, "b": STRING}, "required": ["a", "b"]}),
    ],
)  # fmt: skip
def test_different_spellings_of_one_schema(left, right):
    assert same(left, right)


def test_parts_of_all_of_that_cannot_be_combined_stay_visible():
    both = {"allOf": [{"pattern": "^a"}, {"pattern": "b$"}]}
    assert not same(both, {"pattern": "^a"})
    assert same(both, both)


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
        ({"enum": [0, "a"]}, {"enum": [False, "a"]}),
        ({"enum": [1, "a"]}, {"enum": [True, "a"]}),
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
    x = with_limit(0).input_schema["properties"]["x"]
    assert same(x, {"anyOf": [text]} if group == "anyOf" else text, {"T": text})


def test_a_type_that_contradicts_some_enum_values():
    assert same({"allOf": [{"enum": ["a", 0]}, STRING]}, {"enum": ["a"]})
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


def test_outputs_are_not_compared_if_the_data_is_not():
    openapi = rest_with(output=STRING)
    subject = tool({}, output=INTEGER)
    assert codes(openapi, subject) == [("output_schema", "output")]
    assert codes(openapi, subject, normalize={"compare_data": False}) == []
    # An output schema can still be required, and arguments are still compared.
    strict = {"normalize": {"compare_data": False}, "require_output_schema": True}
    assert codes(openapi, tool({}), **strict) == [("missing_output_schema", "output")]
    assert codes(openapi, tool({"x": STRING}, output=INTEGER), **strict) == [
        ("extra_argument", "arguments.x")
    ]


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
    # Renaming must not hide a field that already has the new name.
    both = {"type": "object", "properties": {"a": INTEGER, "b": STRING}, "required": ["a", "b"]}
    names = {"rename_mcp_fields": {"b": "a"}}
    found = codes(openapi, tool({}, output={"type": "array", "items": both}), normalize=names)
    assert sorted(found) == [("output_schema", "output[].a"), ("output_schema", "output[].b")]
    # A path leads through lists without mentioning them, as it does for responses.
    texts, numbers = (
        {"properties": {"rows": listed({"properties": {"a": kind}})}} for kind in (STRING, INTEGER)
    )
    openapi, subject = rest_with(output=texts), tool({}, output=numbers)
    assert codes(openapi, subject) == [("output_schema", "output.rows[].a")]
    assert codes(openapi, subject, normalize={"ignore_fields": ["rows.a"]}) == []


def test_parts_of_all_of_that_forbid_other_fields_are_not_merged():
    parts = {"allOf": [CLOSED, {"type": "object", "properties": {"b": STRING}}]}
    merged = {"type": "object", "properties": {"a": STRING, "b": STRING}, "required": ["a"]}
    assert not same(parts, {**merged, "additionalProperties": False})
    assert not same(parts, merged)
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
        ("output_schema", "output.next[].value"),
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


def exchanging(content):
    """An OpenAPI document with an operation that receives and returns the same."""
    operation = {
        "requestBody": {"content": content, "required": True},
        "responses": {"200": {"content": content}},
    }
    return {"paths": {"/a/{id}": {"post": operation}}}


def exchanged(openapi, kind):
    """The differences from a tool that receives and returns a field `a` of this kind."""
    output = {"type": "object", "properties": {"a": kind}, "required": ["a"]}
    rest = {"method": "POST", "path": "/a/{id}"}
    return codes(openapi, tool({"a": kind}, ["a"], output=output), rest=rest)


@pytest.mark.parametrize(
    ("media_type", "read"),
    [
        ("application/json; charset=utf-8", True),
        ("Application/JSON", True),
        ("application/hal+json", True),
        ("application/vnd.api+json;version=1", True),
        ("application/*", True),
        ("*/*", True),
        ("text/plain", False),
        ("application/json-seq", False),
        ("application/xml", False),
    ],
)
def test_json_is_recognised_by_every_name_of_its_media_type(media_type, read):
    openapi = exchanging({media_type: {"schema": OBJECT}})
    different = [("argument_schema", "arguments.a"), ("output_schema", "output.a")]
    assert (exchanged(openapi, INTEGER) == different) is read
    assert (exchanged(openapi, STRING) == []) is read


@pytest.mark.parametrize("media_type", ["application/json; v=1", "application/hal+json", "*/*"])
def test_the_plain_name_of_json_is_preferred(media_type):
    other = {"type": "object", "properties": {"a": INTEGER}, "required": ["a"]}
    content = {media_type: {"schema": other}, "application/json": {"schema": OBJECT}}
    assert exchanged(exchanging(content), STRING) == []


PATCHES = {"type": "array", "items": {"type": "object", "properties": {"op": STRING}}}


@pytest.mark.parametrize("name", ["application/merge-patch+json", "application/hal+json", "*/*"])
@pytest.mark.parametrize("version", ["", "; charset=utf-8"])
def test_the_fields_are_preferred_to_a_json_patch(name, version):
    # In this order, as huma writes them.
    content = {
        f"application/json-patch+json{version}": {"schema": PATCHES},
        name: {"schema": OBJECT},
    }
    assert exchanged(exchanging(content), STRING) == []
    assert exchanged(exchanging(content), INTEGER) != []


def test_an_endpoint_that_accepts_only_a_json_patch():
    operation = {
        "requestBody": {"content": {"application/json-patch+json": {"schema": PATCHES}}},
        "responses": {},
    }
    rest = {"method": "PATCH", "path": "/a/{id}", "body_arg": "changes"}
    openapi = {"paths": {"/a/{id}": {"patch": operation}}}
    assert codes(openapi, tool({"changes": PATCHES}), rest=rest) == []
    assert codes(openapi, tool({"changes": STRING}), rest=rest) == [
        ("argument_schema", "arguments.changes")
    ]


def sending(properties, required=(), components=None, tool_required=(), **arguments):
    """The differences between a tool and an operation with these body fields."""
    body = {"type": "object", "properties": properties, "required": list(required)}
    operation = {"requestBody": {"content": {"application/json": {"schema": body}}}}
    openapi = {"paths": {"/a/{id}": {"post": operation}}, "components": components or {}}
    rest = {"method": "POST", "path": "/a/{id}"}
    return codes(openapi, tool(arguments, tool_required), rest=rest)


READ_ONLY = {"readOnly": True}


@pytest.mark.parametrize(
    "field",
    [
        {**STRING, **READ_ONLY},
        {**OPTIONAL, **READ_ONLY},
        {"type": ["string", "null"], **READ_ONLY},
        {**STRING, "nullable": True, **READ_ONLY},
        {"$ref": "#/components/schemas/Text", **READ_ONLY},
        {"$ref": "#/components/schemas/Stamp"},
        {"allOf": [{"$ref": "#/components/schemas/Text"}], **READ_ONLY},
    ],
)
def test_a_field_that_only_the_server_sets_is_not_missing_from_the_tool(field):
    schemas = {"Text": STRING, "Stamp": {**STRING, **READ_ONLY}}

    def found(fields, required=(), **arguments):
        return sending(fields, required, {"schemas": schemas}, title=STRING, **arguments)

    fields = {"title": STRING, "at": field}
    # OpenAPI requires such a field in responses only.
    assert found(fields) == found(fields, ["at"]) == []
    # A tool that accepts it lets clients supply what REST leaves to the server.
    assert found(fields, at=STRING) == [("extra_argument", "arguments.at")]
    # Unless both come from the same model.
    assert found(fields, at={**STRING, **READ_ONLY}) == []
    assert found({"title": STRING, "at": {**STRING, "readOnly": False}}) == [
        ("missing_argument", "arguments.at")
    ]


def test_an_argument_that_only_the_tool_marks_as_read_only_is_still_reported():
    owner = {**STRING, **READ_ONLY}
    assert sending({"title": STRING}, title=STRING, owner=owner) == [
        ("extra_argument", "arguments.owner")
    ]
    assert sending({"owner": INTEGER}, owner=owner) == [("argument_schema", "arguments.owner")]


def test_read_only_fields_of_nested_and_inherited_models():
    def user(**fields):
        return {"type": "object", "properties": fields, "required": sorted(fields)}

    marked = {**INTEGER, **READ_ONLY}
    people = {"type": "array", "items": user(name=STRING, id=marked)}
    assert sending({"people": people}, people={"type": "array", "items": user(name=STRING)}) == []
    with_id = {"type": "array", "items": user(name=STRING, id=INTEGER)}
    assert sending({"people": people}, people=with_id) == [("argument_schema", "arguments.people")]
    # The mark and the requirement can be in different parts.
    inherited = {"allOf": [user(name=STRING, id=INTEGER), {"properties": {"id": marked}}]}
    assert sending({"owner": inherited}, owner=user(name=STRING)) == []


def test_a_path_parameter_is_not_replaced_by_a_read_only_field_of_the_same_name():
    operation = {
        "parameters": [{"in": "path", "name": "id", "required": True, "schema": INTEGER}],
        "requestBody": {
            "content": {
                "application/json": {
                    "schema": {"type": "object", "properties": {"id": {**STRING, **READ_ONLY}}}
                }
            }
        },
    }
    openapi = {"paths": {"/a/{id}": {"put": operation}}}
    rest = {"method": "PUT", "path": "/a/{id}"}
    assert codes(openapi, tool({"id": INTEGER}, ["id"]), rest=rest) == []


def test_the_fields_of_an_optional_body():
    order = {
        "type": "object",
        "properties": {"sku": STRING, "note": OPTIONAL, "units": {**INTEGER, "default": 1}},
        "required": ["sku", "note"],
    }
    units = {**INTEGER, "default": 1}

    def found(body, required=(), **fields):
        operation = {"requestBody": {"content": {"application/json": {"schema": body}}}}
        subject = tool({"sku": STRING, "note": OPTIONAL, "units": units} | fields, required)
        rest = {"method": "POST", "path": "/a/{id}"}
        return codes({"paths": {"/a/{id}": {"post": operation}}}, subject, rest=rest)

    for body in ({"anyOf": [order, NULL]}, {**order, "nullable": True}):
        # Without the body no field is needed. A tool says that with null or by not requiring it.
        assert found(body) == found(body, sku=OPTIONAL) == []
        assert found(body, ["sku"]) == [("required", "arguments.sku")]
        assert found(body, sku=INTEGER) == [("argument_schema", "arguments.sku")]
        # Null means something else for a field that allows it, or that has a default.
        assert found(body, note=STRING) == [("argument_schema", "arguments.note")]
        nullable = {"anyOf": [INTEGER, NULL]}
        assert found(body, units=nullable) == [("argument_schema", "arguments.units")]
    # Many documents do not say that a body is required, so only a body that can be null counts.
    assert found(order, ["sku", "note"]) == []
    assert found(order, ["note"], sku=OPTIONAL) == [
        ("required", "arguments.sku"),
        ("argument_schema", "arguments.sku"),
    ]


def test_types_that_exclude_each_other_accept_nothing():
    assert same({"allOf": [STRING, INTEGER]}, False)
    assert same({"allOf": [{"enum": [1]}, {"enum": [True, 1]}]}, {"enum": [1]})


def linked(count, **last):
    """Models that each refer to the next four. The last one can have other fields."""

    def model(number):
        refs = [{"$ref": f"#/$defs/M{(number + step) % count}"} for step in range(1, 5)]
        links = {f"link{n}": {"anyOf": [ref, NULL]} for n, ref in enumerate(refs)}
        return {
            "type": "object",
            "properties": {"id": INTEGER, **links, **(last if number == count - 1 else {})},
            "required": ["id"],
        }

    return {f"M{number}": model(number) for number in range(count)}


FIRST = {"$ref": "#/$defs/M0"}


def test_models_that_refer_to_each_other_are_read_once(monkeypatch):
    """Written out in full, 12 of them already have millions of parts."""
    followed = []
    resolve = Document._resolve
    monkeypatch.setattr(
        Document, "_resolve", lambda self, ref: followed.append(ref) or resolve(self, ref)
    )
    subject = recursive_tool(linked(60), FIRST)
    assert codes(document(linked(60), "M0"), subject) == []
    assert changes(subject, subject) == ([], 0)
    # For the input and output of REST, the tool, and both versions of the tool. Only the first
    # model is read again, once for each interface, to find its read-only fields.
    assert len(followed) == 60 * 8 + 2


def test_a_change_far_down_in_linked_models_is_reported_once_and_briefly():
    old = recursive_tool(linked(30), FIRST)
    wider, other = (recursive_tool(linked(30, id=kind), FIRST) for kind in ({}, STRING))
    result = compare_tool_versions(old, other)
    [argument, output] = result.breaking
    assert output.path.endswith(".id")
    assert (output.expected, output.actual) == (INTEGER, STRING)
    for view, kind in ((argument.expected, INTEGER), (argument.actual, STRING)):
        text = json.dumps(view)
        assert (text.count('"id"'), json.dumps({"id": kind}) in text) == (1, True)
        assert len(text) < 500
    assert compare_tool_versions(old, wider).compatible == ["Argument 'x' accepts more values."]
    # An argument that only one side has is written out, but not in full.
    [removed] = compare_tool_versions(old, tool({}, output=old.output_schema)).breaking
    assert (removed.path, len(json.dumps(removed.expected)) < 5000) == ("arguments.x", True)


def test_a_report_shows_only_what_differs():
    def order(**more):
        item = {"type": "object", "properties": {"id": INTEGER, "sku": STRING, **more}}
        return {"type": "object", "properties": {"id": INTEGER, "items": listed(item)}}

    [finding] = compare_tool_versions(
        tool({"x": order(count=INTEGER)}), tool({"x": order(count=STRING, note=STRING)})
    ).breaking
    fields = ({"count": INTEGER}, {"count": STRING, "note": STRING})
    assert (finding.expected, finding.actual) == tuple(
        {"properties": {"items": {"items": {"properties": part}}}} for part in fields
    )
    many = [
        tool({"x": {"properties": {f"f{n}": kind for n in range(50)}}})
        for kind in (INTEGER, STRING)
    ]
    [finding] = compare_tool_versions(*many).breaking
    assert finding.expected["…"] == "There are more differences."
    assert len(finding.expected["properties"]) == 10


def test_a_field_is_ignored_only_where_the_path_says_so():
    def order(kind):
        address = {"type": "object", "properties": {"city": kind}}
        refs = {name: {"$ref": "#/$defs/A"} for name in ("billing", "shipping")}
        return {"properties": refs, "type": "object", "$defs": {"A": address}}

    openapi = rest_with(output={"$ref": "#/order"}) | {"order": order(INTEGER)}
    openapi["$defs"] = order(INTEGER)["$defs"]
    subject = tool({}, output=order(STRING))

    def found(*ignore):
        return codes(openapi, subject, normalize={"ignore_fields": [*ignore]})

    # Both fields have the same type, which is compared only once unless the paths matter.
    assert found() == [("output_schema", "output.billing.city")]
    assert found("billing.city") == [("output_schema", "output.shipping.city")]
    assert found("shipping.city") == [("output_schema", "output.billing.city")]
    assert found("billing.city", "shipping.city") == found("city") == []


def test_a_union_that_contains_itself_has_an_end():
    """It has no meaning beyond its other options, and must not make everything compatible."""

    def subject(schema):
        ref = {"$ref": "#/$defs/U"}
        defs = {"U": {"anyOf": [ref, schema], "default": "x", "pattern": "a"}}
        return Tool(name="t", input_schema={"properties": {"x": ref}, "$defs": defs})

    text, number = subject({**STRING, "pattern": "b"}), subject(INTEGER)
    assert changes(text, text) == ([], 0)
    assert changes(number, text) == changes(text, number) == (["arguments.x"], 0)


CHOICES = [{"type": "number"}, {"type": "integer"}]
BASE = {"type": "object", "properties": {"x": {"type": "integer"}}}


@pytest.mark.parametrize(
    ("old", "new", "example"),
    [
        (BASE, BASE | {"additionalProperties": False}, {"x": 7, "other": 8}),
        (BASE, BASE | {"minProperties": 1}, {}),
        (
            {"type": "object", "properties": {"x": {"anyOf": CHOICES}}},
            {"type": "object", "properties": {"x": {"oneOf": CHOICES}}},
            {"x": 7},
        ),
    ],
    ids=["closed-object", "min-properties", "overlapping-alternatives"],
)
def test_replay_detects_newly_invalid_inputs(old, new, example):
    assert Draft202012Validator(old).is_valid(example)
    assert not Draft202012Validator(new).is_valid(example)
    before, after = (Tool(name="sample", input_schema=spec) for spec in (old, new))
    assert compare_tool_versions(before, after).breaking
    assert changes(after, before) == ([], 1)


def test_renamed_result_path_and_missing_output_schema():
    options = {"normalize": {"rename_mcp_fields": {"item": "data"}}}
    options["mcp"] = {"tool": "t", "result_path": "data"}
    rest = rest_with(output=STRING)
    subject = tool({}, output={"type": "object", "properties": {"item": INTEGER}})
    assert codes(rest, subject, **options) == [("output_schema", "output")]
    envelope = tool({}, output={"type": "object", "properties": {"result": INTEGER}})
    assert codes(rest, envelope, mcp={"tool": "t", "result_path": "result"}) == [
        ("output_schema", "output")
    ]
    assert codes(rest, tool({})) == []
    assert codes(rest, tool({}), require_output_schema=True) == [
        ("missing_output_schema", "output")
    ]
    # An earlier successful response may have no content.
    responses = rest["paths"]["/a/{id}"]["get"]["responses"]
    responses["201"] = responses.pop("200")
    responses["200"] = {}
    assert codes(rest, subject, **options) == [("output_schema", "output")]


def test_root_constraints_and_a_new_named_argument():
    before = Tool(name="t", input_schema=BASE | {"additionalProperties": INTEGER})
    after = Tool(
        name="t", input_schema=before.input_schema | {"properties": {"x": INTEGER, "y": STRING}}
    )
    assert changes(before, after) == (["arguments.y"], 0)
    required = Tool(name="t", input_schema=BASE | {"required": ["undeclared"]})
    assert changes(Tool(name="t", input_schema=BASE), required) == (["arguments"], 0)


def test_disjoint_choices_and_repeated_alternatives():
    assert same({"oneOf": [STRING, INTEGER]}, {"anyOf": [INTEGER, STRING]})
    assert not same({"oneOf": [STRING, STRING]}, {"oneOf": [STRING]})
    assert not same({"oneOf": CHOICES}, {"anyOf": CHOICES})
    assert codes(rest_with({"oneOf": CHOICES}), tool({"x": {"anyOf": CHOICES}})) == [
        ("argument_schema", "arguments.x")
    ]


@given(
    st.lists(
        st.sampled_from(["number", "integer", "boolean", "string", "null"]), min_size=2, max_size=6
    )
)
def test_exclusive_choice_agrees_with_json_schema(types):
    options = [{"type": name} for name in types]
    any_of, one_of = {"anyOf": options}, {"oneOf": options}
    assert same(one_of, {"oneOf": list(reversed(options))})
    before, after = map(Draft202012Validator, (any_of, one_of))
    # Each possible type has a representative, including non-integral numbers.
    narrowed = any(before.is_valid(x) and not after.is_valid(x) for x in (True, 1, 1.25, "", None))
    breaking, _ = changes(tool({"x": any_of}), tool({"x": one_of}))
    assert bool(breaking) == narrowed


@given(st.integers(0, 8), st.integers(0, 8), st.sampled_from(["minProperties", "maxProperties"]))
def test_object_bounds_agree_with_json_schema(old, new, keyword):
    before, after = [BASE | {keyword: n} for n in (old, new)]
    validators = [Draft202012Validator(schema) for schema in (before, after)]
    examples = [dict.fromkeys(map(str, range(n)), 0) for n in range(10)]
    narrowed = any(validators[0].is_valid(x) and not validators[1].is_valid(x) for x in examples)
    breaking, _ = changes(*(Tool(name="t", input_schema=s) for s in (before, after)))
    assert bool(breaking) == narrowed


def kind_of_payment(name, *required, **fields):
    kind = {"type": "string", "const": name, "default": name}
    fields = dict.fromkeys(fields, INTEGER)
    return {"type": "object", "properties": {"kind": kind, **fields}, "required": [*required]}


def payments(*required, choice="oneOf", names=("card", "cash"), **others):
    return {choice: [kind_of_payment(name, *required, **{name: 1}) for name in names], **others}


BY_KIND = {"discriminator": {"propertyName": "kind"}}


@pytest.mark.parametrize("wrap", [lambda choice: choice, lambda choice: {"anyOf": [choice, NULL]}])
@pytest.mark.parametrize(
    "rest", [payments(**BY_KIND), payments("kind", **BY_KIND), payments(), payments(choice="anyOf")]
)
def test_models_with_different_kinds_are_the_same_in_every_choice(rest, wrap):
    # FastAPI writes the discriminator, and FastMCP requires the field instead.
    for choice in ("oneOf", "anyOf"):
        described = rest_with(wrap(rest), wrap(rest))
        equal = wrap(payments("kind", choice=choice))
        assert codes(described, tool({"x": equal}, output=equal)) == []
        other = wrap(payments("kind", choice=choice, names=("card", "iban")))
        assert len(codes(described, tool({"x": other}, output=other))) > 1


@pytest.mark.parametrize(("required", "others"), [(["kind"], {}), ([], BY_KIND)])
def test_a_new_kind_is_a_compatible_change(required, others):
    old = tool({"x": payments(*required, **others)})
    new = tool({"x": payments(*required, names=("card", "cash", "iban"), **others)})
    assert changes(old, new) == ([], 1)
    assert changes(new, old) == (["arguments.x"], 0)


KINDS = st.lists(st.sampled_from(["a", "b", "c"]), min_size=1, max_size=2, unique=True)
MODELS = st.tuples(KINDS, st.booleans(), st.booleans())


@given(st.lists(MODELS, min_size=2, max_size=4))
def test_choices_between_models_agree_with_json_schema(models):
    options = [
        {"properties": {"kind": {"enum": kinds}}}
        | ({"required": ["kind"]} if required else {})
        | ({"type": "object"} if is_object else {})
        for kinds, required, is_object in models
    ]
    any_of, one_of = {"anyOf": options}, {"oneOf": options}
    validators = [Draft202012Validator(schema) for schema in (any_of, one_of)]
    examples = [1, {}, *({"kind": kind} for kind in "abc")]
    agree = all(len({v.is_valid(example) for v in validators}) == 1 for example in examples)
    assert same(any_of, one_of) == agree
