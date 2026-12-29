"""Compare JSON Schemas: a REST operation with a tool, and a tool with its earlier version."""

import re
from collections import deque
from collections.abc import Iterator, Set
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from mcp_types import Tool

from toolparity.compare import is_ignored, new_names, without_indexes
from toolparity.config import Mapping, Normalize, RestEndpoint
from toolparity.models import Finding
from toolparity.schema_graph import (
    ANYTHING,
    LOWER_BOUNDS,
    UPPER_BOUNDS,
    Document,
    Groups,
    Node,
    Schema,
    accepts_nothing,
    as_text,
    has_one_value,
    has_type,
    is_one_of,
    show,
    transform,
    with_any_of,
)

# Keywords that can only reject values, so that a schema without them accepts more.
_RESTRICTIONS = {
    *LOWER_BOUNDS,
    *UPPER_BOUNDS,
    *("type", "format", "enum", "pattern", "multipleOf", "uniqueItems", "items", "prefixItems"),
    *("properties", "required", "additionalProperties", "propertyNames", "not", "anyOf", "allOf"),
    "$ref",
}
# What callers of a tool depend on. Bounds and defaults of outputs are not compared.
_OUTPUT_KEYWORDS = {
    *("type", "enum", "format", "contentEncoding", "required", "$ref", "not"),
    *("properties", "patternProperties", "additionalProperties", "propertyNames"),
    *("items", "prefixItems", "anyOf", "oneOf", "allOf"),
}
_MOST_DIFFERENCES = 10
# How OpenAPI documents write the media type of JSON, the clearest first. Spring uses `*/*`.
# A JSON Patch is a list of changes. The fields themselves are in the other types.
_JSON_PATCH = r"application/json-patch\+json\s*(;.*)?"
_JSON_TYPES = (
    r"application/json",
    r"application/json\s*;.*",
    rf"(?!{_JSON_PATCH})[^/;]+/[^/;]+\+json\s*(;.*)?",
    r"application/\*",
    r"\*/\*",
    _JSON_PATCH,
)
_EXTRA_ARGUMENT = "If the server should supply this value, clients can now supply or forge it."
_FASTAPI_DEPENDENCY = (
    "FastMCP does not recognise FastAPI's Depends(): use Depends from fastmcp.dependencies for "
    "the tool."
)
_INTENDED_ARGUMENT = "If the argument is intended, list it in 'schema_ignore'."


@dataclass(frozen=True)
class Parameter:
    schema: Node
    required: bool
    # Whether only a body that can be left out requires it. A tool can then say null instead.
    in_optional_body: bool = False


@dataclass
class SchemaChanges:
    breaking: list[Finding] = field(default_factory=list)
    compatible: list[str] = field(default_factory=list)


# --- REST operation versus MCP tool ---------------------------------------------------------


def is_fastapi(openapi: Schema) -> bool:
    """Whether FastAPI wrote the document. It adds this model for its validation errors."""
    return "HTTPValidationError" in openapi.get("components", {}).get("schemas", {})


def find_operation(openapi: Schema, endpoint: RestEndpoint) -> Schema | None:
    """Find an operation by path, treating differently named path parameters as equal."""

    def shape(path: str) -> str:
        return re.sub(r"\{[^{}]+\}", "{}", path)

    wanted = shape(endpoint.openapi_path or endpoint.path)
    for path, item in openapi["paths"].items():
        if shape(path) == wanted and endpoint.method.lower() in item:
            operation: Schema = item[endpoint.method.lower()]
            shared = item.get("parameters", [])
            return {**operation, "parameters": [*shared, *operation.get("parameters", [])]}
    return None


def fitting_path(openapi: Schema, endpoint: RestEndpoint) -> str | None:
    """A path that has fixed parts where the endpoint has parameters, to suggest it."""
    fixed_parts = re.split(r"\{[^{}]+\}", endpoint.path)
    pattern = "[^/]+".join(re.escape(part) for part in fixed_parts)
    for path, item in openapi["paths"].items():
        if re.fullmatch(pattern, path) and endpoint.method.lower() in item:
            return str(path)
    return None


