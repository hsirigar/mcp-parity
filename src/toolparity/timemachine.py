"""MCP Time Machine: record read-only tool calls and replay them against another version."""

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from mcp_types import Tool
from pydantic import BaseModel, ConfigDict, ValidationError

from toolparity import __version__
from toolparity.compare import MISSING, compare
from toolparity.config import Mapping, ParityConfig
from toolparity.errors import ConfigError, TargetError
from toolparity.models import (
    CheckResult,
    Dimension,
    Finding,
    Kind,
    Observation,
    Outcome,
    Status,
)
from toolparity.runner import Session, elapsed_ms
from toolparity.schema import compare_tool_versions

_URL = re.compile(r"https?://\S+")


class FixtureModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RecordedCall(FixtureModel):
    mapping: str
    name: str
    tool: str
    # The name of an identity in the configuration. Its credentials are never stored.
    identity: str
    args: dict[str, Any]
    outcome: Outcome
    message: str | None = None
    data: Any = None

    def observation(self) -> Observation:
        return Observation(outcome=self.outcome, message=self.message, data=self.data)


class Recording(FixtureModel):
    recording_version: Literal[1] = 1
    toolkit_version: str
    recorded_at: datetime
    name: str
    tools: dict[str, dict[str, Any]]
    calls: list[RecordedCall]


async def record(session: Session) -> tuple[Recording, list[str]]:
    """Call every read-only case and return a sanitized recording plus what was skipped."""
    skipped: list[str] = []
    calls: list[RecordedCall] = []
    tools = await session.list_tools()
    recorded_tools: dict[str, dict[str, Any]] = {}

    for mapping in session.config.mappings:
        tool = tools.get(mapping.mcp.tool)
        if not mapping.read_only:
            skipped.append(f"{mapping.name}: not marked 'read_only: true'")
            continue
        if tool is None:
            raise TargetError(f"the MCP server has no tool named '{mapping.mcp.tool}'")
        if reason := _declared_unsafe(tool):
            skipped.append(f"{mapping.name}: {reason}")
            continue
        recorded_tools[tool.name] = _redacted(session, tool)
        for case in mapping.cases:
            label = f"{mapping.name}::{case.name}"
            args = case.for_mcp
            if session.redactor.scrub(args) != args:
                skipped.append(f"{label}: its arguments contain credentials")
                continue
            seen = await session.observe_mcp(mapping, case.identity, args)
            if seen.outcome is Outcome.TRANSPORT_ERROR:
                raise TargetError(session.redactor.scrub(f"{label}: {seen.message}"))
            if seen.outcome is Outcome.SERVER_ERROR:
                skipped.append(f"{label}: a server error is not a useful baseline")
                continue
            if seen.outcome not in case.expect.outcome:
                # Otherwise an expired token would become the recorded truth.
                allowed = " or ".join(f"'{outcome}'" for outcome in case.expect.outcome)
                skipped.append(f"{label}: answered '{seen.outcome}' instead of {allowed}")
                continue
            calls.append(_to_call(session, mapping, case.name, case.identity, args, seen))
    if not calls:
        raise ConfigError("nothing was recorded:\n  " + "\n  ".join(skipped or ["no cases"]))
    recording = Recording(
        toolkit_version=__version__,
        recorded_at=datetime.now(UTC).replace(microsecond=0),
        name=session.config.name,
        tools=recorded_tools,
        calls=calls,
    )
    return recording, skipped


def _to_call(
    session: Session,
    mapping: Mapping,
    name: str,
    identity: str,
    args: dict[str, Any],
    seen: Observation,
) -> RecordedCall:
    scrub = session.redactor.scrub
    return RecordedCall(
        mapping=mapping.name,
        name=name,
        tool=mapping.mcp.tool,
        identity=identity,
        args=args,
        outcome=seen.outcome,
        message=scrub(seen.message),
        data=scrub(seen.data),
    )


def _redacted(session: Session, tool: Tool) -> dict[str, Any]:
    fields = {"description", "input_schema", "output_schema", "annotations"}
    dump = tool.model_dump(mode="json", by_alias=True, exclude_none=True, include=fields)
    return {"name": tool.name, **session.redactor.scrub(dump)}


def _declared_unsafe(tool: Tool) -> str | None:
    """The server's own annotations can veto a tool, but never make one eligible."""
    hints = tool.annotations
    if hints and (hints.read_only_hint is False or hints.destructive_hint):
        return "the server declares this tool is not read-only"
    return None


def save_recording(recording: Recording, path: Path) -> None:
    text = json.dumps(recording.model_dump(mode="json"), indent=2, ensure_ascii=False)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot write {path}: {exc.strerror}") from exc


def load_recording(path: Path) -> Recording:
    try:
        recording = Recording.model_validate_json(path.read_text(encoding="utf-8"))
        for name, tool in recording.tools.items():
            if Tool.model_validate(tool).name != name:
                raise ConfigError(f"{path} is not a valid recording: mismatched tool name")
        return recording
    except OSError as exc:
        raise ConfigError(
            f"cannot read the recording {path}: {exc.strerror}. Run 'toolparity record' first."
        ) from exc
    except UnicodeDecodeError:
        raise ConfigError(f"{path} is not a valid recording: it is not UTF-8 text") from None
    except ValidationError as exc:
        raise ConfigError(
            f"{path} is not a valid recording ({exc.error_count()} problem(s))"
        ) from None


