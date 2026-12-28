"""Compare JSON Schemas: a REST operation with a tool, and a tool with its earlier version."""

import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, Literal

from mcp_types import Tool

from toolparity.compare import is_ignored
from toolparity.config import Mapping, Normalize, RestEndpoint
from toolparity.models import Finding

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
_LOWER_BOUNDS = {"minimum", "exclusiveMinimum", "minLength", "minItems", "minProperties"}
_UPPER_BOUNDS = {"maximum", "exclusiveMaximum", "maxLength", "maxItems", "maxProperties"}
# Keywords that can only reject values, so that a schema without them accepts more.
_RESTRICTIONS = {
    *_LOWER_BOUNDS,
    *_UPPER_BOUNDS,
    *("type", "format", "enum", "pattern", "multipleOf", "uniqueItems", "items", "prefixItems"),
    *("properties", "required", "additionalProperties", "propertyNames", "not", "anyOf", "allOf"),
    *("recursive", "$ref"),
}
# What callers of a tool depend on. Bounds and defaults of outputs are not compared.
_OUTPUT_KEYWORDS = {
    *("type", "enum", "format", "required", "recursive", "$ref", "properties", "patternProperties"),
    *("items", "prefixItems", "additionalProperties", "propertyNames", "not", *_MANY),
}
# Values that restrict nothing, which is the same as leaving the keyword out.
_DEFAULTS: Schema = {
    "items": {},
    "additionalProperties": {},
    "propertyNames": {},
    "minLength": 0,
    "minItems": 0,
    "minProperties": 0,
    "uniqueItems": False,
}
# The schema that no value matches. JSON Schema also writes it as `false`.
_NOTHING: Schema = {"not": {}}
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
    if schema is False:
        return dict(_NOTHING)
    if not isinstance(schema, dict):
        return {}
    if isinstance(ref := schema.get("$ref"), str):
        if ref in seen:
            return {"recursive": ref.rpartition("/")[2]}
        target = _resolve(ref, root)
        if target is None:
            return {"$ref": ref}
        siblings = {key: value for key, value in schema.items() if key != "$ref"}
        parts = [canonical(target, root, (*seen, ref)), canonical(siblings, root, seen)]
        return _intersection(parts) if siblings else parts[0]
    if schema.get("nullable") is True:
        return canonical(_with_null(schema), root, seen)
    if isinstance(names := schema.get("type"), list):
        return canonical(_one_type_each(schema, names), root, seen)
    if members := schema.get("allOf"):
        outer = {key: value for key, value in schema.items() if key != "allOf"}
        return _intersection([canonical(item, root, seen) for item in [*members, outer]])

    # An array of schemas under `items` is how JSON Schema used to write `prefixItems`.
    if isinstance(schema.get("items"), list):
        rest = {k: v for k, v in schema.items() if k not in ("items", "additionalItems")}
        rest["prefixItems"] = schema["items"]
        if "additionalItems" in schema:
            rest["items"] = schema["additionalItems"]
        return canonical(rest, root, seen)

    result: Schema = {
        key: value
        for key, value in schema.items()
        if not (key in _ANNOTATIONS or key.startswith("x-") or key == "nullable" or value is None)
    }
    # In OpenAPI 3.0 an exclusive bound is a flag next to the bound itself.
    for flag, bound in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
        if isinstance(result.get(flag), bool) and result.pop(flag) and bound in result:
            result[flag] = result.pop(bound)
    if "const" in schema:
        result.pop("const", None)
        result["enum"] = [schema["const"]]
    if "enum" in result:
        result["enum"] = sorted(result["enum"], key=str)
        _tidy_enum(result)
    if "oneOf" in result and "anyOf" not in result:
        result["anyOf"] = result.pop("oneOf")
    result = _with_children(result, lambda child: canonical(child, root, seen))
    if "anyOf" in result:
        result["anyOf"] = _options(result["anyOf"])
    if "properties" in result or "required" in result:
        result["required"] = sorted(result.get("required", []))
    # Values that restrict nothing are the same as no keyword at all.
    for key, nothing in _DEFAULTS.items():
        if key in result and result[key] == nothing:
            del result[key]
    return result