def compare_with_operation(
    openapi: Schema,
    operation: Schema,
    tool: Tool,
    mapping: Mapping,
    options: Normalize,
    *,
    notes: list[str] | None = None,
) -> list[Finding]:
    document = Document(openapi, for_requests=True)
    rest_input = _rest_parameters(openapi, operation, mapping.rest, document)
    described = _rest_parameters(openapi, operation, mapping.rest, Document(openapi))
    read_only = described.keys() - rest_input.keys()
    mcp_input = _sendable_parameters(tool, read_only)
    if undescribed := _undescribed(mapping.rest, rest_input):
        # Every address contains these, so they are required. Their type is unknown.
        rest_input |= {
            name: Parameter(mcp_input[name].schema if name in mcp_input else ANYTHING, True)
            for name in undescribed
        }
        if notes is not None:
            names = ", ".join(f"'{name}'" for name in undescribed)
            notes.append(f"The type of {names} was not compared. OpenAPI does not describe it.")
    advice = [_FASTAPI_DEPENDENCY] if is_fastapi(openapi) else []
    findings = _compare_inputs(
        _without_implied_fields(rest_input),
        _without_implied_fields(mcp_input),
        read_only,
        mapping,
        " ".join([_EXTRA_ARGUMENT, *advice, _INTENDED_ARGUMENT]),
    )
    rest_output = _rest_output(openapi, operation, mapping.rest.result_path)
    mcp_output = _tool_output(tool)
    # The official Python SDK wraps lists and scalars without marking the schema.
    wrapped = _fields(mcp_output)
    if (
        not mapping.mcp.result_path
        and set(wrapped) == {"result"}
        and "result" not in _fields(rest_output)
    ):
        mcp_output = wrapped["result"]
    # Match the order used for live data: unwrap, rename, then select the result.
    mcp_output = _descend(_rename(mcp_output, options.rename_mcp_fields), mapping.mcp.result_path)
    missing = [
        name for name, schema in (("REST", rest_output), ("MCP", mcp_output)) if not schema.content
    ]
    if missing:
        message = f"Output comparison skipped. No usable output schema for {' and '.join(missing)}."
        if mapping.require_output_schema:
            findings.append(Finding(code="missing_output_schema", message=message, path="output"))
        elif notes is not None:
            notes.append(message)
    elif options.compare_data is False:
        if notes is not None:
            notes.append("Output comparison skipped, because 'compare_data' is false.")
    else:
        findings += _compare_outputs(rest_output, mcp_output, options)
    return findings


def _rest_parameters(
    openapi: Schema, operation: Schema, endpoint: RestEndpoint, document: Document
) -> dict[str, Parameter]:
    """Parameters under their MCP argument names."""
    mcp_names: dict[str, str] = {rest: mcp for mcp, rest in endpoint.arg_names.items()}
    parameters: dict[str, Parameter] = {}
    for raw in operation["parameters"]:
        parameter = _component(raw, openapi)
        # Headers and cookies carry credentials and metadata, not tool arguments.
        if parameter.get("in") in ("path", "query"):
            name = str(parameter["name"])
            schema = document.node(parameter.get("schema"))
            required = parameter.get("required", False)
            parameters[mcp_names.get(name, name)] = Parameter(schema, required)
    request_body = _component(operation.get("requestBody", {}), openapi)
    body = document.node(_json_content(request_body))
    if endpoint.body_arg:
        required = request_body.get("required", False)
        parameters[endpoint.body_arg] = Parameter(body, required)
    else:
        unless_null = _unless_null(body)
        optional, body = unless_null is not None, unless_null or body
        for name, schema in _fields(body).items():
            needed = name in body.content["required"]
            parameters[mcp_names.get(name, name)] = Parameter(
                schema,
                required=needed and not optional,
                in_optional_body=needed and optional and not _allows_null(schema),
            )
    return parameters


