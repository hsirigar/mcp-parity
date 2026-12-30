"""Draft a contract from the OpenAPI document and the tool list of a running application.

The draft says which endpoint and tool belong together. It never says which answers are correct:
taken from the application, they would approve its mistakes too.
"""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

import yaml
from mcp_types import Tool

from toolparity.config import ParityConfig, RestEndpoint, validate_config
from toolparity.errors import ConfigError
from toolparity.mcp_client import unsafe_reason
from toolparity.runner import Session
from toolparity.schema import component, rest_parameters, tool_input, tool_parameters
from toolparity.schema_graph import Document

IDENTITY = "me"
_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
# Words that start the names of tools and operations, and what they mean.
_VERBS = {
    **dict.fromkeys(("get", "read", "fetch", "show", "retrieve", "view", "check"), "read"),
    **dict.fromkeys(("list", "search", "find", "query", "lookup"), "read"),
    **dict.fromkeys(("create", "add", "new", "insert", "post", "make"), "create"),
    **dict.fromkeys(("update", "edit", "modify", "patch", "change", "set", "replace"), "update"),
    **dict.fromkeys(("delete", "remove", "destroy"), "delete"),
}
_METHOD_VERBS = {
    **{"GET": "read", "POST": "create", "PUT": "update", "PATCH": "update"},
    "DELETE": "delete",
}
# Words that say nothing about what an operation does.
_FILLER = {"service", "controller", "api", "the", "a", "an", "all", "by", "id", "for", "of"}
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


@dataclass(frozen=True)
class Operation:
    method: str
    path: str
    # Whether each parameter is required, by its place in the request.
    in_path: list[str]
    in_query: dict[str, bool]
    in_body: dict[str, bool]
    takes_body: bool
    names: list[str]

    @property
    def parameters(self) -> dict[str, bool]:
        return self.in_body | self.in_query | dict.fromkeys(self.in_path, True)

    def __str__(self) -> str:
        return f"{self.method} {self.path}"


@dataclass(frozen=True)
class Pair:
    tool: Tool
    operation: Operation
    endpoint: RestEndpoint
    # Whether the names only resemble each other.
    guessed: bool


@dataclass
class Draft:
    text: str
    pairs: list[Pair]
    # Tools without an endpoint, and the endpoints that fit equally well.
    unmatched: dict[str, list[str]] = field(default_factory=dict)


async def draft(
    base_url: str, mcp_url: str, openapi_url: str, token_variable: str | None = None
) -> Draft:
    target = {"base_url": base_url, "mcp_url": mcp_url, "openapi_url": openapi_url}
    for name, address in target.items():
        # The contract is meant to be committed.
        if re.search(r"//[^/]*@|\?", address) or "${" in address:
            raise ConfigError(
                f"{name} must not contain credentials, a query or a variable, because the contract "
                "will contain it. Add them there afterwards, as ${NAME}."
            )
    head: dict[str, Any] = {"version": 1, "name": "My API", "target": target}
    if token_variable is not None:
        if not _VARIABLE.fullmatch(token_variable):
            # Without the value, which can be the token itself.
            raise ConfigError("--token-env needs the name of an environment variable")
        head["identities"] = {IDENTITY: {"bearer_token": f"${{{token_variable}}}"}}
        head["discovery_identity"] = IDENTITY
    session = Session(_for_discovery(head))
    openapi = await session.openapi()
    tools = await session.list_tools()
    if not tools:
        raise ConfigError("the MCP server lists no tools. If it needs a token, use --token-env")

    title = openapi.get("info", {}).get("title")
    if isinstance(title, str) and title.strip() and _is_plain(title):
        head["name"] = title.strip()
    pairs, unmatched = match(openapi, list(tools.values()))
    if not pairs:
        raise ConfigError(
            f"none of the {len(tools)} tools could be matched with an endpoint by name. "
            "Write the mappings yourself, as shown in "
            "https://github.com/hsirigar/toolparity/blob/main/examples/your-app.yaml"
        )
    return Draft(_write(head, pairs, unmatched), pairs, unmatched)


def _for_discovery(head: dict[str, Any]) -> ParityConfig:
    # A contract needs a mapping. This one is never used.
    unused = {"name": "unused", "rest": {"path": "/"}, "mcp": {"tool": "unused"}}
    return validate_config({**head, "mappings": [unused]}, "the target")


# --- Matching -------------------------------------------------------------------------------


