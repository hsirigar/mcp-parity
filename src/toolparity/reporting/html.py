"""Standalone HTML report: one file, no scripts, no external resources."""

import json
from typing import Any

from jinja2 import Environment, PackageLoader, StrictUndefined

from toolparity.models import Dimension, Kind, Report, Status
from toolparity.reporting.matrix import build_matrix

LABELS = {
    Dimension.RESPONSE: "Response",
    Dimension.AUTHENTICATION: "Authentication",
    Dimension.AUTHORIZATION: "Authorization",
    Dimension.TENANT_ISOLATION: "Tenant isolation",
    Dimension.VALIDATION: "Validation",
    Dimension.ERROR: "Errors",
    Dimension.SCHEMA: "Schema",
    Dimension.BUSINESS_LOGIC: "Business logic",
    Dimension.REGRESSION: "Regression",
}
_SECURITY = {Dimension.AUTHENTICATION, Dimension.AUTHORIZATION, Dimension.TENANT_ISOLATION}


def _pretty(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def render(report: Report) -> str:
    # Responses come from the application under test, so everything is escaped.
    environment = Environment(
        loader=PackageLoader("toolparity", "reporting"),
        autoescape=True,
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    environment.filters.update(pretty=_pretty, compact=_compact)
    dimensions, matrix = build_matrix(report)
    replayed = [r for r in report.results if r.kind is Kind.REPLAY]
    problems = [r for r in report.results if r.status in (Status.FAILED, Status.ERROR)]
    return environment.get_template("report.html.j2").render(
        report=report,
        summary=report.summary,
        labels=LABELS,
        dimensions=dimensions,
        matrix=matrix,
        security=[r for r in report.results if r.dimension in _SECURITY and r.rest and r.mcp],
        contract_problems=[r for r in problems if r.kind is not Kind.REPLAY],
        replayed=replayed,
        replay_problems=[r for r in problems if r.kind is Kind.REPLAY],
        skipped=[r for r in report.results if r.status is Status.SKIPPED],
        passed=[r for r in report.results if r.status is Status.PASSED],
    )
