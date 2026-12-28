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
    findings = compare_with_operation(openapi, operation, tool_, entry, Normalize())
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