def _undescribed(endpoint: RestEndpoint, described: dict[str, Parameter]) -> list[str]:
    """Path arguments, by MCP name, that are a fixed part of the path in the OpenAPI document."""
    if not endpoint.openapi_path:
        return []
    mcp_names = {rest: mcp for mcp, rest in endpoint.arg_names.items()}
    names = [mcp_names.get(name, name) for name in endpoint.path_params]
    return [name for name in names if name not in described]


def requires_body(openapi: Schema, endpoint: RestEndpoint) -> bool:
    """Whether a request without a body would be rejected."""
    operation = find_operation(openapi, endpoint) or {}
    return bool(_component(operation.get("requestBody", {}), openapi).get("required"))


def _component(value: Schema, root: Schema) -> Schema:
    """Follow a reference to a non-schema component, such as a shared parameter."""
    target: Any = value
    if isinstance(ref := value.get("$ref"), str):
        target = root
        for part in ref.removeprefix("#/").split("/"):
            target = target.get(part, {})
    return target if isinstance(target, dict) else {}


def _json_content(container: Schema) -> Any:
    content = container.get("content", {})
    for pattern in _JSON_TYPES:
        for name, media in content.items():
            if re.fullmatch(pattern, name, re.IGNORECASE):
                return media.get("schema")
    return None


def _tool_input(tool: Tool, *, for_requests: bool = False) -> Node:
    return Document(tool.input_schema, for_requests=for_requests).node(tool.input_schema)


def _tool_parameters(schema: Node) -> dict[str, Parameter]:
    required = schema.content.get("required", [])
    return {name: Parameter(value, name in required) for name, value in _fields(schema).items()}


def _sendable_parameters(tool: Tool, read_only: Set[str]) -> dict[str, Parameter]:
    """The arguments of a tool, without those that are read-only according to both sides.

    One that only the tool marks as read-only stays, because clients can send it all the same.
    """
    every = _tool_parameters(_tool_input(tool))
    marked = _tool_parameters(_tool_input(tool, for_requests=True))
    return {
        name: marked.get(name, parameter)
        for name, parameter in every.items()
        if name in marked or name not in read_only
    }


def _rest_output(openapi: Schema, operation: Schema, result_path: str | None) -> Node:
    for status, response in sorted(operation.get("responses", {}).items()):
        if status.startswith("2"):
            schema = _json_content(_component(response, openapi))
            if schema is not None:
                return _descend(Document(openapi).node(schema), result_path)
    return ANYTHING


def _tool_output(tool: Tool) -> Node:
    if not tool.output_schema:
        return ANYTHING
    schema = Document(tool.output_schema).node(tool.output_schema)
    if tool.output_schema.get("x-fastmcp-wrap-result"):
        schema = _fields(schema).get("result", ANYTHING)
    return schema


def _fields(schema: Node) -> dict[str, Node]:
    fields: dict[str, Node] = schema.content.get("properties", {})
    return fields


def _descend(schema: Node, path: str | None) -> Node:
    for part in path.split(".") if path else []:
        schema = _fields(schema).get(part, ANYTHING)
    return schema


def _rename(schema: Node, names: dict[str, str]) -> Node:
    def rename(content: Schema) -> Schema:
        result = dict(content)
        required = result.get("required", [])
        new = new_names({**result.get("properties", {}), **dict.fromkeys(required)}, names)
        if "properties" in result:
            result["properties"] = {new[k]: v for k, v in result["properties"].items()}
        if "required" in result:
            result["required"] = sorted(new[name] for name in required)
        return result

    return transform(schema, rename)


def _without_implied_fields(parameters: dict[str, Parameter]) -> dict[str, Parameter]:
    return {
        name: replace(
            item,
            schema=transform(item.schema, _without_implied),
            required=item.required and not has_one_value(item.schema),
        )
        for name, item in parameters.items()
    }


