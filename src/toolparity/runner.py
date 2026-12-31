"""Execute contract cases through both interfaces and judge the answers."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby
from typing import Any, TypeVar

from mcp_types import Tool

from toolparity import __version__
from toolparity.compare import MISSING, compare
from toolparity.config import (
    Case,
    Expectation,
    Mapping,
    Normalize,
    ParityConfig,
    RestEndpoint,
    is_local,
)
from toolparity.errors import ConfigError, RefusedError, TargetError
from toolparity.mcp_client import McpClient, unsafe_reason
from toolparity.models import (
    CheckResult,
    Dimension,
    Finding,
    Kind,
    Observation,
    Outcome,
    Report,
    Status,
)
from toolparity.normalize import canonical_value, observe_mcp, observe_rest
from toolparity.redact import Redactor, safe_url
from toolparity.rest_client import RestClient, build_request
from toolparity.schema import (
    compare_with_operation,
    find_operation,
    fitting_path,
    is_fastapi,
    requires_body,
)

_MASKED = (
    "MCP servers hide the details of unexpected exceptions. With FastMCP that is every exception "
    "except ToolError, including FastAPI's HTTPException. Raise ToolError with a message such as "
    "'not_found: ...'."
)
_UNCLASSIFIED = "Add an entry to 'error_patterns' so this message maps to an outcome."
_UNKNOWN_TOOL = (
    "The server says that it has no such tool. Check the name. Some servers also say this to "
    "callers who may not use a tool: then add an entry to 'error_patterns' that maps the message "
    "to 'forbidden', for example. It applies only to tools that the 'discovery_identity' can see."
)
_UNKNOWN_ENDPOINT = (
    "The OpenAPI document does not describe this endpoint, so the address itself can be wrong. "
    "Check 'rest.path' and the base URL. If they are correct, add a case that must succeed to this "
    "mapping."
)
_OPEN_MCP = (
    "Protecting a REST endpoint does not protect the MCP tool next to it. Authenticate MCP "
    "requests too, and enforce roles and tenants in code that both interfaces share."
)
_OPEN_FASTAPI = (
    " FastAPI dependencies do not apply to tools: pass a FastMCP provider to app.mcp(auth=...)."
)
_ASSUMED = (
    "A case without 'expect.outcome' must succeed. Check its credentials and arguments, or "
    "declare the outcome if this one is correct."
)
_NOT_COMPARED = "The data was not compared, because 'compare_data' is false."
_UNPROVEN = (
    "No case shows that {} exists, so this one would also pass if it was never created. Add a case "
    "in which someone who may see it must succeed."
)
_SECURITY = {Dimension.AUTHENTICATION, Dimension.AUTHORIZATION, Dimension.TENANT_ISOLATION}
_MOST_CALLS = 10
SCHEMA_CHECK = "tool schema matches OpenAPI"
T = TypeVar("T")
R = TypeVar("R")


@dataclass(frozen=True)
class Planned:
    """A call that is about to be made."""

    mapping: Mapping
    name: str
    # Who calls the tool, or None if only the REST endpoint is called.
    tool_caller: str | None


class Session:
    """A configuration together with the clients that act on it."""

    def __init__(
        self,
        config: ParityConfig,
        only: tuple[str, ...] = (),
        *,
        concurrency: int = 1,
        allow_writes: bool = False,
    ) -> None:
        if concurrency < 1:
            raise ConfigError("concurrency must be at least 1")
        self.concurrency = concurrency
        self.config = config
        target = config.target
        addresses = (target.base_url, target.resolved_mcp_url)
        # Where calls that can change data need permission, because it may be in use by others.
        self._protected = [
            safe_url(address) for address in addresses if not (allow_writes or is_local(address))
        ]
        self._only = [text.casefold() for text in only]
        self.rest = RestClient(config.target.base_url, config.timeout_seconds)
        self.mcp = McpClient(config.target.resolved_mcp_url, config.timeout_seconds)
        self.redactor = Redactor(config)
        self._openapi: dict[str, Any] | TargetError | None = None
        self._tools: dict[str, Tool] | None = None
        # Tools that any caller was shown. See `_find_tools`.
        self._found: dict[str, Tool] = {}

    def wants(self, check_id: str) -> bool:
        """Whether a check was selected with --only. Without it every check is."""
        return not self._only or any(text in check_id.casefold() for text in self._only)

    async def require_permission(self, calls: list[Planned]) -> None:
        """Refuse calls that can change data, or for which nobody can tell, unless allowed."""
        if not self._protected or not calls:
            return
        tools: dict[str, Tool] = {}
        no_answer: TargetError | None = None
        try:
            tools = await self._find_tools(calls)
        except TargetError as exc:
            no_answer = exc

        writes: list[str] = []
        unclear: list[str] = []
        for call in calls:
            tool = tools.get(call.mapping.mcp.tool)
            if call.mapping.rest.method != "GET" and not call.mapping.read_only:
                writes.append(call.name)
            elif call.tool_caller is None:
                continue
            elif tool is None:
                unclear.append(f"{call.name} (tool '{call.mapping.mcp.tool}')")
            elif unsafe_reason(tool):
                writes.append(call.name)
        if no_answer and not writes:
            raise no_answer
        problems = []
        if writes:
            problems.append(f"These can change data there:{listed(writes)}")
        if unclear and not no_answer:
            problems.append(
                "No caller can see the tools of these, so nobody can tell whether they change data "
                f"there:{listed(unclear)}\nCheck the names of the tools, and set "
                "'discovery_identity' to an identity that may list them."
            )
        if problems:
            raise ConfigError(
                f"{self._protected[0]} is not on this computer. "
                + "\n".join(problems)
                + "\nNothing was sent. If changing data there is intended, use --allow-writes "
                "(allow_writes=True in Python). If a POST changes nothing, mark its mapping "
                "'read_only: true'."
            )

    async def _find_tools(self, calls: list[Planned]) -> dict[str, Tool]:
        """What the server declares about the tools of these calls.

        Some servers show a tool only to those who may use it. If the discovery identity does not
        see one, the callers themselves are asked.
        """
        wanted = {call.mapping.mcp.tool for call in calls if call.tool_caller is not None}
        discovery = self.config.discovery_identity
        callers = [call.tool_caller for call in calls if call.tool_caller is not None]
        for identity in dict.fromkeys([discovery, *callers]):
            if self._found.keys() >= wanted:
                break
            with suppress(RefusedError):
                found = (
                    await self.list_tools()
                    if identity == discovery
                    else await self._list_tools_as(identity)
                )
                self._found = found | self._found
        return self._found

    async def list_tools(self, *, refresh: bool = False) -> dict[str, Tool]:
        if self._tools is None or refresh:
            self._tools = await self._list_tools_as(self.config.discovery_identity)
        return self._tools

    async def _list_tools_as(self, identity: str) -> dict[str, Tool]:
        try:
            return await self.mcp.list_tools(self.config.identity(identity).for_mcp())
        except TargetError as exc:
            # This message can reach the terminal without passing through a report.
            raise type(exc)(self.redactor.scrub(str(exc))) from None

    async def openapi(self) -> dict[str, Any]:
        """The OpenAPI document. It is requested only once, also if that fails."""
        if self._openapi is None:
            headers = self.config.identity(self.config.discovery_identity).for_rest()
            address = self.config.target.resolved_openapi_url
            try:
                self._openapi = await self.rest.fetch_openapi(address, headers)
            except TargetError as exc:
                self._openapi = exc
        if isinstance(self._openapi, TargetError):
            raise self._openapi
        return self._openapi

    async def uses_fastapi(self) -> bool:
        try:
            return is_fastapi(await self.openapi())
        except TargetError:
            return False

    async def observe_rest(self, mapping: Mapping, case: Case) -> Observation:
        headers = self.config.identity(case.identity).for_rest()
        body_required = await self._needs_empty_body(mapping, case)
        reply = await self.rest.call(mapping.rest, case.for_rest, headers, body_required)
        seen = observe_rest(reply, mapping.rest)
        if seen.outcome is Outcome.NOT_FOUND and not await self._has_endpoint(mapping):
            # A misspelled address must never count as a correct rejection.
            seen.outcome, seen.unknown_endpoint = Outcome.UNCLASSIFIED_ERROR, True
        return seen

    async def _has_endpoint(self, mapping: Mapping) -> bool:
        """Whether a 404 can be about a record. Without an OpenAPI document nobody can tell."""
        if any(case.expect.outcome == [Outcome.SUCCESS] for case in mapping.cases):
            return True  # With a wrong address, that case fails.
        try:
            openapi = await self.openapi()
        except TargetError:
            return True
        found = find_operation(openapi, mapping.rest) or fitting_path(openapi, mapping.rest)
        return found is not None

    async def _needs_empty_body(self, mapping: Mapping, case: Case) -> bool:
        """Whether a case without body fields must send `{}`. Only OpenAPI can tell."""
        endpoint = mapping.rest
        if not endpoint.has_body or endpoint.body_arg:
            return False
        if build_request(endpoint, case.for_rest)[2] is not None:
            return False
        try:
            return requires_body(await self.openapi(), endpoint)
        except TargetError:
            return False

    async def observe_mcp(
        self, mapping: Mapping, identity: str, args: dict[str, Any]
    ) -> Observation:
        headers = self.config.identity(identity).for_mcp()
        reply = await self.mcp.call(mapping.mcp.tool, args, headers)
        rename = self.config.normalize_for(mapping).rename_mcp_fields
        seen = observe_mcp(reply, mapping.mcp, self.config.error_patterns, rename)
        if seen.unknown_tool and not await self._offers(mapping.mcp.tool):
            # A misspelled name must never count as a correct rejection.
            seen.outcome = Outcome.UNCLASSIFIED_ERROR
        return seen

    async def _offers(self, tool: str) -> bool:
        """Whether the server has this tool, according to the discovery identity."""
        try:
            return tool in await self.list_tools()
        except TargetError:
            return False

    def report(self, command: str, started: float, results: list[CheckResult]) -> Report:
        """Build the report. Everything in it has been redacted."""
        if not results and self._only:
            raise ConfigError("no check matches --only")
        if not results:
            raise ConfigError("there is nothing to run: no mapping has cases or schema checks")
        return Report(
            toolkit_version=__version__,
            name=self.config.name,
            command=command,
            generated_at=datetime.now(UTC),
            duration_ms=elapsed_ms(started),
            rest_url=safe_url(self.config.target.base_url),
            mcp_url=safe_url(self.config.target.resolved_mcp_url),
            results=[self.redactor.scrub_result(result) for result in results],
        )


def listed(names: list[str]) -> str:
    """The first names, one per line, for an error message."""
    shown = "".join(f"\n  {name}" for name in names[:_MOST_CALLS])
    more = len(names) - _MOST_CALLS
    return f"{shown}\n  and {more} more" if more > 0 else shown


def elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


async def run_ordered(items: list[T], run: Callable[[T], Awaitable[R]], limit: int) -> list[R]:
    """Bound the number of live tasks and preserve contract order, even on slow targets."""
    if limit == 1 or len(items) < 2:
        return [await run(item) for item in items]
    pending = enumerate(items)
    completed: dict[int, R] = {}

    async def worker() -> None:
        for index, item in pending:
            completed[index] = await run(item)

    async with asyncio.TaskGroup() as group:
        for _ in range(min(limit, len(items))):
            group.create_task(worker())
    return [completed[index] for index in range(len(items))]


async def run_checks(session: Session) -> list[CheckResult]:
    cases = [
        (mapping, case)
        for mapping in session.config.mappings
        for case in mapping.cases
        if session.wants(f"{mapping.name}::{case.name}")
    ]
    planned = [Planned(m, f"{m.name}::{case.name}", case.identity) for m, case in cases]
    try:
        await session.require_permission(planned)
    except TargetError as exc:
        # Without an answer nobody can tell which tools change data.
        return await check_schemas(session) + [_unsent(m, case, exc) for m, case in cases]
    results = await check_schemas(session)
    tools: dict[str, Tool] = {}
    if session.concurrency > 1 and any(m.read_only and m.rest.method == "GET" for m, _ in cases):
        # If discovery is unavailable, keep the original serial order.
        with suppress(TargetError):
            tools = await session.list_tools()

    def independent(pair: tuple[Mapping, Case]) -> bool:
        mapping, _ = pair
        tool = tools.get(mapping.mcp.tool)
        return (
            mapping.read_only
            and mapping.rest.method == "GET"
            and tool is not None
            and unsafe_reason(tool) is None
        )

    async def execute(pair: tuple[Mapping, Case]) -> CheckResult:
        return await run_case(session, *pair)

    # Each write waits for all earlier reads and finishes before later cases start.
    for parallel, batch in groupby(cases, independent):
        limit = session.concurrency if parallel else 1
        results.extend(await run_ordered(list(batch), execute, limit))
    return results


async def run_case(session: Session, mapping: Mapping, case: Case) -> CheckResult:
    started = time.perf_counter()
    rest = await session.observe_rest(mapping, case)
    mcp = await session.observe_mcp(mapping, case.identity, case.for_mcp)
    options = session.config.normalize_for(mapping)
    findings = judge(case, rest, mcp, options)
    for finding in findings:
        if finding.hint == _OPEN_MCP and await session.uses_fastapi():
            finding.hint += _OPEN_FASTAPI
    unreachable = Outcome.TRANSPORT_ERROR in (rest.outcome, mcp.outcome)
    notes = mcp.notes if findings else []
    if options.compare_data is False and rest.outcome is mcp.outcome is Outcome.SUCCESS:
        notes = [_NOT_COMPARED]  # The notes of the answer explain differences in the data.
    unproven: list[str] = []
    if not findings and rest.outcome is Outcome.NOT_FOUND:
        unproven = session.config.unproven_records(mapping, case)
        notes = [_UNPROVEN.format(address) for address in unproven]
    return CheckResult(
        id=f"{mapping.name}::{case.name}",
        mapping=mapping.name,
        name=case.name,
        kind=Kind.CONTRACT,
        dimension=case.dimension,
        status=Status.ERROR if unreachable else Status.FAILED if findings else Status.PASSED,
        tool=mapping.mcp.tool,
        endpoint=str(mapping.rest),
        identity=case.identity,
        args=case.for_mcp,
        rest_args=case.for_rest if case.for_rest != case.for_mcp else None,
        # Without the body if nothing is expected of it, because null is an expectation as well.
        expected=case.expect.model_dump(
            mode="json", exclude=None if case.expect.checks_body else {"body"}
        ),
        rest=rest,
        mcp=mcp,
        findings=findings,
        notes=notes,
        unproven=bool(unproven),
        duration_ms=elapsed_ms(started),
    )


def _unsent(mapping: Mapping, case: Case, reason: TargetError) -> CheckResult:
    return CheckResult(
        id=f"{mapping.name}::{case.name}",
        mapping=mapping.name,
        name=case.name,
        kind=Kind.CONTRACT,
        dimension=case.dimension,
        status=Status.ERROR,
        tool=mapping.mcp.tool,
        endpoint=str(mapping.rest),
        identity=case.identity,
        args=case.for_mcp,
        findings=[Finding(code="transport", message=f"The case was not sent: {reason}")],
    )


def judge(case: Case, rest: Observation, mcp: Observation, options: Normalize) -> list[Finding]:
    """Check each interface against the expectation, then the interfaces against each other."""
    unreachable = [
        Finding(code="transport", message=f"{name} did not answer: {seen.message}")
        for name, seen in (("REST", rest), ("MCP", mcp))
        if seen.outcome is Outcome.TRANSPORT_ERROR
    ]
    if unreachable:
        return unreachable

    findings = [
        *judge_interface("REST", rest, case, options),
        *judge_interface("MCP", mcp, case, options),
    ]
    if rest.outcome is not mcp.outcome:
        findings.append(
            Finding(
                code="parity_outcome",
                message=f"REST answered '{rest.outcome}' but MCP answered '{mcp.outcome}'.",
                expected_label="REST",
                actual_label="MCP",
                expected=rest.outcome,
                actual=mcp.outcome,
            )
        )
    elif rest.outcome is Outcome.SUCCESS and options.compare_data is not False:
        already_reported = {finding.path for finding in findings if finding.code == "body"}
        findings += [
            Finding(
                code="parity_data",
                message=f"In the MCP response, '{difference.path}' {difference.message}.",
                path=difference.path,
                expected_label="REST",
                actual_label="MCP",
                expected=_plain(difference.expected),
                actual=_plain(difference.actual),
            )
            for difference in compare(rest.data, mcp.data, options)
            if difference.path not in already_reported
        ]
    if rest.outcome is mcp.outcome and rest.outcome not in case.expect.outcome:
        findings.append(
            Finding(
                code="agreed_but_wrong",
                message=f"REST and MCP agree on '{rest.outcome}', but the contract says that is "
                "wrong. Comparing the interfaces with each other would not have revealed this.",
            )
        )
    return findings


def judge_interface(name: str, seen: Observation, case: Case, options: Normalize) -> list[Finding]:
    expect = case.expect
    findings: list[Finding] = []
    if seen.outcome not in expect.outcome:
        allowed = " or ".join(f"'{outcome}'" for outcome in expect.outcome)
        findings.append(
            Finding(
                code="outcome",
                message=f"{name} answered '{seen.outcome}' instead of {allowed}.",
                actual_label=name,
                expected=[str(outcome) for outcome in expect.outcome],
                actual=str(seen.outcome),
                hint=_hint(name, seen, case),
            )
        )
    elif seen.outcome is Outcome.SUCCESS and expect.checks_body:
        findings += _judge_body(name, seen, expect, options)
    findings += [
        Finding(
            code="forbidden_content",
            message=f"The {name} response contains '{text}', which must not appear.",
        )
        for text in expect.must_not_contain
        if text in seen.raw
    ]
    return findings


def _judge_body(
    name: str, seen: Observation, expect: Expectation, options: Normalize
) -> list[Finding]:
    if expect.body is None:
        if seen.data is None:
            return []
        message = f"The {name} response contains data, but the contract says 'body: null'."
        return [
            Finding(code="body", message=message, path="$", actual_label=name, actual=seen.data)
        ]
    # An explicitly expected field is checked even if it is ignored for parity.
    options = options.model_copy(update={"ignore_fields": []})
    return [
        Finding(
            code="body",
            message=f"In the {name} response, '{difference.path}' {difference.message}.",
            path=difference.path,
            actual_label=name,
            expected=_plain(difference.expected),
            actual=_plain(difference.actual),
        )
        for difference in compare(canonical_value(expect.body), seen.data, options, subset=True)
    ]


def _hint(name: str, seen: Observation, case: Case) -> str | None:
    if name == "MCP":
        if seen.outcome is Outcome.SUCCESS and case.dimension in _SECURITY:
            return _OPEN_MCP
        if seen.outcome is Outcome.SERVER_ERROR:
            return _MASKED
        if seen.outcome is Outcome.UNCLASSIFIED_ERROR:
            return _UNKNOWN_TOOL if seen.unknown_tool else _UNCLASSIFIED
    elif seen.unknown_endpoint:
        return _UNKNOWN_ENDPOINT
    return None if "outcome" in case.expect.model_fields_set else _ASSUMED


def _plain(value: Any) -> Any:
    return None if value is MISSING else value


async def check_schemas(
    session: Session, mappings: list[Mapping] | None = None
) -> list[CheckResult]:
    """Compare each tool's declared schema with the OpenAPI operation it is mapped to."""
    if mappings is None:
        mappings = [
            mapping
            for mapping in session.config.mappings
            if mapping.check_schema and session.wants(f"{mapping.name}::{SCHEMA_CHECK}")
        ]
    if not mappings:
        return []
    try:
        tools = await session.list_tools()
        openapi = await session.openapi()
    except TargetError as exc:
        finding = Finding(code="transport", message=str(exc))
        return [_schema_result(mapping, Status.ERROR, [finding]) for mapping in mappings]

    results = []
    for mapping in mappings:
        notes: list[str] = []
        operation = find_operation(openapi, mapping.rest)
        tool = tools.get(mapping.mcp.tool)
        if operation is None:
            findings = [_unknown_operation(openapi, mapping.rest)]
        elif tool is None:
            message = f"The MCP server has no tool named '{mapping.mcp.tool}'."
            available = sorted(tools)
            findings = [Finding(code="unknown_tool", message=message, actual=available)]
        else:
            options = session.config.normalize_for(mapping)
            findings = compare_with_operation(
                openapi, operation, tool, mapping, options, notes=notes
            )
        status = Status.FAILED if findings else Status.PASSED
        result = _schema_result(mapping, status, findings)
        result.notes = notes
        results.append(result)
    return results


def _unknown_operation(openapi: dict[str, Any], endpoint: RestEndpoint) -> Finding:
    method, wanted = endpoint.method, endpoint.openapi_path or endpoint.path
    fitting = fitting_path(openapi, endpoint)
    return Finding(
        code="unknown_operation",
        message=f"The OpenAPI document does not describe {method} {wanted}.",
        hint=f"It describes {method} {fitting}, for example. To compare the tool with one such "
        "address, set 'rest.openapi_path' to it."
        if fitting
        else None,
    )


def _schema_result(mapping: Mapping, status: Status, findings: list[Finding]) -> CheckResult:
    return CheckResult(
        id=f"{mapping.name}::{SCHEMA_CHECK}",
        mapping=mapping.name,
        name=SCHEMA_CHECK,
        kind=Kind.SCHEMA,
        dimension=Dimension.SCHEMA,
        status=status,
        tool=mapping.mcp.tool,
        endpoint=str(mapping.rest),
        findings=findings,
    )
