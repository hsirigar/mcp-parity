"""Use a contract from Python, for example in pytest.

from toolparity.testing import Parity

parity = Parity("parity.yaml")
order = parity.rest("create_order", {"sku": "A-1"}, identity="admin")
parity.check("get_order", {"order_id": order["id"]}, identity="admin")
"""

import asyncio
import os
from collections.abc import Coroutine, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from pydantic import ValidationError

from toolparity import config as contract_format
from toolparity.config import ANONYMOUS, Case, ParityConfig, load_config, validate_config
from toolparity.errors import ConfigError, TargetError
from toolparity.models import CheckResult, Finding, Kind, Observation, Outcome, Status
from toolparity.reporting.terminal import explain
from toolparity.runner import (
    SCHEMA_CHECK,
    Planned,
    Session,
    check_schemas,
    judge_interface,
    run_case,
)

__all__ = ["Answers", "Parity"]
T = TypeVar("T")
_UNSET: Any = object()


@dataclass(frozen=True)
class Answers:
    """The data that each interface returned, as it was compared. Nothing in it is redacted."""

    rest: Any
    mcp: Any


class Parity:
    """A contract whose mappings can be called from a test.

    The application has to be running. A difference raises an AssertionError that describes it
    without credentials, a missing answer a TargetError, and a mistake in the call a ConfigError.
    """

    def __init__(
        self,
        contract: str | os.PathLike[str] | dict[str, Any] = "parity.yaml",
        *,
        base_url: str | None = None,
        mcp_url: str | None = None,
        environ: Mapping[str, str] | None = None,
        allow_writes: bool = False,
    ) -> None:
        """`environ` adds to the environment variables, for example a token from a login."""
        variables = {**os.environ, **(environ or {})}
        self._session = Session(
            _read(contract, base_url, mcp_url, variables), allow_writes=allow_writes
        )

    def check(
        self,
        mapping: str,
        args: dict[str, Any] | None = None,
        *,
        identity: str = ANONYMOUS,
        rest_args: dict[str, Any] | None = None,
        mcp_args: dict[str, Any] | None = None,
        outcome: str | list[str] = "success",
        body: Any = _UNSET,
        must_not_contain: str | Iterable[str] = (),
        ignore_fields: str | Iterable[str] = (),
    ) -> Answers:
        """Call both interfaces and compare their answers. A write is sent to both.

        The arguments mean the same as in a case of a contract.
        """
        __tracebackhide__ = True
        found = self._mapping(mapping)
        case = _case(
            identity, outcome, body, must_not_contain, args or {}, rest_args or {}, mcp_args or {}
        )
        try:
            found.check_case(case)
        except ValueError as exc:
            raise ConfigError(f"{mapping}: {exc}") from None
        ignored = [*found.normalize.ignore_fields, *_listed(ignore_fields)]
        normalize = found.normalize.model_copy(update={"ignore_fields": ignored})
        found = found.model_copy(update={"normalize": normalize})
        result = self._run(self._permitted(found, case))
        self._raise_for(result)
        assert result.rest and result.mcp  # noqa: S101 (always set by run_case)
        return Answers(result.rest.data, result.mcp.data)

    def rest(
        self,
        mapping: str,
        args: dict[str, Any] | None = None,
        *,
        identity: str = ANONYMOUS,
        outcome: str | list[str] = "success",
    ) -> Any:
        """Call only the REST endpoint, for example to prepare or clean up, and return its data."""
        __tracebackhide__ = True
        return self._one("REST", mapping, args or {}, identity, outcome)

    def mcp(
        self,
        mapping: str,
        args: dict[str, Any] | None = None,
        *,
        identity: str = ANONYMOUS,
        outcome: str | list[str] = "success",
    ) -> Any:
        """Call only the MCP tool and return its data, with fields renamed as in the contract."""
        __tracebackhide__ = True
        return self._one("MCP", mapping, args or {}, identity, outcome)

    def ids(self) -> list[str]:
        """The checks of the contract, for `pytest.mark.parametrize`."""
        return [
            f"{mapping.name}::{name}"
            for mapping in self._session.config.mappings
            for name in (
                *([SCHEMA_CHECK] if mapping.check_schema else []),
                *(case.name for case in mapping.cases),
            )
        ]

    def run(self, check_id: str) -> None:
        """Run one check of the contract."""
        __tracebackhide__ = True
        for mapping in self._session.config.mappings:
            for case in mapping.cases:
                if check_id == f"{mapping.name}::{case.name}":
                    return self._raise_for(self._run(self._permitted(mapping, case)))
            if mapping.check_schema and check_id == f"{mapping.name}::{SCHEMA_CHECK}":
                return self._raise_for(self._run(check_schemas(self._session, [mapping]))[0])
        raise ConfigError(f"the contract has no check '{check_id}'")

    async def _permitted(self, mapping: contract_format.Mapping, case: Case) -> CheckResult:
        planned = Planned(mapping, f"{mapping.name}::{case.name}", case.identity)
        await self._session.require_permission([planned])
        return await run_case(self._session, mapping, case)

    def _one(
        self,
        interface: str,
        mapping: str,
        args: dict[str, Any],
        identity: str,
        outcome: str | list[str],
    ) -> Any:
        __tracebackhide__ = True
        found, session = self._mapping(mapping), self._session
        case = _case(identity, outcome, _UNSET, (), args, {}, {})
        if interface == "REST":
            try:
                found.check_case(case)
            except ValueError as exc:
                raise ConfigError(f"{mapping}: {exc}") from None

        async def call() -> Observation:
            caller = case.identity if interface == "MCP" else None
            await session.require_permission(
                [Planned(found, f"{found.name} ({interface})", caller)]
            )
            if interface == "REST":
                return await session.observe_rest(found, case)
            return await session.observe_mcp(found, case.identity, case.for_mcp)

        seen = self._run(call())
        unreachable = seen.outcome is Outcome.TRANSPORT_ERROR
        findings = (
            [Finding(code="transport", message=f"{interface} did not answer: {seen.message}")]
            if unreachable
            else judge_interface(interface, seen, case, session.config.normalize_for(found))
        )
        status = Status.ERROR if unreachable else Status.FAILED if findings else Status.PASSED
        result = CheckResult(
            id=f"{found.name}::{case.name}",
            mapping=found.name,
            name=case.name,
            kind=Kind.CONTRACT,
            dimension=case.dimension,
            status=status,
            tool=found.mcp.tool,
            endpoint=str(found.rest),
            identity=case.identity,
            args=args,
            rest=seen if interface == "REST" else None,
            mcp=seen if interface == "MCP" else None,
            findings=findings,
        )
        self._raise_for(result)
        return seen.data

    def _mapping(self, name: str) -> contract_format.Mapping:
        for mapping in self._session.config.mappings:
            if mapping.name == name:
                return mapping
        known = ", ".join(mapping.name for mapping in self._session.config.mappings)
        raise ConfigError(f"the contract has no mapping '{name}'. It has: {known}")

    def _raise_for(self, result: CheckResult) -> None:
        __tracebackhide__ = True
        if result.status is Status.PASSED:
            return
        text = explain(self._session.redactor.scrub_result(result))
        if result.status is Status.ERROR:
            raise TargetError(f"the application did not answer\n{text}")
        raise AssertionError(f"{result.id}\n{text}")

    @staticmethod
    def _run(work: Coroutine[Any, Any, T]) -> T:
        __tracebackhide__ = True
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(work)
        # An asynchronous test already has a loop, which cannot run a second one inside.
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(asyncio.run, work).result()