def _without_implied(content: Schema) -> Schema:
    """Do not require fields that have only one possible value, such as the `kind` of a union.

    FastMCP marks them as required and FastAPI does not, for the same model. Leaving one out says
    nothing that its value would not.
    """
    content = with_any_of(content, implied=True)
    if "required" not in content:
        return content
    fields = content.get("properties", {})
    required = [n for n in content["required"] if not has_one_value(fields.get(n, ANYTHING))]
    return {**content, "required": required}


def _compare_inputs(
    rest: dict[str, Parameter],
    mcp: dict[str, Parameter],
    read_only: Set[str],
    mapping: Mapping,
    extra_hint: str,
) -> list[Finding]:
    findings: list[Finding] = []
    mcp = {
        name: replace(item, schema=_unless_null(item.schema) or item.schema)
        if name in rest and rest[name].in_optional_body
        else item
        for name, item in mcp.items()
    }
    groups = Groups(*(item.schema for item in [*rest.values(), *mcp.values()]))

    def add(
        code: str, name: str, message: str, left: Any, right: Any, hint: str | None = None
    ) -> None:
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
            reason = "is read-only in REST" if name in read_only else "the REST endpoint does not"
            message = f"The tool accepts '{name}', which {reason}."
            add("extra_argument", name, message, None, show(mcp[name].schema), extra_hint)
        elif name not in mcp:
            message = f"The REST endpoint accepts '{name}', which the tool does not."
            add("missing_argument", name, message, show(rest[name].schema), None)
        else:
            if rest[name].required != mcp[name].required:
                message = f"'{name}' is required by only one of the two interfaces."
                add("required", name, message, rest[name].required, mcp[name].required)
            if not groups.same(rest[name].schema, mcp[name].schema):
                message = f"'{name}' follows different validation rules."
                left, right = _only_differences(rest[name].schema, mcp[name].schema, groups)
                add("argument_schema", name, message, left, right)
    return findings


def _only_differences(left: Node, right: Node, groups: Groups) -> tuple[Any, Any]:
    """Write out what differs between two schemas for a report, the nearest differences first.

    One changed field can differ in very many places if models refer to each other.
    """
    views: tuple[Schema, Schema] = ({}, {})
    waiting: deque[tuple[tuple[str, ...], Node, Node]] = deque([((), left, right)])
    seen: set[tuple[Node, Node]] = set()
    found = 0
    while waiting:
        path, one, other = waiting.popleft()
        if (one, other) in seen:
            continue
        seen.add((one, other))
        if accepts_nothing(one) or accepts_nothing(other):
            sides = [show(one), show(other)]
        else:
            before, after, further = _split_differences(one.content, other.content, groups)
            waiting += [((*path, *steps), part, match) for steps, part, match in further]
            if not before and not after:
                continue
            sides = [show(before), show(after)]
        if found == _MOST_DIFFERENCES:
            for view in views:
                view["…"] = "There are more differences."
            break
        found += 1
        if not path and False in sides:
            return sides[0], sides[1]
        for view, side in zip(views, sides, strict=True):
            for step in path[:-1]:
                view = view.setdefault(step, {})
            if isinstance(side, dict):
                (view.setdefault(path[-1], {}) if path else view).update(side)
            else:
                view[path[-1]] = side
    return views


def _split_differences(
    one: Schema, other: Schema, groups: Groups
) -> tuple[Schema, Schema, list[tuple[tuple[str, ...], Node, Node]]]:
    """The differences between two schemas themselves, and their parts that differ as well."""
    before, after = dict(one), dict(other)
    further: list[tuple[tuple[str, ...], Node, Node]] = []
    for key in [key for key in one if key in other]:
        left, right = before.pop(key), after.pop(key)
        if groups.same_content({key: left}, {key: right}):
            continue
        if isinstance(left, Node):
            further.append(((key,), left, right))
        elif key == "properties":
            for name in left:
                if name in right and not groups.same(left[name], right[name]):
                    further.append(((key, name), left[name], right[name]))
            for side, fields, others in ((before, left, right), (after, right, left)):
                if own := {name: item for name, item in fields.items() if name not in others}:
                    side[key] = own
        else:
            if key == "anyOf":
                options = left
                left = [item for item in left if not any(groups.same(item, o) for o in right)]
                right = [item for item in right if not any(groups.same(item, o) for o in options)]
                if len(left) == len(right) == 1:
                    further.append(((key,), left[0], right[0]))
                    continue
            before[key], after[key] = left, right
    return before, after, further


