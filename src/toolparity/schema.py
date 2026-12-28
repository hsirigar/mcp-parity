"""Compare JSON Schemas: a REST operation with a tool, and a tool with its earlier version."""

import json
import re
from dataclasses import dataclass, field
from typing import Any

from mcp_types import Tool

from toolparity.compare import is_ignored
from toolparity.config import Mapping, Normalize, RestEndpoint
from toolparity.models import Finding

Schema = dict[str, Any]
# Keywords that affect which values are valid. Titles, descriptions, and examples do not.
_KEYWORDS = [
    "type", "format", "enum", "pattern", "default",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "minItems", "maxItems", "uniqueItems",
]  # fmt: skip
_LOWER_BOUNDS = {"minimum", "exclusiveMinimum", "minLength", "minItems"}
_UPPER_BOUNDS = {"maximum", "exclusiveMaximum", "maxLength", "maxItems"}
_LEAKED_DEPENDENCY = (
    "If the server should supply this value, clients can now supply or forge it. FastMCP does not "
    "recognise FastAPI's Depends(): use Depends from fastmcp.dependencies for the tool. If the "
    "argument is intended, list it in 'schema_ignore'."
)


@dataclass(frozen=True)
class Parameter:
    schema: Schema
    required: bool


@dataclass
class SchemaChanges:
    breaking: list[Finding] = field(default_factory=list)
    compatible: list[str] = field(default_factory=list)


def canonical(schema: Any, root: Schema, seen: tuple[str, ...] = ()) -> Schema:
    """Inline references and keep only what affects validity, in one consistent form."""
    if not isinstance(schema, dict):
        return {}
    if isinstance(ref := schema.get("$ref"), str):
        if ref in seen:
            return {"recursive": ref.rpartition("/")[2]}
        target: Any = root
        for part in ref.removeprefix("#/").split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        siblings = {key: value for key, value in schema.items() if key != "$ref"}
        return canonical({**target, **siblings}, root, (*seen, ref))
    if schema.get("nullable") is True:
        return canonical(_with_null(schema), root, seen)
    if isinstance(names := schema.get("type"), list):
        return canonical(_one_type_each(schema, names), root, seen)
    if members := schema.get("allOf"):
        outer = {key: value for key, value in schema.items() if key != "allOf"}
        return _intersection([canonical(item, root, seen) for item in [*members, outer]])

    result: Schema = {
        key: schema[key] for key in _KEYWORDS if key in schema and schema[key] is not None
    }
    # In OpenAPI 3.0 an exclusive bound is a flag next to the bound itself.
    for flag, bound in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        if isinstance(result.get(flag), bool) and result.pop(flag) and bound in result:
            result[flag] = result.pop(bound)
    if "const" in schema:
        result["enum"] = [schema["const"]]
    if "enum" in result:
        result["enum"] = sorted(result["enum"], key=str)
        result.pop("type", None)  # Implied by the values.
    variants = schema.get("anyOf") or schema.get("oneOf")
    if variants:
        options: list[Schema] = []
        for option in (canonical(variant, root, seen) for variant in variants):
            nested = option["anyOf"] if set(option) == {"anyOf"} else [option]
            options += [item for item in nested if item not in options]
        result["anyOf"] = sorted(options, key=lambda item: json.dumps(item, sort_keys=True))
    if "items" in schema:
        result["items"] = canonical(schema["items"], root, seen)
    if isinstance(properties := schema.get("properties"), dict):
        result["properties"] = {
            name: canonical(value, root, seen) for name, value in properties.items()
        }
        result["required"] = sorted(schema.get("required", []))
    return result


def _split_default(schema: Schema, *without: str) -> tuple[Schema, Schema]:
    default = {"default": schema["default"]} if "default" in schema else {}
    dropped = {"default", *without}
    return default, {key: value for key, value in schema.items() if key not in dropped}


def _with_null(schema: Schema) -> Schema:
    """OpenAPI 3.0 writes `nullable: true` where JSON Schema has a null type."""
    default, inner = _split_default(schema, "nullable")
    return {**default, "anyOf": [_without_null(inner), {"type": "null"}]}


def _one_type_each(schema: Schema, names: list[str]) -> Schema:
    """Write `type: [string, null]` as `anyOf`, which is what pydantic generates."""
    if len(names) == 1:
        return {**schema, "type": names[0]}
    default, inner = _split_default(schema, "type")
    if "null" in names:
        inner = _without_null(inner)
    return {
        **default,
        "anyOf": [{"type": "null"} if n == "null" else {**inner, "type": n} for n in names],
    }


def _without_null(schema: Schema) -> Schema:
    if None not in schema.get("enum", []):
        return schema
    return {**schema, "enum": [value for value in schema["enum"] if value is not None]}