def _resolve(ref: str, root: Schema) -> Schema | None:
    """Follow a reference within the document. Anything else stays visible as a reference."""
    if not ref.startswith("#"):
        return None
    target: Any = root
    for part in ref.removeprefix("#").split("/")[1:]:
        name = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(target, dict) or name not in target:
            return None
        target = target[name]
    return target if isinstance(target, dict) else None


def _with_children(schema: Schema, change: Callable[[Any], Schema]) -> Schema:
    """Replace every schema directly inside another one."""
    result = dict(schema)
    for key, value in schema.items():
        if key in _ONE:
            result[key] = change(value)
        elif key in _MANY and isinstance(value, list):
            result[key] = [change(item) for item in value]
        elif key in _NAMED and isinstance(value, dict):
            result[key] = {name: change(item) for name, item in value.items()}
    return result


def _tidy_enum(schema: Schema) -> None:
    """Leave out the type next to `enum`, because the values imply it.

    Booleans keep theirs. Python treats True and 1 as equal, so [0, 1] would match [False, True].
    """
    name = schema.pop("type", None)
    schema["enum"] = [item for item in schema["enum"] if name is None or _has_type(item, name)]
    if schema["enum"] and all(isinstance(item, bool) for item in schema["enum"]):
        schema["type"] = "boolean"


def _is_in(value: Any, values: list[Any]) -> bool:
    return any(
        value == item and isinstance(value, bool) == isinstance(item, bool) for item in values
    )


def _options(options: list[Schema]) -> list[Schema]:
    """The alternatives of `anyOf` without nesting and repetition, in a fixed order."""
    result: list[Schema] = []
    for option in options:
        nested = option["anyOf"] if set(option) == {"anyOf"} else [option]
        result += [item for item in nested if item not in result]
    return sorted(result, key=_sort_key)


def _sort_key(schema: Schema) -> str:
    return json.dumps(schema, sort_keys=True, default=str)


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
    describe_fields = sum("properties" in s or "additionalProperties" in s for s in schemas)
    prefixes = {
        len(s.get("prefixItems", [])) for s in schemas if s.keys() & {"items", "prefixItems"}
    }
    for schema in schemas:
        for key, value in schema.items():
            current: Any = result.get(key)
            if key == "additionalProperties" and describe_fields > 1:
                # It is about the fields of its own part only, not of the combination.
                conflicts.append({key: value, "fields": sorted(schema.get("properties", {}))})
            elif key == "items" and len(prefixes) > 1:  # The same for the items of an array.
                conflicts.append({key: value, "after": len(schema.get("prefixItems", []))})
            elif key not in result or current == value or key == "default":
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
                result[key] = [item for item in current if _is_in(item, value)]
            elif key in _LOWER_BOUNDS:
                result[key] = max(current, value)
            elif key in _UPPER_BOUNDS:
                result[key] = min(current, value)
            elif key == "type" and {current, value} == {"integer", "number"}:
                result[key] = "integer"
            else:  # Two patterns, for example. Keep both, so that a difference stays visible.
                conflicts.append({key: value})
    if "enum" in result:
        _tidy_enum(result)
    if conflicts:
        result["allOf"] = sorted([*result.get("allOf", []), *conflicts], key=_sort_key)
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
        findings += _compare_outputs(rest_output, renamed, options)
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
    result = _with_children(schema, lambda child: _rename(child, names))
    if "properties" in result:
        result["properties"] = {names.get(k, k): v for k, v in result["properties"].items()}
    if "required" in result:
        result["required"] = sorted(names.get(name, name) for name in result["required"])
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


def _only_differences(left: Schema, right: Schema) -> tuple[Any, Any]:
    keys = [key for key in {**left, **right} if left.get(key) != right.get(key)]
    return (
        _readable({k: left[k] for k in keys if k in left}),
        _readable({k: right[k] for k in keys if k in right}),
    )


def _readable(value: Any) -> Any:
    if value == _NOTHING:
        return False
    if isinstance(value, dict):
        return {key: _readable(item) for key, item in value.items()}
    return [_readable(item) for item in value] if isinstance(value, list) else value


