"""Data shared by the runner, the time machine, and every reporter."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, computed_field


class Outcome(StrEnum):
    """What happened to a call, in terms that apply to both REST and MCP."""

    SUCCESS = "success"
    UNAUTHENTICATED = "unauthenticated"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    INVALID_INPUT = "invalid_input"
    CONFLICT = "conflict"
    RATE_LIMITED = "rate_limited"
    SERVER_ERROR = "server_error"
    # The interface answered with an error the toolkit cannot categorize.
    UNCLASSIFIED_ERROR = "unclassified_error"
    # No answer from the application: connection failure, timeout, or protocol error.
    TRANSPORT_ERROR = "transport_error"


class Dimension(StrEnum):
    RESPONSE = "response"
    AUTHENTICATION = "authentication"
    AUTHORIZATION = "authorization"
    TENANT_ISOLATION = "tenant_isolation"
    VALIDATION = "validation"
    ERROR = "error"
    SCHEMA = "schema"
    BUSINESS_LOGIC = "business_logic"
    REGRESSION = "regression"


class Kind(StrEnum):
    CONTRACT = "contract"
    SCHEMA = "schema"
    REPLAY = "replay"


class Status(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"


class Observation(BaseModel):
    """A normalized answer from one interface."""

    outcome: Outcome
    http_status: int | None = None
    data: Any = None
    message: str | None = None
    # Unprocessed text, used to look for forbidden content. Never written to a report.
    raw: str = Field(default="", exclude=True, repr=False)
    # What a reader has to know to understand a difference. Part of the result, not of the answer.
    notes: list[str] = Field(default_factory=list, exclude=True, repr=False)
    # Whether the MCP server says that it has no such tool.
    unknown_tool: bool = Field(default=False, exclude=True, repr=False)
    # Whether a 404 came from an address that the REST API does not seem to have.
    unknown_endpoint: bool = Field(default=False, exclude=True, repr=False)


class Finding(BaseModel):
    """One reason a check failed."""

    code: str
    message: str
    path: str | None = None
    expected_label: str = "expected"
    actual_label: str = "actual"
    expected: Any = None
    actual: Any = None
    hint: str | None = None


class CheckResult(BaseModel):
    id: str
    mapping: str
    name: str
    kind: Kind
    dimension: Dimension
    status: Status
    tool: str
    endpoint: str | None = None
    identity: str | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    # Set only if the REST request used different arguments.
    rest_args: dict[str, Any] | None = None
    expected: dict[str, Any] | None = None
    rest: Observation | None = None
    mcp: Observation | None = None
    recorded: Observation | None = None
    findings: list[Finding] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    # Whether it passed although nothing shows that the record it is about exists. Its note is
    # always displayed, because the result may mean nothing.
    unproven: bool = Field(default=False, exclude=True, repr=False)
    duration_ms: float = 0


class Summary(BaseModel):
    total: int
    passed: int
    failed: int
    errors: int
    skipped: int


class Report(BaseModel):
    """The single source for terminal, JSON, and HTML output."""

    report_version: int = 1
    toolkit_version: str
    name: str
    command: str
    generated_at: datetime
    duration_ms: float
    rest_url: str
    mcp_url: str
    results: list[CheckResult]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def summary(self) -> Summary:
        statuses = [result.status for result in self.results]
        return Summary(
            total=len(statuses),
            passed=statuses.count(Status.PASSED),
            failed=statuses.count(Status.FAILED),
            errors=statuses.count(Status.ERROR),
            skipped=statuses.count(Status.SKIPPED),
        )

    @property
    def exit_code(self) -> int:
        """0: everything passed, 1: a check failed, 3: a check could not be executed."""
        if self.summary.failed:
            return 1
        return 3 if self.summary.errors else 0