def _compare_outputs(rest: Node, mcp: Node, options: Normalize) -> list[Finding]:
    findings = []
    rest, mcp = (_output_shape(transform(side, _without_implied)) for side in (rest, mcp))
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
        expected=show(left),
        actual=show(right),
    )


def _allows_null(schema: Node) -> bool:
    return any(
        option.content.get("type") == "null" or None in option.content.get("enum", [])
        for option in schema.options
    )


# --- Outputs --------------------------------------------------------------------------------


_Kind = Literal["added", "removed", "maybe_missing", "always_present", "type"]


@dataclass(frozen=True)
class OutputDifference:
    kind: _Kind
    path: str
    old: Any
    new: Any


def _output_shape(schema: Node) -> Node:
    def shape(content: Schema) -> Schema:
        relevant = {key: value for key, value in content.items() if key in _OUTPUT_KEYWORDS}
        # Whether other fields are forbidden matters to whoever writes an object, not to its reader.
        if accepts_nothing(relevant.get("additionalProperties", ANYTHING)):
            del relevant["additionalProperties"]
        return relevant

    return transform(schema, shape)


def _output_differences(old: Node, new: Node, ignore: list[str]) -> Iterator[OutputDifference]:
    """Compare two shapes. Schemas that occur in many places are compared at the first one."""
    groups = Groups(old, new)
    entries = [entry.split(".") for entry in ignore]
    longest = max(map(len, entries), default=1)
    ignored_names = {name for entry in entries for name in entry}

    def place(path: str) -> tuple[str, ...]:
        """The end of a path, as far as it can decide whether a field further down is ignored."""
        names = without_indexes(path).split(".")[1:]
        end = names[max(0, len(names) - longest + 1) :]
        return tuple(name if name in ignored_names else "" for name in end)

    waiting = deque([("$", old, new)])
    seen: set[tuple[Node, Node, tuple[str, ...]]] = set()
    while waiting:
        path, old, new = waiting.popleft()
        if is_ignored(path, ignore) or groups.same(old, new) or (old, new, place(path)) in seen:
            continue
        seen.add((old, new, place(path)))
        if (inner_old := _unless_null(old)) and (inner_new := _unless_null(new)):
            waiting.append((path, inner_old, inner_new))
            continue
        before, after = dict(old.content), dict(new.content)
        shared = False
        if "properties" in before and "properties" in after:
            shared = True
            fields, new_fields = before.pop("properties"), after.pop("properties")
            required, new_required = before.pop("required", []), after.pop("required", [])
            for name in {**fields, **new_fields}:
                child = f"{path}.{name}"
                if is_ignored(child, ignore):
                    continue
                if name not in new_fields:
                    yield OutputDifference("removed", child, fields[name], None)
                elif name not in fields:
                    # The old schema may already have given a type to fields it does not name.
                    others = before.get("additionalProperties")
                    known = others is None or groups.same(others, new_fields[name])
                    yield OutputDifference(
                        "added" if known else "type", child, others, new_fields[name]
                    )
                else:
                    if (name in required) != (name in new_required):
                        kind: _Kind = "maybe_missing" if name in required else "always_present"
                        yield OutputDifference(kind, child, fields[name], new_fields[name])
                    waiting.append((child, fields[name], new_fields[name]))
        for key, suffix in (("items", "[]"), ("additionalProperties", ".*")):
            if key in before and key in after:
                shared = True
                waiting.append((path + suffix, before.pop(key), after.pop(key)))
        if shared and ("type" in before) != ("type" in after):
            before.pop("type", None)  # Implied by the fields or items that both describe.
            after.pop("type", None)
        if not groups.same_content(before, after):
            yield OutputDifference("type", path, before, after)