def _compare_outputs(rest: Schema, mcp: Schema, options: Normalize) -> list[Finding]:
    findings = []
    for item in _output_differences(rest, mcp, options.ignore_fields):
        name = item.path.rpartition(".")[2]
        if item.kind in ("maybe_missing", "always_present"):
            always, maybe = item.old, item.new
            if item.kind == "always_present":
                always, maybe = maybe, always
            # If null and missing mean the same, a field that can be null can also be missing.
            if options.null_equals_missing is not False and _allows_null(always):
                continue
            sides = ("REST", "the tool") if item.kind == "maybe_missing" else ("The tool", "REST")
            message = f"{sides[0]} always returns output field '{name}', but {sides[1]} may not."
            left, right = item.kind == "maybe_missing", item.kind == "always_present"
            findings.append(_output_finding(item.path, message, left, right))
            continue
        message = {
            "added": f"Only the tool declares output field '{name}'.",
            "removed": f"Only REST declares output field '{name}'.",
            "type": f"The type of output '{item.path}' differs.",
        }[item.kind]
        findings.append(_output_finding(item.path, message, item.old, item.new))
    return findings


def _output_finding(path: str, message: str, left: Any, right: Any) -> Finding:
    return Finding(
        code="output_schema",
        message=message,
        path=f"output{path.removeprefix('$')}",
        expected_label="REST",
        actual_label="MCP",
        expected=_readable(left),
        actual=_readable(right),
    )


def _allows_null(schema: Schema) -> bool:
    options = schema.get("anyOf", [schema])
    return any(option.get("type") == "null" or None in option.get("enum", []) for option in options)


# --- Outputs --------------------------------------------------------------------------------


@dataclass(frozen=True)
class OutputDifference:
    kind: Literal["added", "removed", "maybe_missing", "always_present", "type"]
    path: str
    old: Any
    new: Any


def _output_shape(schema: Schema) -> Schema:
    relevant = {key: value for key, value in schema.items() if key in _OUTPUT_KEYWORDS}
    shape = _with_children(relevant, _output_shape)
    # Whether other fields are forbidden matters to whoever writes an object, not to its reader.
    if shape.get("additionalProperties") == _NOTHING:
        del shape["additionalProperties"]
    if "anyOf" in shape:
        shape["anyOf"] = _options(shape["anyOf"])
    return shape


def _output_differences(
    old: Schema, new: Schema, ignore: list[str], path: str = "$"
) -> Iterator[OutputDifference]:
    if is_ignored(path, ignore):
        return
    old, new = _output_shape(old), _output_shape(new)
    if (inner_old := _unless_null(old)) and (inner_new := _unless_null(new)):
        yield from _output_differences(inner_old, inner_new, ignore, path)
        return
    shared = False
    if "properties" in old and "properties" in new:
        shared = True
        before, after = old.pop("properties"), new.pop("properties")
        required_before, required_after = old.pop("required", []), new.pop("required", [])
        for name in {**before, **after}:
            child = f"{path}.{name}"
            if is_ignored(child, ignore):
                continue
            if name not in after:
                yield OutputDifference("removed", child, before[name], None)
            elif name not in before:
                # The old schema may already have given a type to fields it does not name.
                others = old.get("additionalProperties", after[name])
                kind: Literal["type", "added"] = "added" if others == after[name] else "type"
                yield OutputDifference(kind, child, old.get("additionalProperties"), after[name])
            else:
                if name in required_before and name not in required_after:
                    yield OutputDifference("maybe_missing", child, before[name], after[name])
                elif name in required_after and name not in required_before:
                    yield OutputDifference("always_present", child, before[name], after[name])
                yield from _output_differences(before[name], after[name], ignore, child)
    for key, suffix in (("items", "[]"), ("additionalProperties", ".*")):
        if key in old and key in new:
            shared = True
            yield from _output_differences(old.pop(key), new.pop(key), ignore, path + suffix)
    if shared and ("type" in old) != ("type" in new):
        old.pop("type", None)  # Implied by the fields or items that both describe.
        new.pop("type", None)
    if old != new:
        yield OutputDifference("type", path, old, new)


