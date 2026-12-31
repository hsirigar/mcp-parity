"""Terminal output."""

import io
import json
import re
from typing import Any

from rich import box
from rich.console import Console, Group
from rich.markup import escape as escape_markup
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from toolparity.models import CheckResult, Finding, Kind, Observation, Report, Status
from toolparity.reporting.matrix import SHORT_LABELS, build_matrix

_STYLES = {
    Status.PASSED: ("PASS", "green"),
    Status.FAILED: ("FAIL", "bold red"),
    Status.ERROR: ("ERROR", "bold yellow"),
    Status.SKIPPED: ("SKIP", "dim"),
}
_CELL_STYLES = {"passed": "green", "failed": "bold red", "empty": "dim"}
# Everything that a terminal could act on, except for line breaks and tabs.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_MAX_VALUE = 240
_MAX_FINDINGS = 6


def visible(text: str) -> str:
    """Write out control codes. A response could use them to change what the terminal shows."""
    return _CONTROL.sub(lambda code: f"\\x{ord(code[0]):02x}", text.replace("\r\n", "\n"))


def escape(text: str) -> str:
    """Prepare text for a place where rich would read its markup."""
    return escape_markup(visible(text))


def render(report: Report, console: Console, *, verbose: bool = False) -> None:
    console.print()
    console.print(f"[bold]ToolParity {report.command}[/bold]  {escape(report.name)}")
    console.print(f"[dim]REST {escape(report.rest_url)}   MCP {escape(report.mcp_url)}[/dim]\n")
    console.print("REST/MCP compatibility (passed/total)", style="italic")
    console.print(_matrix(report))
    if verbose:
        console.print(_all_results(report))
    unseen_notes = 0
    for result in report.results:
        if result.findings or (verbose and result.notes):
            console.print(_details(result))
        elif result.kind is Kind.SCHEMA or result.status is Status.SKIPPED or result.unproven:
            subject = result.mapping if result.kind is Kind.SCHEMA else result.id
            for note in result.notes:
                console.print(Text(visible(f"{subject}: {note}"), style="yellow"))
        else:
            unseen_notes += len(result.notes)
    if unseen_notes:
        console.print(f"[dim]{unseen_notes} more note(s). Use --verbose to see them.[/dim]")
    console.print(_summary(report))


def explain(result: CheckResult) -> str:
    """The details of one result as plain text. It has to be redacted already."""
    console = Console(file=io.StringIO(), width=100, color_system=None, force_terminal=False)
    with console.capture() as captured:
        console.print(_details(result))
    return captured.get().rstrip()


def _matrix(report: Report) -> Table:
    dimensions, rows = build_matrix(report)
    table = Table(box=box.SIMPLE)
    table.padding = 0  # Nine columns must fit in 80 characters.
    table.add_column("Mapping", no_wrap=True)
    for dimension in dimensions:
        table.add_column(SHORT_LABELS[dimension], justify="center", no_wrap=True)
    for name, cells in rows.items():
        table.add_row(escape(name), *(Text(str(c), style=_CELL_STYLES[c.state]) for c in cells))
    return table


def _all_results(report: Report) -> Table:
    table = Table(box=None, pad_edge=False)
    for column in ("", "Check", "Dimension", "As"):
        table.add_column(column)
    for result in report.results:
        label, style = _STYLES[result.status]
        table.add_row(
            Text(label, style=style),
            Text(visible(result.id)),
            Text(result.dimension),
            Text(visible(result.identity or "")),
        )
    return table


def _details(result: CheckResult) -> Panel:
    label, style = _STYLES[result.status]
    facts = Table.grid(padding=(0, 2))
    facts.add_column(style="dim", no_wrap=True)
    facts.add_column()
    if result.identity:
        call = f"{result.tool}({_short(result.args)}) as {result.identity}"
        facts.add_row("call", Text(visible(call)))
    if result.rest_args is not None:
        facts.add_row("REST args", Text(visible(_short(result.rest_args))))
    if result.expected:
        facts.add_row("expected", Text(" or ".join(result.expected["outcome"])))
    for name, seen in (
        ("recorded", result.recorded),
        ("REST", result.rest),
        ("MCP", result.mcp),
    ):
        if seen:
            facts.add_row(name, Text(visible(_describe(seen))))
    shown = result.findings[:_MAX_FINDINGS]
    parts: list[Any] = [facts, *(_finding(finding) for finding in shown)]
    if hidden := len(result.findings) - len(shown):
        parts.append(Text(f"… and {hidden} more in the JSON and HTML reports", style="dim"))
    parts += [Text(visible(f"note: {note}"), style="dim") for note in result.notes]
    # Many findings share one hint. Show each hint once.
    hints = dict.fromkeys(finding.hint for finding in result.findings if finding.hint)
    parts += [Text(visible(f"hint: {hint}"), style="cyan") for hint in hints]
    return Panel(
        Group(*parts),
        title=f"[{style}]{label}[/] {escape(result.id)}",
        subtitle=escape(result.dimension),
        title_align="left",
        subtitle_align="right",
        border_style=style.removeprefix("bold "),
    )


def _finding(finding: Finding) -> Text:
    text = Text(visible(f"✗ {finding.message}"))
    # Outcomes are already part of the message.
    if finding.code not in ("outcome", "parity_outcome") and (
        finding.expected is not None or finding.actual is not None
    ):
        expected = f"\n    {finding.expected_label}: {_short(finding.expected)}"
        actual = f"\n    {finding.actual_label}: {_short(finding.actual)}"
        text.append(visible(expected), style="green")
        text.append(visible(actual), style="red")
    return text


def _describe(seen: Observation) -> str:
    status = f" (HTTP {seen.http_status})" if seen.http_status else ""
    detail = seen.message if seen.message else _short(seen.data) if seen.data is not None else ""
    return f"{seen.outcome}{status}  {_clip(' '.join(detail.split()))}".rstrip()


def _short(value: Any) -> str:
    return _clip(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))


def _clip(text: str) -> str:
    return text if len(text) <= _MAX_VALUE else text[: _MAX_VALUE - 1] + "…"


def _summary(report: Report) -> Text:
    summary = report.summary
    noun = "check" if summary.total == 1 else "checks"
    text = Text(f"\n{summary.total} {noun}: ", style="bold")
    text.append(f"{summary.passed} passed", style="green")
    text.append(f", {summary.failed} failed", style="bold red" if summary.failed else "dim")
    if summary.errors:
        text.append(f", {summary.errors} could not run", style="bold yellow")
    if summary.skipped:
        text.append(f", {summary.skipped} skipped", style="dim")
    text.append(f"  ({report.duration_ms / 1000:.2f}s)", style="dim")
    return text
