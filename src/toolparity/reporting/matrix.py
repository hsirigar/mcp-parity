"""The compatibility matrix shown in the terminal and HTML reports."""

from dataclasses import dataclass

from toolparity.models import CheckResult, Dimension, Report, Status

# Short enough for nine columns to fit an 80-column terminal.
SHORT_LABELS = {
    Dimension.RESPONSE: "Resp",
    Dimension.AUTHENTICATION: "Authn",
    Dimension.AUTHORIZATION: "Authz",
    Dimension.TENANT_ISOLATION: "Tenant",
    Dimension.VALIDATION: "Valid",
    Dimension.ERROR: "Error",
    Dimension.SCHEMA: "Schema",
    Dimension.BUSINESS_LOGIC: "Logic",
    Dimension.REGRESSION: "Replay",
}


@dataclass(frozen=True)
class Cell:
    passed: int
    total: int

    @property
    def state(self) -> str:
        if not self.total:
            return "empty"
        return "passed" if self.passed == self.total else "failed"

    def __str__(self) -> str:
        return f"{self.passed}/{self.total}" if self.total else "-"


def build_matrix(report: Report) -> tuple[list[Dimension], dict[str, list[Cell]]]:
    """Rows are mappings, columns are the dimensions that were tested."""
    used = {result.dimension for result in report.results}
    dimensions = [dimension for dimension in Dimension if dimension in used]
    names = list(dict.fromkeys(result.mapping for result in report.results))
    return dimensions, {
        name: [
            _cell([r for r in report.results if r.mapping == name and r.dimension is dimension])
            for dimension in dimensions
        ]
        for name in names
    }


def _cell(results: list[CheckResult]) -> Cell:
    return Cell(sum(result.status is Status.PASSED for result in results), len(results))