def match(openapi: dict[str, Any], tools: list[Tool]) -> tuple[list[Pair], dict[str, list[str]]]:
    """Find the endpoint of each tool, and leave out tools for which that is not clear."""
    operations = list(_operations(openapi))
    pairs: dict[str, Pair] = {}
    unmatched: dict[str, list[str]] = {}
    tools = [tool for tool in tools if _is_plain(tool.name)]
    for tool in tools:
        same = [op for op in operations if _same_name(tool.name, op.names)]
        if len(same) == 1:
            pairs[tool.name] = _pair(tool, same[0], guessed=False)
    taken = {id(pair.operation) for pair in pairs.values()}
    free = [operation for operation in operations if id(operation) not in taken]
    for tool in tools:
        if tool.name in pairs:
            continue
        fitting = [op for op in free if _is_similar(tool.name, op) and _fills_path(tool, op)]
        scores = {id(op): _shared_arguments(tool, op) for op in fitting}
        best = [op for op in fitting if scores[id(op)] == max(scores.values())]
        if len(best) == 1:
            pairs[tool.name] = _pair(tool, best[0], guessed=True)
        else:
            unmatched[tool.name] = [str(operation) for operation in best]
    return [pairs[tool.name] for tool in tools if tool.name in pairs], unmatched


def _operations(openapi: dict[str, Any]) -> Iterator[Operation]:
    for path, item in openapi["paths"].items():
        if not path.startswith("/") or not _is_plain(path) or not isinstance(item, dict):
            continue
        for method in _METHODS:
            content = item.get(method.lower())
            if not isinstance(content, dict):
                continue
            listed = [*(item.get("parameters") or []), *(content.get("parameters") or [])]
            places: dict[str, dict[str, bool]] = {"path": {}, "query": {}}
            for raw in listed:
                parameter = component(raw, openapi)
                if parameter.get("in") in places:
                    required = bool(parameter.get("required"))
                    places[parameter["in"]][str(parameter["name"])] = required
            endpoint = RestEndpoint.model_validate({"method": method, "path": path})
            merged = {**content, "parameters": listed}
            document = Document(openapi, for_requests=True)
            described = rest_parameters(openapi, merged, endpoint, document)
            elsewhere = places["path"].keys() | places["query"].keys()
            yield Operation(
                method=method,
                path=path,
                in_path=endpoint.path_params,
                in_query=places["query"],
                in_body={n: p.required for n, p in described.items() if n not in elsewhere},
                takes_body=endpoint.has_body and "requestBody" in content,
                names=_operation_names(content.get("operationId"), method, path),
            )


def _operation_names(identifier: Any, method: str, path: str) -> list[str]:
    if not isinstance(identifier, str):
        return []
    # FastAPI adds the path and the method to the name of the function.
    added = re.sub(r"\W", "_", path) + "_" + method.lower()
    return [identifier, *([identifier.removesuffix(added)] if identifier.endswith(added) else [])]


def _words(name: str) -> list[str]:
    parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)
    return [part.lower() for part in parts]


def _same_name(tool: str, names: Iterable[str]) -> bool:
    return any(_words(tool) == _words(name) != [] for name in names)


def _meaning(words: list[str]) -> tuple[str | None, list[str]]:
    """The kind of action, and what it is about, in the singular and without repetitions."""
    verb = next((_VERBS[word] for word in words if word in _VERBS), None)
    nouns = [_singular(word) for word in words if word not in _VERBS and word not in _FILLER]
    return verb, list(dict.fromkeys(nouns))


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if re.search(r"(ss|x|ch|sh)es$", word):
        return word[:-2]
    return word[:-1] if word.endswith("s") and not word.endswith(("ss", "us", "is")) else word


def _is_similar(tool: str, operation: Operation) -> bool:
    verb, nouns = _meaning(_words(tool))
    if not nouns:
        return False
    fixed = re.sub(r"\{[^{}]+\}|/v\d+(?=/)", "", operation.path)
    of_path = _METHOD_VERBS[operation.method], _meaning(_words(fixed))[1]
    meanings = [of_path, *(_meaning(_words(name)) for name in operation.names)]
    # A tool such as `quote` does not say what it does, so only its subject can be compared.
    return any(nouns == about and verb in (None, action) for action, about in meanings)


# --- Arguments ------------------------------------------------------------------------------


def _arguments(tool: Tool) -> dict[str, bool]:
    parameters = tool_parameters(tool_input(tool))
    return {name: item.required for name, item in parameters.items() if _is_plain(name)}


def _renamed(tool: Tool, operation: Operation) -> dict[str, str]:
    """Arguments of the tool that have another name in REST."""
    free = [name for name in _arguments(tool) if name not in operation.parameters]
    renamed: dict[str, str] = {}
    for name in operation.parameters:
        if name in _arguments(tool):
            continue
        fitting = [arg for arg in free if _words(arg) == _words(name)]
        if not fitting and name in operation.in_path:
            # `id` and `order_id`, for example.
            fitting = [arg for arg in free if _ends_alike(_words(arg), _words(name))]
        if len(fitting) == 1:
            renamed[fitting[0]] = name
            free.remove(fitting[0])
    return renamed


