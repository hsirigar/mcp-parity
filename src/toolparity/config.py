"""The YAML configuration: loading, environment variables, and validation."""

import json
import os
import re
from collections import Counter
from collections.abc import Iterator
from collections.abc import Mapping as MappingABC
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import quote, urlsplit

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from toolparity.errors import ConfigError
from toolparity.models import Dimension, Outcome

ANONYMOUS = "anonymous"
# Two interfaces that agree prove nothing about these, so a case must state what is correct.
SECURITY_DIMENSIONS = {
    Dimension.AUTHENTICATION,
    Dimension.AUTHORIZATION,
    Dimension.TENANT_ISOLATION,
}
_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_YAML_TOKEN = re.compile(r"('(?:<[a-z -]+>|[^\w\s]|\\t)')")
_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
# Names that do not say which kind of record they identify.
_GENERIC_NAMES = {"id", "uuid", "key", "name", "slug"}


def _http_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        valid = parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0
    except ValueError:  # The original message can quote a password.
        valid = False
    if not valid:
        raise ValueError(
            "must be an absolute http:// or https:// URL, in which special characters of a user "
            "name or password are percent-encoded"
        )
    return value


def is_local(url: str) -> bool:
    """Whether an address leads to this computer."""
    host = (urlsplit(url).hostname or "").rstrip(".")
    try:
        address = ip_address(host)
    except ValueError:
        return host == "localhost" or host.endswith(".localhost")
    return address.is_loopback or address.is_unspecified


def _regex(value: str) -> str:
    try:
        re.compile(value)
    except re.error as exc:
        raise ValueError(f"invalid regular expression: {exc}") from exc
    return value


def _as_list(value: Any) -> Any:
    return [value] if isinstance(value, str) else value


class _Loader(yaml.SafeLoader):
    """Keeps unquoted dates as text. JSON has no dates, so a contract cannot mean one."""


_Loader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


class _ConfigLoader(_Loader):
    """Rejects a key that is written twice. YAML forbids that, but PyYAML keeps the last value."""

    def compose_mapping_node(self, anchor: Any) -> yaml.MappingNode:
        # Later, `<<` has added the keys that a mapping may override.
        node: yaml.MappingNode = super().compose_mapping_node(anchor)
        first_lines: dict[Any, int] = {}
        for key_node, _ in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                continue
            merges = key_node.tag == "tag:yaml.org,2002:merge"
            key = key_node.tag if merges else self.construct_object(key_node)
            if key in first_lines:
                # The key itself is not shown. After a forgotten colon it can be a credential.
                problem = f"this key is already used in line {first_lines[key]}"
                raise yaml.constructor.ConstructorError(None, None, problem, key_node.start_mark)
            first_lines[key] = key_node.start_mark.line + 1
        return node