def validate_recording(config: ParityConfig, recording: Recording) -> None:
    """Check the whole recording against the contract before making any requests."""
    mappings = {mapping.name: mapping for mapping in config.mappings}
    # A recording is a plain file. It must not be able to trigger calls the config forbids.
    for call in recording.calls:
        mapping = mappings.get(call.mapping)
        if mapping is None or mapping.mcp.tool != call.tool or not mapping.read_only:
            raise ConfigError(
                f"the recording calls '{call.tool}' for mapping '{call.mapping}', which the "
                "configuration does not designate as read-only"
            )
        # Without its schema, a tool would escape the safety check of its current version.
        if call.tool not in recording.tools:
            raise ConfigError(f"the recording has no schema for the tool '{call.tool}'")
        config.identity(call.identity)


async def replay(session: Session, recording: Recording) -> list[CheckResult]:
    """Repeat recorded calls and report changes in schemas, outcomes, and results."""
    validate_recording(session.config, recording)
    mappings = {mapping.name: mapping for mapping in session.config.mappings}
    tools = await session.list_tools()
    results: list[CheckResult] = []
    blocked: dict[str, Finding] = {}
    for mapping in mappings.values():
        name = mapping.mcp.tool
        if not mapping.read_only or name not in recording.tools:
            continue
        new = tools.get(name)
        if new is None:
            blocked[name] = Finding(
                code="tool_removed", message=f"Cannot replay '{name}' because it no longer exists."
            )
        elif reason := _declared_unsafe(new):
            blocked[name] = Finding(
                code="tool_unsafe", message=f"Cannot replay '{name}': {reason}."
            )
        if session.wants(f"replay::{mapping.name}::tool schema"):
            if new is None or name in blocked:
                results.append(_blocked_result(mapping, blocked[name]))
            else:
                old = Tool.model_validate(recording.tools[name])
                # The recorded side was redacted too, which can affect a word such as "string".
                clean = Tool.model_validate(_redacted(session, new))
                results.append(_replay_schema(mapping, old, clean))

    async def execute(call: RecordedCall) -> CheckResult:
        mapping = mappings[call.mapping]
        if call.tool in blocked:
            return _blocked_result(mapping, blocked[call.tool], call)
        return await _replay_call(session, mapping, call)

    selected = [
        call for call in recording.calls if session.wants(f"replay::{call.mapping}::{call.name}")
    ]
    results += [await execute(call) for call in selected]
    return results


def _blocked_result(
    mapping: Mapping, problem: Finding, call: RecordedCall | None = None
) -> CheckResult:
    """A selected call must fail even when --only excludes the schema check."""
    name = call.name if call else "tool schema"
    return CheckResult(
        id=f"replay::{mapping.name}::{name}",
        mapping=mapping.name,
        name=name,
        kind=Kind.REPLAY,
        dimension=Dimension.REGRESSION,
        status=Status.FAILED,
        tool=mapping.mcp.tool,
        identity=call.identity if call else None,
        args=call.args if call else {},
        recorded=call.observation() if call else None,
        findings=[problem],
    )


def _replay_schema(mapping: Mapping, old: Tool, new: Tool) -> CheckResult:
    changes = compare_tool_versions(old, new)
    return CheckResult(
        id=f"replay::{mapping.name}::tool schema",
        mapping=mapping.name,
        name="tool schema",
        kind=Kind.REPLAY,
        dimension=Dimension.REGRESSION,
        status=Status.FAILED if changes.breaking else Status.PASSED,
        tool=old.name,
        findings=changes.breaking,
        notes=changes.compatible,
    )


async def _replay_call(session: Session, mapping: Mapping, call: RecordedCall) -> CheckResult:
    started = time.perf_counter()
    seen = await session.observe_mcp(mapping, call.identity, call.args)
    # Redact before comparing, because the recorded side was redacted too.
    seen = seen.model_copy(
        update={
            "data": session.redactor.scrub(seen.data),
            "message": session.redactor.scrub(seen.message),
        }
    )
    findings: list[Finding] = []
    notes: list[str] = []
    status = Status.PASSED

    def changed(code: str, message: str, before: Any, after: Any, path: str | None = None) -> None:
        findings.append(
            Finding(
                code=code,
                message=message,
                path=path,
                expected_label="recorded",
                actual_label="current",
                expected=None if before is MISSING else before,
                actual=None if after is MISSING else after,
            )
        )

    if seen.outcome is Outcome.TRANSPORT_ERROR:
        status = Status.ERROR
        findings.append(Finding(code="transport", message=f"MCP did not answer: {seen.message}"))
    elif seen.outcome is not call.outcome:
        message = f"The outcome changed from '{call.outcome}' to '{seen.outcome}'."
        before = call.message or call.data
        changed("outcome_change", message, before, seen.message or seen.data)
    elif seen.outcome is Outcome.SUCCESS:
        options = session.config.normalize_for(mapping)
        for item in compare(call.data, seen.data, options):
            message = f"'{item.path}' {item.message}."
            changed("output_change", message, item.expected, item.actual, item.path)
    elif _comparable(call.message) != _comparable(seen.message):
        notes.append(f"The error text changed from {call.message!r} to {seen.message!r}.")
    if findings and status is Status.PASSED:
        status = Status.FAILED
        notes += seen.notes
    return CheckResult(
        id=f"replay::{call.mapping}::{call.name}",
        mapping=call.mapping,
        name=call.name,
        kind=Kind.REPLAY,
        dimension=Dimension.REGRESSION,
        status=status,
        tool=call.tool,
        identity=call.identity,
        args=call.args,
        recorded=call.observation(),
        mcp=seen,
        findings=findings,
        notes=notes,
        duration_ms=elapsed_ms(started),
    )


def _comparable(message: str | None) -> str:
    """Ignore links: pydantic puts its own version number in them."""
    return _URL.sub("", message or "").strip()