def _intersection(schemas: list[Schema]) -> Schema:
    """Combine canonical schemas that all apply, as in `allOf`."""
    result: Schema = {}
    conflicts: list[Schema] = []
    for schema in schemas:
        for key, value in schema.items():
            current: Any = result.get(key)
            if key not in result or current == value or key == "default":
                result[key] = value
            elif key == "properties":
                names = {**current, **value}
                result[key] = {
                    name: _intersection([part[name] for part in (current, value) if name in part])
                    for name in names
                }
            elif key == "required":
                result[key] = sorted({*current, *value})
            elif key == "items":
                result[key] = _intersection([current, value])
            elif key == "enum":
                result[key] = [item for item in current if item in value]
            elif key in _LOWER_BOUNDS:
                result[key] = max(current, value)
            elif key in _UPPER_BOUNDS:
                result[key] = min(current, value)
            elif key == "type" and {current, value} == {"integer", "number"}:
                result[key] = "integer"
            else:  # Two patterns, for example. Keep both, so that a difference stays visible.
                conflicts.append({key: value})
    if "enum" in result:
        result.pop("type", None)
    if conflicts:
        result["allOf"] = sorted(conflicts, key=lambda item: json.dumps(item, sort_keys=True))
    return result


# --- REST operation versus MCP tool ---------------------------------------------------------


def find_operation(openapi: Schema, endpoint: RestEndpoint) -> Schema | None:
    """Find an operation by path, treating differently named path parameters as equal."""

    def shape(path: str) -> str:
        return re.sub(r"\{[^{}]+\}", "{}", path)

    for path, item in openapi["paths"].items():
        if shape(path) == shape(endpoint.path) and endpoint.method.lower() in item:
            operation: Schema = item[endpoint.method.lower()]
            shared = item.get("parameters", [])
            return {**operation, "parameters": [*shared, *operation.get("parameters", [])]}
    return None


def compare_with_operation(
    openapi: Schema, operation: Schema, tool: Tool, mapping: Mapping, options: Normalize
) -> list[Finding]:
    findings = _compare_inputs(
        _rest_parameters(openapi, operation, mapping.rest), _tool_parameters(tool), mapping
    )
    rest_output = _rest_output(openapi, operation, mapping.rest.result_path)
    mcp_output = _tool_output(tool, mapping.mcp.result_path)
    if rest_output and mcp_output:
        # The official Python SDK wraps lists and scalars without marking the schema.
        wrapped = mcp_output.get("properties", {})
        if set(wrapped) == {"result"} and "result" not in rest_output.get("properties", {}):
            mcp_output = wrapped["result"]
        renamed = _rename(mcp_output, options.rename_mcp_fields)
        findings += _compare_outputs(rest_output, renamed, options, "$")
    return findings


def _rest_parameters(
    openapi: Schema, operation: Schema, endpoint: RestEndpoint
) -> dict[str, Parameter]:
    """Parameters under their MCP argument names."""
    mcp_names: dict[str, str] = {rest: mcp for mcp, rest in endpoint.arg_names.items()}
    parameters: dict[str, Parameter] = {}
    for raw in operation["parameters"]:
        parameter = canonical_ref(raw, openapi)
        # Headers and cookies carry credentials and metadata, not tool arguments.
        if parameter.get("in") in ("path", "query"):
            name = str(parameter["name"])
            parameters[mcp_names.get(name, name)] = Parameter(
                canonical(parameter.get("schema"), openapi), parameter.get("required", False)
            )
    request_body = canonical_ref(operation.get("requestBody", {}), openapi)
    body = canonical(_json_content(request_body), openapi)
    if endpoint.body_arg:
        parameters[endpoint.body_arg] = Parameter(body, request_body.get("required", False))
    else:
        for name, schema in body.get("properties", {}).items():
            parameters[mcp_names.get(name, name)] = Parameter(schema, name in body["required"])
    return parameters


def canonical_ref(value: Schema, root: Schema) -> Schema:
    """Follow a reference to a non-schema component, such as a shared parameter."""
    target: Any = value
    if isinstance(ref := value.get("$ref"), str):
        target = root
        for part in ref.removeprefix("#/").split("/"):
            target = target.get(part, {})
    return target if isinstance(target, dict) else {}


def _json_content(container: Schema) -> Any:
    return container.get("content", {}).get("application/json", {}).get("schema")


def _tool_parameters(tool: Tool) -> dict[str, Parameter]:
    schema = canonical(tool.input_schema, tool.input_schema)
    required = schema.get("required", [])
    return {
        name: Parameter(value, name in required)
        for name, value in schema.get("properties", {}).items()
    }