HttpUrl = Annotated[str, AfterValidator(_http_url)]
Regex = Annotated[str, AfterValidator(_regex)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Target(StrictModel):
    base_url: HttpUrl
    # An absolute URL, or a path resolved against base_url.
    mcp_url: str = "/mcp"
    openapi_url: str = "/openapi.json"

    @model_validator(mode="after")
    def _check_urls(self) -> Self:
        _http_url(self.resolved_mcp_url)
        _http_url(self.resolved_openapi_url)
        return self

    def _resolve(self, url: str) -> str:
        return self.base_url.rstrip("/") + url if url.startswith("/") else url

    @property
    def resolved_mcp_url(self) -> str:
        return self._resolve(self.mcp_url)

    @property
    def resolved_openapi_url(self) -> str:
        return self._resolve(self.openapi_url)


class Identity(StrictModel):
    """Who a request is made as. Values are secrets: they are never written to disk."""

    bearer_token: str | None = Field(default=None, repr=False)
    headers: dict[str, str] = Field(default_factory=dict, repr=False)
    rest_headers: dict[str, str] = Field(default_factory=dict, repr=False)
    mcp_headers: dict[str, str] = Field(default_factory=dict, repr=False)
    # Names of headers that hold no credential, such as a tenant. All others are redacted.
    public_headers: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> Self:
        for headers in (self.headers, self.rest_headers, self.mcp_headers):
            if len({name.lower() for name in headers}) < len(headers):
                # Without the name. After a forgotten colon it can contain a credential.
                raise ValueError("a header is set twice, because upper and lower case are the same")
            if not "".join([*headers, *headers.values(), self.bearer_token or ""]).isascii():
                raise ValueError(
                    "a token or header has a character that HTTP cannot send in a header"
                )
        return self

    def _merged(self, own: dict[str, str]) -> dict[str, str]:
        """Each header once, whatever its case. A server that gets two may use either of them."""
        bearer = {"Authorization": f"Bearer {self.bearer_token}"} if self.bearer_token else {}
        merged = {
            name.lower(): (name, value)
            for headers in (bearer, self.headers, own)
            for name, value in headers.items()
        }
        return dict(merged.values())

    def for_rest(self) -> dict[str, str]:
        return self._merged(self.rest_headers)

    def for_mcp(self) -> dict[str, str]:
        return self._merged(self.mcp_headers)


class ErrorPattern(StrictModel):
    """Categorizes MCP tool errors, which are plain text."""

    pattern: Regex
    outcome: Outcome

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.outcome in (Outcome.SUCCESS, Outcome.TRANSPORT_ERROR):
            raise ValueError("an MCP error pattern must map to an error returned by the tool")
        return self


class Normalize(StrictModel):
    """How responses are made comparable. Mapping settings extend the global ones."""

    ignore_fields: list[str] = Field(default_factory=list)
    rename_mcp_fields: dict[str, str] = Field(default_factory=dict)
    ignore_order: bool | None = None
    null_equals_missing: bool | None = None
    float_tolerance: Annotated[float, Field(ge=0)] | None = None
    # False if REST and MCP answer differently on purpose, for example with JSON and with prose.
    # Everything except the data is still checked.
    compare_data: bool | None = None

    def merged_with(self, other: "Normalize") -> "Normalize":
        overrides = other.model_dump(exclude_none=True)
        overrides["ignore_fields"] = [*self.ignore_fields, *other.ignore_fields]
        overrides["rename_mcp_fields"] = self.rename_mcp_fields | other.rename_mcp_fields
        return self.model_copy(update=overrides)


def as_text(value: Any) -> str:
    """Write a value for the address: text as it is, and anything else as JSON."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class RestEndpoint(StrictModel):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    path: Annotated[str, Field(pattern=r"^/")]
    # The path to look up in the OpenAPI document, if that has fixed parts where `path` has
    # parameters. Some APIs describe `/tables/orders` and `/tables/items`, not `/tables/{table}`.
    openapi_path: Annotated[str, Field(pattern=r"^/")] | None = None
    # MCP argument name -> REST parameter name, where they differ.
    arg_names: dict[str, str] = Field(default_factory=dict)
    # Arguments sent in the query string of a POST, PUT, or PATCH instead of the JSON body.
    query_args: list[str] = Field(default_factory=list)
    # An argument whose value is the entire JSON body. Without one, the body is an object of all
    # remaining arguments, which can be empty. With one, every other argument of a case has to be in
    # the path, in `query_args`, or in the `mcp_args` of the case.
    body_arg: str | None = None
    result_path: str | None = None

    @property
    def path_params(self) -> list[str]:
        return _PLACEHOLDER.findall(self.path)

    def place(self, args: dict[str, Any]) -> Iterator[tuple[str, str, str, Any]]:
        """Each argument, the part of the request it goes into, its name there, and its value."""
        for arg, value in args.items():
            name = self.arg_names.get(arg, arg)
            if name in self.path_params:
                yield arg, "path", name, value
            elif arg == self.body_arg:
                yield arg, "body", name, value
            elif self.has_body and arg not in self.query_args:
                yield arg, "field", name, value
            elif value is not None:  # A query string cannot contain null.
                yield arg, "query", name, value

    def fill_path(self, args: dict[str, Any]) -> str:
        """The path with the arguments in place of its parameters."""
        values = {name: value for _, part, name, value in self.place(args) if part == "path"}
        return _PLACEHOLDER.sub(lambda name: quote(as_text(values[name[1]]), safe=""), self.path)

    def record(self, args: dict[str, Any]) -> str | None:
        """The address of the record that a request is about: up to the last parameter."""
        cut = self.model_copy(update={"path": self.path[: self.path.rfind("}") + 1]})
        given = {self.arg_names.get(arg, arg) for arg in args}
        return cut.fill_path(args) if cut.path and given.issuperset(cut.path_params) else None

    @property
    def has_body(self) -> bool:
        return self.method in ("POST", "PUT", "PATCH")

    def __str__(self) -> str:
        return f"{self.method} {self.path}"


class McpTool(StrictModel):
    tool: str
    result_path: str | None = None
    # For servers that return a list as one text block per item, without structured content.
    # Several blocks are always read as a list. This also covers lists of one item or none.
    blocks_are_items: bool = False


class Expectation(StrictModel):
    """What both interfaces must do, regardless of whether they agree."""

    outcome: Annotated[list[Outcome], BeforeValidator(_as_list), Field(min_length=1)] = Field(
        default_factory=lambda: [Outcome.SUCCESS]
    )
    # A subset of the normalized response. Lists must match in length. An explicit null means that
    # the response must not contain any data.
    body: Any = None
    must_not_contain: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if Outcome.TRANSPORT_ERROR in self.outcome:
            raise ValueError("transport_error cannot be an expected outcome")
        if self.checks_body and Outcome.SUCCESS not in self.outcome:
            raise ValueError("'body' is only checked for successful calls")
        return self

    @property
    def checks_body(self) -> bool:
        return "body" in self.model_fields_set


class Case(StrictModel):
    name: str
    dimension: Dimension = Dimension.RESPONSE
    identity: str = Field(default=ANONYMOUS, alias="as")
    # Under their MCP names, for both interfaces.
    args: dict[str, Any] = Field(default_factory=dict)
    # Changes to `args` for one interface, so that a write can use a different record on each.
    rest_args: dict[str, Any] = Field(default_factory=dict)
    mcp_args: dict[str, Any] = Field(default_factory=dict)
    # Without it both interfaces must succeed. Two rejections, for example of an expired token,
    # are not agreement.
    expect: Expectation = Field(default_factory=Expectation)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.dimension in (Dimension.SCHEMA, Dimension.REGRESSION):
            raise ValueError(f"'{self.dimension}' checks are generated, not written as cases")
        stated = "outcome" in self.expect.model_fields_set
        if self.dimension in SECURITY_DIMENSIONS and not stated:
            raise ValueError(
                f"'{self.name}' is a case about {self.dimension}, so it needs 'expect.outcome', "
                "such as success or not_found: REST and MCP can agree on the wrong decision"
            )
        try:
            json.dumps([self.for_rest, self.for_mcp], allow_nan=False, ensure_ascii=False).encode()
        except (TypeError, ValueError) as exc:
            raise ValueError(f"arguments must be JSON values: {exc}") from exc
        return self

    @property
    def for_rest(self) -> dict[str, Any]:
        return self.args | self.rest_args

    @property
    def for_mcp(self) -> dict[str, Any]:
        return self.args | self.mcp_args


class Mapping(StrictModel):
    name: str
    rest: RestEndpoint
    mcp: McpTool
    # Only tools explicitly marked read-only are recorded or replayed.
    read_only: bool = False
    check_schema: bool = True
    require_output_schema: bool = False
    # MCP arguments that intentionally have no REST counterpart, or the reverse.
    schema_ignore: list[str] = Field(default_factory=list)
    normalize: Normalize = Field(default_factory=Normalize)
    cases: list[Case] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.require_output_schema and not self.check_schema:
            raise ValueError("'require_output_schema' needs 'check_schema: true'")
        counts = Counter(case.name for case in self.cases)
        if duplicates := [name for name, count in counts.items() if count > 1]:
            raise ValueError(f"duplicate case names: {sorted(duplicates)}")
        for case in self.cases:
            self.check_case(case)
        return self

    def check_case(self, case: Case) -> None:
        """Raise a ValueError if REST would not receive every argument of the case."""
        sent = {self.rest.arg_names.get(arg, arg) for arg in case.for_rest}
        if missing := set(self.rest.path_params) - sent:
            raise ValueError(
                f"case '{case.name}' has no argument for path parameter(s) {sorted(missing)}"
            )
        placed = list(self.rest.place(case.for_rest))
        lost = sorted(arg for arg, part, _, _ in placed if part == "field")
        if self.rest.body_arg and lost:
            raise ValueError(
                f"case '{case.name}' would not send {lost} to REST, because the argument "
                f"'{self.rest.body_arg}' is the whole body. List it in 'query_args' if REST "
                "needs it, or move it to 'mcp_args' if only the tool does"
            )
        places = [(part, name) for _, part, name, _ in placed]
        if clashes := {name for part, name in places if places.count((part, name)) > 1}:
            raise ValueError(
                f"case '{case.name}' has more than one argument that is called "
                f"{sorted(clashes)} in the REST request, so only one of them would be sent"
            )
        filled = set(self.rest.fill_path(case.for_rest).split("/"))
        if (filled - set(self.rest.path.split("/"))) & {".", ".."}:
            # HTTP clients resolve these before they send the request.
            raise ValueError(
                f"case '{case.name}' puts '.' or '..' into the path {self.rest.path}, "
                "so the REST request would go to another endpoint"
            )


class ParityConfig(StrictModel):
    version: Literal[1]
    name: str
    target: Target
    timeout_seconds: Annotated[float, Field(gt=0)] = 10
    identities: dict[str, Identity] = Field(default_factory=dict)
    # Identity used to read the OpenAPI document and the tool list.
    discovery_identity: str = ANONYMOUS
    error_patterns: list[ErrorPattern] = Field(default_factory=list)
    normalize: Normalize = Field(default_factory=Normalize)
    # Names of further response fields whose values never appear in a report or recording.
    redact_fields: list[str] = Field(default_factory=list)
    recording: Path = Path("recordings/baseline.json")
    mappings: Annotated[list[Mapping], Field(min_length=1)]

    @model_validator(mode="after")
    def _check(self) -> Self:
        if ANONYMOUS in self.identities:
            raise ValueError(
                "'anonymous' is reserved for requests without credentials. "
                "Choose another identity name and select it with 'as'."
            )
        counts = Counter(mapping.name for mapping in self.mappings)
        if duplicates := [name for name, count in counts.items() if count > 1]:
            raise ValueError(f"duplicate mapping names: {sorted(duplicates)}")
        used = {case.identity for mapping in self.mappings for case in mapping.cases}
        if unknown := (used | {self.discovery_identity}) - {*self.identities, ANONYMOUS}:
            raise ValueError(f"undefined identities: {sorted(unknown)}")
        return self

    def identity(self, name: str) -> Identity:
        if name == ANONYMOUS:
            return Identity()
        try:
            return self.identities[name]
        except KeyError:
            raise ConfigError(f"identity '{name}' is not defined in the configuration") from None

    def normalize_for(self, mapping: Mapping) -> Normalize:
        return self.normalize.merged_with(mapping.normalize)

    def unproven_records(self, mapping: Mapping, case: Case) -> list[str]:
        """The records that a case expects to be hidden, but that no other case shows to exist.

        A record that was never created is hidden from everybody, whatever the application does.
        """
        hidden = Outcome.NOT_FOUND in case.expect.outcome
        if case.dimension not in SECURITY_DIMENSIONS or not hidden:
            return []
        records = {mapping.rest.record(args): args for args in (case.for_rest, case.for_mcp)}
        return [
            address
            for address, args in records.items()
            if address and not self._is_proven(address, mapping, args)
        ]

    def _is_proven(self, address: str, mapping: Mapping, args: dict[str, Any]) -> bool:
        """Whether a case that must succeed is about this record, or names it in its body."""
        last = mapping.rest.path_params[-1]
        named = {
            (key, as_text(value))
            for arg, _, name, value in mapping.rest.place(args)
            if name == last
            for key in {arg, name} - _GENERIC_NAMES
        }
        for other in self.mappings:
            for case in other.cases:
                if case.expect.outcome != [Outcome.SUCCESS]:
                    continue
                for seen in (other.rest.record(case.for_rest), other.rest.record(case.for_mcp)):
                    if seen and f"{seen}/".startswith(f"{address}/"):
                        return True
                body = case.expect.body if isinstance(case.expect.body, dict) else {}
                if named & {(key, as_text(value)) for key, value in body.items()}:
                    return True
        return False


def _expand(value: Any, environ: MappingABC[str, str]) -> Any:
    """Replace ${NAME} and ${NAME:-default} in every string value."""
    if isinstance(value, dict):
        return {key: _expand(item, environ) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand(item, environ) for item in value]
    if not isinstance(value, str):
        return value

    def replace(match: re.Match[str]) -> str:
        name, default = match.groups()
        resolved = environ.get(name) or default
        if resolved is None:
            raise ConfigError(f"environment variable {name} is not set")
        return resolved

    return _ENV.sub(replace, value)


def parse_yaml(text: str, *, repeated_keys: bool = True) -> Any:
    loader = _Loader if repeated_keys else _ConfigLoader
    try:
        return yaml.load(text, Loader=loader)  # noqa: S506 (both are a SafeLoader)
    except (yaml.YAMLError, ValueError) as exc:  # PyYAML lets some ValueErrors through.
        raise ValueError(_yaml_problem(exc)) from None


def _yaml_problem(exc: Exception) -> str:
    """Describe a YAML error without quoting the file, which can contain credentials.

    PyYAML shows the line itself, and names such as an alias or a tag. Only its own token names
    and single punctuation characters are kept, because these are often what helps.
    """
    if not isinstance(exc, yaml.MarkedYAMLError) or not exc.problem:
        return "it contains a value or character that cannot be read"
    parts = _YAML_TOKEN.split(exc.problem)
    parts[::2] = [re.sub(r"[\"'].*", "(hidden)", part, flags=re.DOTALL) for part in parts[::2]]
    line = f"line {exc.problem_mark.line + 1}: " if exc.problem_mark else ""
    return line + "".join(parts)


def _setting(location: tuple[str | int, ...]) -> str:
    """Name a setting. After a forgotten colon, a credential can be part of a name."""
    parts = [str(part) for part in location]
    if parts[:1] == ["identities"]:
        known = Identity.model_fields
        parts[2:] = [part if part in known else "(hidden)" for part in parts[2:]]
        if parts[2:] == ["(hidden)"]:
            parts[2] = f"(hidden, expected one of: {', '.join(known)})"
    return ".".join(parts) or "(top level)"


def validate_config(
    raw: dict[str, Any], source: str, environ: MappingABC[str, str] | None = None
) -> ParityConfig:
    try:
        return ParityConfig.model_validate(_expand(raw, os.environ if environ is None else environ))
    except ValidationError as exc:
        # `input` is left out: it can contain credentials.
        problems = [
            f"  {_setting(error['loc'])}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        ]
        raise ConfigError(
            f"{source} is not a valid configuration:\n" + "\n".join(problems)
        ) from None


def load_config(
    path: Path,
    *,
    base_url: str | None = None,
    mcp_url: str | None = None,
    environ: MappingABC[str, str] | None = None,
) -> ParityConfig:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from exc
    except UnicodeDecodeError:
        raise ConfigError(f"{path} is not valid YAML: it is not UTF-8 text") from None
    try:
        raw = parse_yaml(text, repeated_keys=False)
    except ValueError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from None
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a YAML mapping")
    target = raw.get("target")
    if isinstance(target, dict):
        target.update({k: v for k, v in {"base_url": base_url, "mcp_url": mcp_url}.items() if v})
    config = validate_config(raw, str(path), environ)
    if not config.recording.is_absolute():
        config.recording = path.parent / config.recording
    return config