def _unless_null(schema: Schema) -> Schema | None:
    """The schema inside an optional one, such as `anyOf: [order, null]`."""
    options = schema.get("anyOf", [])
    others = [option for option in options if option != {"type": "null"}]
    return others[0] if set(schema) == {"anyOf"} and (len(others), len(options)) == (1, 2) else None


# --- A tool versus its recorded version -----------------------------------------------------


def compare_tool_versions(old: Tool, new: Tool) -> SchemaChanges:
    changes = SchemaChanges()
    _input_changes(_tool_parameters(old), _tool_parameters(new), changes)
    for item in _output_differences(_tool_output(old, None), _tool_output(new, None), []):
        name, path = item.path.rpartition(".")[2], f"output{item.path.removeprefix('$')}"
        if item.kind == "added":
            changes.compatible.append(f"Output field '{name}' was added.")
        elif item.kind == "always_present":
            changes.compatible.append(f"Output field '{name}' is now always present.")
        elif item.kind == "maybe_missing":
            _breaking(changes, path, f"Output field '{name}' can now be missing.", True, False)
        elif item.kind == "removed":
            _breaking(changes, path, f"Output field '{name}' was removed.", item.old, None)
        else:
            _breaking(changes, path, "The output type changed.", item.old, item.new)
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
    if new == old or old == _NOTHING:
        return True
    if "anyOf" in old:
        shared = {key: value for key, value in old.items() if key != "anyOf"}
        return all(_accepts_all(new, _intersection([shared, item])) for item in old["anyOf"])
    if "anyOf" in new:
        shared = {key: value for key, value in new.items() if key != "anyOf"}
        return any(_accepts_all(_intersection([shared, item]), old) for item in new["anyOf"])
    # Not a constraint, but a different default changes calls that leave the argument out.
    if old.get("default") != new.get("default"):
        return False
    if old.keys() - new.keys() - _RESTRICTIONS - {"default"}:
        return False
    # `items` applies to what `prefixItems` leaves over, so its meaning changes with it.
    if "items" in new and len(old.get("prefixItems", [])) != len(new.get("prefixItems", [])):
        return False
    return all(_keeps(key, new, old) for key in new if key != "default")


def _keeps(key: str, new: Schema, old: Schema) -> bool:
    """Whether one keyword of the new schema rules out nothing that the old schema accepts."""
    limit = new[key]
    if key == "type":
        if "enum" in old:
            return all(_has_type(value, limit) for value in old["enum"])
        return old.get("type") == limit or (old.get("type"), limit) == ("integer", "number")
    if key == "required":
        return set(limit) <= set(old.get("required", []))
    if key not in old:
        return False
    if key == "enum":
        return all(_is_in(value, limit) for value in old["enum"])
    if key in _LOWER_BOUNDS:
        return bool(old[key] >= limit)
    if key in _UPPER_BOUNDS:
        return bool(old[key] <= limit)
    if key in ("items", "propertyNames"):
        return _accepts_all(limit, old[key])
    if key == "prefixItems":
        return len(limit) == len(old[key]) and all(map(_accepts_all, limit, old[key]))
    if key == "properties":
        # A new optional field is compatible, unless the old schema gave such fields a type.
        others = old.get("additionalProperties")
        if others is None and old.keys() & {"allOf", "patternProperties"}:
            others = {}  # Such fields may have a type. Only one that accepts everything is safe.
        return all(
            name in limit and _accepts_all(limit[name], item) for name, item in old[key].items()
        ) and all(
            name in old[key] or others is None or _accepts_all(item, others)
            for name, item in limit.items()
        )
    if key == "additionalProperties":
        named = new.get("properties", {})
        return _accepts_all(limit, old[key]) and all(
            name in named or _accepts_all(limit, item)
            for name, item in old.get("properties", {}).items()
        )
    return bool(old[key] == limit)


def _has_type(value: Any, name: str) -> bool:
    if isinstance(value, bool) or value is None:
        return name == ("null" if value is None else "boolean")
    if name == "number":
        return isinstance(value, int | float)
    types: dict[str, type] = {"string": str, "integer": int, "array": list, "object": dict}
    return name in types and isinstance(value, types[name])