def _ends_alike(one: list[str], other: list[str]) -> bool:
    shorter = min(len(one), len(other))
    return shorter > 0 and one[-shorter:] == other[-shorter:]


def _fills_path(tool: Tool, operation: Operation) -> bool:
    known = {*_arguments(tool), *_renamed(tool, operation).values()}
    return known.issuperset(operation.in_path)


def _shared_arguments(tool: Tool, operation: Operation) -> int:
    """How many arguments both have, minus those that only one of them has or needs."""
    renamed = _renamed(tool, operation)
    names = {renamed.get(name, name) for name in _arguments(tool)}
    needed = {name for name, required in operation.parameters.items() if required}
    known = operation.parameters.keys()
    return len(names & known) - len(names - known) - len(needed - names)


def _pair(tool: Tool, operation: Operation, *, guessed: bool) -> Pair:
    arguments = _arguments(tool)
    renamed = _renamed(tool, operation)
    names = {argument: renamed.get(argument, argument) for argument in arguments}
    settings: dict[str, Any] = {"method": operation.method, "path": operation.path}
    if renamed:
        settings["arg_names"] = renamed
    if operation.takes_body:
        if query := [arg for arg, name in names.items() if name in operation.in_query]:
            settings["query_args"] = query
        others = [arg for arg, name in names.items() if name not in operation.parameters]
        if len(others) == 1 and not operation.in_body.keys() & set(names.values()):
            settings["body_arg"] = others[0]
    return Pair(tool, operation, RestEndpoint.model_validate(settings), guessed)


# --- Writing --------------------------------------------------------------------------------


def _is_plain(text: str) -> bool:
    """Whether a name can be written to a contract, in which ${NAME} is a variable.

    The names come from a server, which must not be able to read variables of whoever runs this.
    """
    return "${" not in text and text.isprintable()


def _inline(value: Any) -> str:
    text = yaml.safe_dump(value, default_flow_style=True, sort_keys=False, width=float("inf"))
    text = text.removesuffix("...\n").strip()
    return f"{{ {text[1:-1]} }}" if isinstance(value, dict) and value else text


def _write(head: dict[str, Any], pairs: list[Pair], unmatched: dict[str, list[str]]) -> str:
    identity = [f"as: {IDENTITY}"] if "identities" in head else []
    lines = [
        "# Drafted by `toolparity init`. `toolparity check` can already compare the schemas of",
        "# these pairs. Add cases for what your application must do, above all who may see what.",
        "# ToolParity cannot know which answers are correct. All settings are described in",
        "# https://github.com/hsirigar/toolparity/blob/main/docs/contracts.md",
        f"version: {head['version']}",
        f"name: {_inline(head['name'])}",
        "",
        "target:",
        *(f"  {name}: {_inline(address)}" for name, address in head["target"].items()),
        "",
    ]
    if identity:
        token = _inline(head["identities"][IDENTITY])
        lines += ["identities:", f"  {IDENTITY}: {token}", f"discovery_identity: {IDENTITY}", ""]
    lines.append("mappings:")
    for pair in pairs:
        lines += [*_mapping(pair, identity), ""]
    if unmatched:
        lines.append("# No endpoint was found for these tools:")
        for name, fitting in unmatched.items():
            hint = f" (it could be {' or '.join(fitting)})" if fitting else ""
            lines.append(f"#   {name}{hint}")
    return "\n".join(lines).rstrip() + "\n"


def _mapping(pair: Pair, identity: list[str]) -> list[str]:
    tool, operation = pair.tool, pair.operation
    rest = pair.endpoint.model_dump(exclude_unset=True)
    note = " # guessed: check that both do the same" if pair.guessed else ""
    lines = [
        f"  - name: {_inline(tool.name)}{note}",
        f"    rest: {_inline(rest)}",
        f"    mcp: {_inline({'tool': tool.name})}",
    ]
    declared = bool(tool.annotations and tool.annotations.read_only_hint)
    reads = operation.method == "GET" and unsafe_reason(tool) is None
    if reads and declared:
        lines.append("    read_only: true")
    arguments = _arguments(tool)
    needed = [name for name, required in arguments.items() if required]
    reads = reads and (declared or _meaning(_words(tool.name))[0] == "read")
    if reads and not needed and not any(operation.parameters.values()):
        # Calling it changes nothing, and that both must give the same answer is no guess.
        return [
            *lines,
            "    cases:",
            "      - name: same answer",
            *(f"        {line}" for line in identity),
        ]
    args = "{ " + ", ".join(f"{_inline(name)}: FILL_IN" for name in needed) + " }"
    case = ["cases:", "  - name: describe the case", *(f"    {line}" for line in identity)]
    if needed:
        case.append(f"    args: {args}")
    case.append("    expect: { outcome: FILL_IN }")
    return [*lines, *(f"    # {line}" for line in case)]