def _unless_null(schema: Node) -> Node | None:
    """The schema inside an optional one, such as `anyOf: [order, null]`."""
    options = schema.content.get("anyOf", [])
    others = [option for option in options if option.content != {"type": "null"}]
    only_choice = set(schema.content) == {"anyOf"}
    return others[0] if only_choice and (len(others), len(options)) == (1, 2) else None


# --- A tool versus its recorded version -----------------------------------------------------


def compare_tool_versions(old: Tool, new: Tool) -> SchemaChanges:
    changes = SchemaChanges()
    _input_changes(_tool_input(old), _tool_input(new), changes)
    before, after = (_output_shape(_tool_output(tool)) for tool in (old, new))
    for item in _output_differences(before, after, []):
        name, path = item.path.rpartition(".")[2], f"output{item.path.removeprefix('$')}"
        if item.kind == "added":
            changes.compatible.append(f"Output field '{name}' was added.")
        elif item.kind == "always_present":
            changes.compatible.append(f"Output field '{name}' is now always present.")
        elif item.kind == "maybe_missing":
            _breaking(changes, path, f"Output field '{name}' can now be missing.", True, False)
        elif item.kind == "removed":
            _breaking(changes, path, f"Output field '{name}' was removed.", show(item.old), None)
        else:
            _breaking(changes, path, "The output type changed.", show(item.old), show(item.new))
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


def _object_rules(schema: Node) -> Node:
    """Keep constraints on the argument object. Named arguments get individual findings."""
    rules = dict(schema.content)
    fields = rules.pop("properties", {})
    required = [key for key in rules.pop("required", []) if key not in fields]
    if required:
        rules["required"] = required
    return Node(lambda: rules)


def _input_changes(before: Node, after: Node, changes: SchemaChanges) -> None:
    old, new = _tool_parameters(before), _tool_parameters(after)
    old_rules, new_rules = _object_rules(before), _object_rules(after)
    groups = Groups(before, after, old_rules, new_rules)
    if not groups.same(old_rules, new_rules):
        if _accepts_all(new_rules, old_rules, groups):
            changes.compatible.append("The input object accepts more values.")
        else:
            left, right = _only_differences(old_rules, new_rules, groups)
            _breaking(changes, "arguments", "The input object has different rules.", left, right)
    others = before.content.get("additionalProperties")
    for name in {**old, **new}:
        path = f"arguments.{name}"
        if name not in new:
            message = f"Argument '{name}' was removed."
            _breaking(changes, path, message, show(old[name].schema), None)
        elif name not in old:
            if new[name].required:
                message = f"Required argument '{name}' was added."
                _breaking(changes, path, message, None, show(new[name].schema))
            elif others is not None and not _accepts_all(new[name].schema, others, groups):
                message = f"Argument '{name}' no longer accepts all previous values."
                _breaking(changes, path, message, show(others), show(new[name].schema))
            else:
                changes.compatible.append(f"Optional argument '{name}' was added.")
        else:
            if new[name].required and not old[name].required:
                _breaking(changes, path, f"Argument '{name}' became required.", False, True)
            elif old[name].required and not new[name].required:
                changes.compatible.append(f"Argument '{name}' became optional.")
            if not groups.same(old[name].schema, new[name].schema):
                if _accepts_all(new[name].schema, old[name].schema, groups):
                    changes.compatible.append(f"Argument '{name}' accepts more values.")
                else:
                    left, right = _only_differences(old[name].schema, new[name].schema, groups)
                    message = f"Argument '{name}' follows different validation rules."
                    _breaking(changes, path, message, left, right)


_Pair = tuple[Node, Node]


