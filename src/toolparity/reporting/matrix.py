"""The compatibility matrix shown in the terminal and HTML reports."""

from collections import Counter
from dataclasses import dataclass

from toolparity.models import Dimension, Report, Status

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
    ran = [r for r in report.results if r.status is not Status.SKIPPED]
    totals = Counter((r.mapping, r.dimension) for r in ran)
    passed = Counter((r.mapping, r.dimension) for r in report.results if r.status is Status.PASSED)
    used = {r.dimension for r in report.results}
    dimensions = [dimension for dimension in Dimension if dimension in used]
    names = dict.fromkeys(r.mapping for r in report.results)
    return dimensions, {
        name: [Cell(passed[name, dim], totals[name, dim]) for dim in dimensions] for name in names
    }
