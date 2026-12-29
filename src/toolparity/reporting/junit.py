"""JUnit XML, which most CI systems can display."""

import re
import xml.etree.ElementTree as ET

from toolparity.models import CheckResult, Report, Status

# Characters that XML cannot contain, even escaped.
_INVALID = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
_TAGS = {Status.FAILED: "failure", Status.ERROR: "error", Status.SKIPPED: "skipped"}


def render(report: Report) -> str:
    summary = report.summary
    root = ET.Element("testsuites", name=_clean(f"{report.name} ({report.command})"))
    suite = ET.SubElement(
        root,
        "testsuite",
        name=_clean(report.name),
        tests=str(summary.total),
        failures=str(summary.failed),
        errors=str(summary.errors),
        skipped=str(summary.skipped),
        time=_seconds(report.duration_ms),
        timestamp=report.generated_at.isoformat(),
    )
    for result in report.results:
        _add_case(suite, result)
    ET.indent(root)
    return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"


def _add_case(suite: ET.Element, result: CheckResult) -> None:
    # The id minus the name: "get_order", or "replay::get_order" for a replayed call.
    group = result.id.removesuffix(f"::{result.name}")
    case = ET.SubElement(
        suite,
        "testcase",
        classname=_clean(group),
        name=_clean(result.name),
        time=_seconds(result.duration_ms),
    )
    if tag := _TAGS.get(result.status):
        lines = [finding.message for finding in result.findings] or result.notes
        first = lines[0] if lines else ""
        detail = ET.SubElement(case, tag, message=_clean(first), type=result.dimension)
        hints = dict.fromkeys(finding.hint for finding in result.findings if finding.hint)
        detail.text = _clean("\n".join([*lines, *(f"hint: {hint}" for hint in hints)]))
    if result.notes and result.status is not Status.SKIPPED:
        ET.SubElement(case, "system-out").text = _clean("\n".join(result.notes))


def _seconds(milliseconds: float) -> str:
    return f"{milliseconds / 1000:.3f}"


def _clean(text: str) -> str:
    return _INVALID.sub("\ufffd", text)
