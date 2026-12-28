from typing import Any

from mcp_types import Tool

from mcp_parity.config import Mapping, Normalize
from mcp_parity.schema import compare_tool_versions, compare_with_operation, find_operation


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