def _accepts_all(new: Node, old: Node, groups: Groups) -> bool:
    """Whether every value that `old` accepts is accepted by `new`. In doubt, the answer is no.

    The answer depends on further pairs of schemas, which can lead back to earlier ones. So all of
    them are assumed to be compatible at first. Those that are not are then ruled out, along with
    the ones that depend on them, until nothing changes any more.
    """
    conditions: dict[_Pair, list[list[_Pair]] | None] = {}
    waiting = [(new, old)]
    while waiting:
        pair = waiting.pop()
        if pair not in conditions:
            conditions[pair] = _conditions(*pair, groups)
            waiting += [item for group in conditions[pair] or [] for item in group]
    failed: set[_Pair] = set()
    while True:
        more = {
            pair
            for pair, needed in conditions.items()
            if needed is None or any(failed.issuperset(group) for group in needed)
        }
        if more == failed:
            return (new, old) not in failed
        failed = more


def _conditions(new: Node, old: Node, groups: Groups) -> list[list[_Pair]] | None:
    """Which other pairs must be compatible for this one to be: at least one from every list.

    The result is None if the pair cannot be compatible or nobody can say.
    """
    if groups.same(new, old) or accepts_nothing(old):
        return []
    if "oneOf" in old.content and "anyOf" not in old.content and "anyOf" in new.content:
        # Requiring at least one of the same alternatives relaxes an exclusive choice.
        relaxed = dict(old.content)
        relaxed["anyOf"] = relaxed.pop("oneOf")
        if groups.same_content(new.content, relaxed):
            return []
    if "anyOf" in old.content:
        return [[(new, option)] for option in old.options]
    if "anyOf" in new.content:
        return [[(option, old) for option in new.options]]
    before, after = old.content, new.content
    # Not a constraint, but a different default changes calls that leave the argument out.
    if as_text(before.get("default")) != as_text(after.get("default")):
        return None
    if before.keys() - after.keys() - _RESTRICTIONS - {"default"}:
        return None
    # `items` applies to what `prefixItems` leaves over, so its meaning changes with it.
    if "items" in after and len(before.get("prefixItems", [])) != len(after.get("prefixItems", [])):
        return None
    result: list[list[_Pair]] = []
    for key in after.keys() - {"default"}:
        pairs = _keeps(key, after, before, groups)
        if pairs is None:
            return None
        result += [[pair] for pair in pairs]
    return result


def _keeps(key: str, new: Schema, old: Schema, groups: Groups) -> list[_Pair] | None:
    """The pairs that must be compatible for one keyword of the new schema to rule out nothing.

    The result is None if it rules out something that the old schema accepts.
    """
    limit = new[key]
    fine: list[_Pair] = []
    if key == "type":
        if "enum" in old:
            return fine if all(has_type(value, limit) for value in old["enum"]) else None
        same = old.get("type") == limit or (old.get("type"), limit) == ("integer", "number")
        return fine if same else None
    if key == "required":
        return fine if set(limit) <= set(old.get("required", [])) else None
    if key not in old:
        return None
    if key == "enum":
        return fine if all(is_one_of(value, limit) for value in old["enum"]) else None
    if key in LOWER_BOUNDS:
        return fine if old[key] >= limit else None
    if key in UPPER_BOUNDS:
        return fine if old[key] <= limit else None
    if key in ("items", "propertyNames"):
        return [(limit, old[key])]
    if key == "prefixItems":
        return list(zip(limit, old[key], strict=True)) if len(limit) == len(old[key]) else None
    if key == "properties":
        if old[key].keys() - limit.keys():
            return None
        pairs = [(limit[name], item) for name, item in old[key].items()]
        # A new optional field is compatible, unless the old schema gave such fields a type.
        others = old.get("additionalProperties")
        if others is None and old.keys() & {"allOf", "patternProperties"}:
            others = ANYTHING  # They may have a type. Only one that accepts everything is safe.
        if others is not None:
            pairs += [(item, others) for name, item in limit.items() if name not in old[key]]
        return pairs
    if key == "additionalProperties":
        named = new.get("properties", {})
        fields = old.get("properties", {})
        return [(limit, old[key])] + [(limit, fields[name]) for name in fields if name not in named]
    return fine if groups.same_content({key: limit}, {key: old[key]}) else None