def _rest_output(openapi: Schema, operation: Schema, result_path: str | None) -> Schema:
    for status, response in sorted(operation.get("responses", {}).items()):
        if status.startswith("2"):
            schema = canonical(_json_content(canonical_ref(response, openapi)), openapi)
            return _descend(schema, result_path)
    return {}


def _tool_output(tool: Tool, result_path: str | None) -> Schema:
    if not tool.output_schema:
        return {}
    schema = canonical(tool.output_schema, tool.output_schema)
    if tool.output_schema.get("x-fastmcp-wrap-result"):
        schema = schema.get("properties", {}).get("result", {})
    return _descend(schema, result_path)


def _descend(schema: Schema, path: str | None) -> Schema:
    for part in path.split(".") if path else []:
        schema = schema.get("properties", {}).get(part, {})
    return schema


def _rename(schema: Schema, names: dict[str, str]) -> Schema:
    result = dict(schema)
    if "properties" in schema:
        result["properties"] = {
            names.get(name, name): _rename(value, names)
            for name, value in schema["properties"].items()
        }
    if "items" in schema:
        result["items"] = _rename(schema["items"], names)
    if "anyOf" in schema:
        result["anyOf"] = [_rename(option, names) for option in schema["anyOf"]]
    return result


def _compare_inputs(
    rest: dict[str, Parameter], mcp: dict[str, Parameter], mapping: Mapping
) -> list[Finding]:
    findings: list[Finding] = []

    def add(code: str, name: str, message: str, left: Any, right: Any, hint: str | None = None):  # type: ignore[no-untyped-def]
        findings.append(
            Finding(
                code=code,
                message=message,
                path=f"arguments.{name}",
                expected_label="REST",
                actual_label="MCP",
                expected=left,
                actual=right,
                hint=hint,
            )
        )

    for name in sorted({*rest, *mcp} - set(mapping.schema_ignore)):
        if name not in rest:
            message = f"The tool accepts '{name}', which the REST endpoint does not."
            add("extra_argument", name, message, None, mcp[name].schema, _LEAKED_DEPENDENCY)
        elif name not in mcp:
            message = f"The REST endpoint accepts '{name}', which the tool does not."
            add("missing_argument", name, message, rest[name].schema, None)
        else:
            if rest[name].required != mcp[name].required:
                message = f"'{name}' is required by only one of the two interfaces."
                add("required", name, message, rest[name].required, mcp[name].required)
            if rest[name].schema != mcp[name].schema:
                message = f"'{name}' follows different validation rules."
                left, right = _only_differences(rest[name].schema, mcp[name].schema)
                add("argument_schema", name, message, left, right)
    return findings


def _only_differences(left: Schema, right: Schema) -> tuple[Schema, Schema]:
    keys = [key for key in {**left, **right} if left.get(key) != right.get(key)]
    return {k: left[k] for k in keys if k in left}, {k: right[k] for k in keys if k in right}


def _compare_outputs(rest: Schema, mcp: Schema, options: Normalize, path: str) -> list[Finding]:
    if is_ignored(path, options.ignore_fields):
        return []

    def finding(message: str, left: Any, right: Any, at: str = path) -> Finding:
        return Finding(
            code="output_schema",
            message=message,
            path=f"output{at.removeprefix('$')}",
            expected_label="REST",
            actual_label="MCP",
            expected=left,
            actual=right,
        )

    if "properties" in rest and "properties" in mcp:
        findings: list[Finding] = []
        for name in {**rest["properties"], **mcp["properties"]}:
            child = f"{path}.{name}"
            if is_ignored(child, options.ignore_fields):
                continue
            left, right = rest["properties"].get(name), mcp["properties"].get(name)
            if left is None:
                findings.append(
                    finding(f"Only the tool declares output field '{name}'.", None, right, child)
                )
            elif right is None:
                findings.append(
                    finding(f"Only REST declares output field '{name}'.", left, None, child)
                )
            else:
                findings += _compare_outputs(left, right, options, child)
        return findings
    if "items" in rest and "items" in mcp:
        return _compare_outputs(rest["items"], mcp["items"], options, f"{path}[]")
    left, right = _output_shape(rest), _output_shape(mcp)
    return [] if left == right else [finding(f"The type of output '{path}' differs.", left, right)]


def _output_shape(schema: Schema) -> Schema:
    """Callers depend on output types. Bounds and defaults of outputs are not compared."""
    shape: Schema = {key: schema[key] for key in ("type", "enum", "format") if key in schema}
    if "properties" in schema:
        shape["properties"] = {k: _output_shape(v) for k, v in schema["properties"].items()}
    if "items" in schema:
        shape["items"] = _output_shape(schema["items"])
    if "anyOf" in schema:
        shape["anyOf"] = [_output_shape(option) for option in schema["anyOf"]]
    return shape