def _read(
    contract: str | os.PathLike[str] | dict[str, Any],
    base_url: str | None,
    mcp_url: str | None,
    environ: Mapping[str, str],
) -> ParityConfig:
    if not isinstance(contract, dict):
        return load_config(Path(contract), base_url=base_url, mcp_url=mcp_url, environ=environ)
    urls = {name: url for name, url in (("base_url", base_url), ("mcp_url", mcp_url)) if url}
    raw = {**contract, "target": {**contract.get("target", {}), **urls}}
    return validate_config(raw, "the contract", environ)


def _listed(values: str | Iterable[str]) -> list[str]:
    return [values] if isinstance(values, str) else list(values)


def _case(
    identity: str,
    outcome: str | list[str],
    body: Any,
    must_not_contain: str | Iterable[str],
    args: dict[str, Any],
    rest_args: dict[str, Any],
    mcp_args: dict[str, Any],
) -> Case:
    expect = {"outcome": outcome, "must_not_contain": _listed(must_not_contain)}
    if body is not _UNSET:
        expect["body"] = body
    values = {"args": args, "rest_args": rest_args, "mcp_args": mcp_args}
    try:
        return Case.model_validate({"name": "call", "as": identity, "expect": expect, **values})
    except ValidationError as exc:
        # Without the values, which can contain credentials.
        problems = exc.errors(include_input=False, include_url=False)
        raise ConfigError("; ".join(problem["msg"] for problem in problems)) from None