# --- A tool versus its recorded version -----------------------------------------------------


def compare_tool_versions(old: Tool, new: Tool) -> SchemaChanges:
    changes = SchemaChanges()
    _input_changes(_tool_parameters(old), _tool_parameters(new), changes)
    _output_changes(_tool_output(old, None), _tool_output(new, None), "output", changes)
    if (old.description or "") != (new.description or ""):
        changes.compatible.append("The tool description changed, which can affect tool selection.")
    return changes


def _breaking(changes: SchemaChanges, path: str, message: str, old: Any, new: Any) -> None:
    changes.breaking.append(
        Finding(
            code="schema_change",
            message=message,
            path=path,
            expected_label="recorded",
            actual_label="current",
            expected=old,
            actual=new,
        )
    )


def _input_changes(
    old: dict[str, Parameter], new: dict[str, Parameter], changes: SchemaChanges
) -> None:
    for name in {**old, **new}:
        path = f"arguments.{name}"
        if name not in new:
            _breaking(changes, path, f"Argument '{name}' was removed.", old[name].schema, None)
        elif name not in old:
            if new[name].required:
                message = f"Required argument '{name}' was added."
                _breaking(changes, path, message, None, new[name].schema)
            else:
                changes.compatible.append(f"Optional argument '{name}' was added.")
        else:
            if new[name].required and not old[name].required:
                _breaking(changes, path, f"Argument '{name}' became required.", False, True)
            elif old[name].required and not new[name].required:
                changes.compatible.append(f"Argument '{name}' became optional.")
            if old[name].schema != new[name].schema:
                if _accepts_all(new[name].schema, old[name].schema):
                    changes.compatible.append(f"Argument '{name}' accepts more values.")
                else:
                    before, after = _only_differences(old[name].schema, new[name].schema)
                    message = f"Argument '{name}' follows different validation rules."
                    _breaking(changes, path, message, before, after)


def _accepts_all(new: Schema, old: Schema) -> bool:
    """Whether every value that `old` accepts is accepted by `new`. In doubt, the answer is no."""
    if new == old:
        return True
    if "anyOf" in old:
        shared = {key: value for key, value in old.items() if key != "anyOf"}
        return all(_accepts_all(new, {**shared, **option}) for option in old["anyOf"])
    if "anyOf" in new:
        shared = {key: value for key, value in new.items() if key != "anyOf"}
        return any(_accepts_all({**shared, **option}, old) for option in new["anyOf"])
    # Not a constraint, but a different default changes calls that leave the argument out.
    if old.get("default") != new.get("default"):
        return False
    return all(_keeps(key, new[key], old) for key in new if key != "default")


def _keeps(key: str, limit: Any, old: Schema) -> bool:
    """Whether one keyword of the new schema rules out nothing that the old schema accepts."""
    if key == "type":
        if "enum" in old:
            return all(_has_type(value, limit) for value in old["enum"])
        return old.get("type") == limit or (old.get("type"), limit) == ("integer", "number")
    if key == "required":
        return set(limit) <= set(old.get("required", []))
    if key not in old:
        return False
    if key == "enum":
        return all(value in limit for value in old["enum"])
    if key in _LOWER_BOUNDS:
        return bool(old[key] >= limit)
    if key in _UPPER_BOUNDS:
        return bool(old[key] <= limit)
    if key == "items":
        return _accepts_all(limit, old["items"])
    if key == "properties":
        return all(name in limit and _accepts_all(limit[name], old[key][name]) for name in old[key])
    return bool(old[key] == limit)


def _has_type(value: Any, name: str) -> bool:
    if isinstance(value, bool) or value is None:
        return name == ("null" if value is None else "boolean")
    if name == "number":
        return isinstance(value, int | float)
    types: dict[str, type] = {"string": str, "integer": int, "array": list, "object": dict}
    return name in types and isinstance(value, types[name])


def _output_changes(old: Schema, new: Schema, path: str, changes: SchemaChanges) -> None:
    if "properties" in old and "properties" in new:
        for name in {**old["properties"], **new["properties"]}:
            child = f"{path}.{name}"
            if name not in new["properties"]:
                message = f"Output field '{name}' was removed."
                _breaking(changes, child, message, old["properties"][name], None)
            elif name not in old["properties"]:
                changes.compatible.append(f"Output field '{name}' was added.")
            else:
                _output_changes(old["properties"][name], new["properties"][name], child, changes)
    elif "items" in old and "items" in new:
        _output_changes(old["items"], new["items"], f"{path}[]", changes)
    elif (before := _output_shape(old)) != (after := _output_shape(new)):
        _breaking(changes, path, "The output type changed.", before, after)
