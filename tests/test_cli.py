"""The installed command: exit codes and consistent reports."""

import io
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner
from rich.console import Console

from tests.conftest import CONTRACT
from toolparity.cli import main
from toolparity.config import load_config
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
from toolparity.reporting import html, junit, terminal
from toolparity.rest_client import build_request

COMMAND = str(Path(sys.executable).parent / "toolparity")


def run(*args):
    return subprocess.run(
        [COMMAND, *map(str, args)], capture_output=True, text=True, encoding="utf-8", timeout=60
    )


def test_passing_contract_exits_with_0(fixed_url):
    result = run("check", "--config", CONTRACT, "--base-url", fixed_url)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "34 checks: 34 passed, 0 failed" in result.stdout


def test_validate_is_offline_and_checks_recording_compatibility(tmp_path):
    runner = CliRunner()
    args = ["validate", "--base-url", "http://127.0.0.1:1", "--replay", "-c"]
    result = runner.invoke(main, [*args, str(CONTRACT)])
    assert result.exit_code == 0, result.output
    assert "30 cases, 4 schema checks, 30 recorded calls" in result.output
    path = tmp_path / "parity.yaml"
    contract = CONTRACT.read_text().replace("read_only: true", "read_only: false", 1)
    path.write_text(
        contract.replace("recordings/demo-orders.json", str(load_config(CONTRACT).recording))
    )
    result = runner.invoke(main, [*args, str(path)])
    assert result.exit_code == 2 and "does not designate as read-only" in result.output
    assert runner.invoke(main, ["validate", "-c", str(path)]).exit_code == 0


def test_concurrent_check_and_replay_preserve_order_and_identities(fixed_url, tmp_path):
    args = ["check", "-c", str(CONTRACT), "--base-url", fixed_url, "--replay"]
    runner = CliRunner()
    assert runner.invoke(main, [*args, "--concurrency", "0"]).exit_code == 2
    reports = []
    for limit in (1, 4):
        path = tmp_path / f"{limit}.json"
        result = runner.invoke(main, [*args, "--concurrency", str(limit), "--json", str(path)])
        assert result.exit_code == 0, result.output
        items = json.loads(path.read_text())["results"]
        assert len(items) == 68
        for item in items:
            item.pop("duration_ms")
        reports.append(items)
    assert reports[0] == reports[1]


def test_failing_contract_exits_with_1_and_all_reports_agree(broken_url, tmp_path):
    json_path, html_path = tmp_path / "out/report.json", tmp_path / "out/report.html"
    result = run(
        *("check", "--config", CONTRACT, "--base-url", broken_url, "--replay"),
        *("--json", json_path, "--html", html_path),
    )
    assert result.returncode == 1

    report = json.loads(json_path.read_text())
    summary = report["summary"]
    statuses = [item["status"] for item in report["results"]]
    assert summary["total"] == len(statuses) == 68
    assert summary["failed"] == statuses.count("failed") > 16

    page = html_path.read_text(encoding="utf-8")
    for key in ("total", "passed", "failed"):
        assert re.search(rf'id="{key}">(\d+)<', page)[1] == str(summary[key])
    counts = f"{summary['passed']} passed, {summary['failed']} failed"
    assert f"68 checks: {counts}" in result.stdout
    for item in report["results"]:
        if item["status"] == "failed":
            assert f"FAIL {item['id']}" in result.stdout

    assert "http" not in re.sub(r"http://127\.0\.0\.1:\d+", "", page).split("</head>")[0]
    for output in (result.stdout, json_path.read_text(), page):
        assert "demo-acme-admin" not in output


def test_junit_report(broken_url, tmp_path):
    path = tmp_path / "junit.xml"
    run("check", "--config", CONTRACT, "--base-url", broken_url, "--replay", "--junit", path)
    root = ET.parse(path).getroot()
    [suite] = root
    assert (suite.get("tests"), len(suite)) == ("68", 68)
    assert suite.get("failures") == str(len(root.findall(".//failure")))
    case = suite.find("testcase[@name='unknown order'][@classname='get_order_status']")
    assert "REST answered 'not_found'" in case.find("failure").text
    assert suite.find("testcase[@classname='replay::get_order']") is not None
    assert "demo-acme-admin" not in path.read_text(encoding="utf-8")


def test_a_credential_that_differs_is_in_no_report(extra_url, tmp_path):
    case = {"name": "differ", "expect": {"body": {"api_key": "key-of-contract"}}}
    mapping = {"name": "keys", "rest": {"path": "/keys"}, "mcp": {"tool": "keys"}}
    config = {
        "version": 1,
        "name": "t",
        "target": {"base_url": extra_url, "mcp_url": "/assistant"},
        "mappings": [mapping | {"check_schema": False, "cases": [case]}],
    }
    path = tmp_path / "parity.yaml"
    path.write_text(json.dumps(config))
    reports = [tmp_path / name for name in ("report.json", "report.html", "report.xml")]
    options = zip(("--json", "--html", "--junit"), reports, strict=True)
    result = run("check", "--config", path, *(item for option in options for item in option))
    assert result.returncode == 1
    for text in (result.stdout, *(report.read_text(encoding="utf-8") for report in reports)):
        assert "$.api_key" in text
        assert "$.rows[0].password" in text
        assert "$.old_secret[0]" in text
        assert not re.search("(key|word)-of-", text)


def test_only_runs_the_selected_checks(broken_url):
    arguments = ("check", "--config", CONTRACT, "--base-url", broken_url, "--only")
    one = run(*arguments, "get_order::unknown order")
    assert (one.returncode, "1 check: 1 passed" in one.stdout) == (0, True)
    two = run(*arguments, "get_order::unknown order", "-k", "check_inventory::tool schema")
    assert "2 checks: 2 passed" in two.stdout
    none = run(*arguments, "nothing like this")
    assert (none.returncode, "no check matches" in none.stderr) == (2, True)


def test_a_crash_of_the_toolkit_does_not_look_like_a_failed_check(monkeypatch):
    def crash(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("toolparity.cli.load_config", crash)
    result = CliRunner().invoke(main, ["check"])
    assert result.exit_code == 4
    assert "bug in toolparity" in result.stderr


def test_reports_name_the_cases_that_are_not_recorded(fixed_url, tmp_path):
    recording = json.loads(load_config(CONTRACT).recording.read_text())
    missing = recording["calls"].pop(0)["name"]
    config = tmp_path / "parity.yaml"
    config.write_text(CONTRACT.read_text().replace("recordings/demo-orders.json", "old.json"))
    (tmp_path / "old.json").write_text(json.dumps(recording))
    reports = [tmp_path / name for name in ("report.json", "report.html", "report.xml")]
    options = zip(("--json", "--html", "--junit"), reports, strict=True)
    target = ("--config", config, "--base-url", fixed_url)
    result = run("replay", *target, *(item for option in options for item in option))
    assert result.returncode == 0, result.stdout
    assert "34 checks: 33 passed, 0 failed, 1 skipped" in result.stdout
    for text in (" ".join(result.stdout.split()), *(path.read_text() for path in reports)):
        assert missing in text
        assert "It is not in the recording" in text
    for command in (("replay",), ("check", "--replay")):
        strict = run(*command, *target, "--require-recorded", "--only", missing)
        assert strict.returncode == 1, strict.stdout + strict.stderr
        assert "It is not in the recording" in strict.stdout
    useless = run("check", *target, "--require-recorded")
    assert (useless.returncode, "--replay" in useless.stderr) == (2, True)


def test_a_replay_that_cannot_start_keeps_the_other_results(fixed_url, tmp_path):
    path, report = tmp_path / "parity.yaml", tmp_path / "report.json"
    contract = CONTRACT.read_text().replace("discovery_identity: acme_admin", "")
    contract = contract.replace("read_only: true", "read_only: true\n    check_schema: false")
    recording = str(load_config(CONTRACT).recording)
    path.write_text(contract.replace("recordings/demo-orders.json", recording))
    target = ("--config", path, "--base-url", fixed_url, "--json", report)

    def outcome(*args):
        report.unlink(missing_ok=True)
        result = run(*args, *target)
        summary = json.loads(report.read_text())["summary"]
        return result.returncode, summary["passed"], summary["failed"], summary["errors"]

    assert outcome("replay") == (3, 0, 0, 34)
    assert outcome("check", "--replay") == (3, 30, 0, 34)
    path.write_text(path.read_text().replace("total_cents: 7499", "total_cents: 1"))
    assert outcome("check", "--replay") == (1, 29, 1, 34)
    # The same if --only selects nothing that could be replayed.
    path.write_text(path.read_text().replace("check_schema: false", "check_schema: true"))
    assert outcome("check", "--replay", "--only", "matches OpenAPI") == (3, 0, 0, 4)


def test_record_then_replay(fixed_url, regressed_url, tmp_path):
    path = tmp_path / "recording.json"
    recorded = run("record", "--config", CONTRACT, "--base-url", fixed_url, "--output", path)
    assert recorded.returncode == 0, recorded.stderr
    arguments = ("replay", "--config", CONTRACT, "--recording", path, "--base-url")
    assert run(*arguments, fixed_url).returncode == 0
    assert run(*arguments, regressed_url).returncode == 1


def test_a_recording_is_not_replaced_by_one_that_lacks_calls(fixed_url, tmp_path):
    path, contract = tmp_path / "recording.json", tmp_path / "parity.yaml"
    contract.write_text(CONTRACT.read_text())
    stale = tmp_path / "stale.yaml"
    stale.write_text(CONTRACT.read_text().replace("demo-acme-warehouse", "expired-token"))

    def record(config, *options):
        target = ("--config", config, "--base-url", fixed_url, "--output", path)
        result = run("record", *target, *options)
        return result, len(json.loads(path.read_text())["calls"])

    assert record(contract)[1] == 30
    before = path.read_bytes()
    refused, _ = record(stale)
    assert (refused.returncode, path.read_bytes()) == (2, before)
    assert "check_inventory::warehouse checks stock" in refused.stderr
    assert "answered 'unauthenticated' instead of 'success'" in " ".join(refused.stdout.split())
    assert "Recorded" not in refused.stdout and "expired-token" not in refused.stdout
    forced, calls = record(stale, "--force")
    assert (forced.returncode, calls < 30) == (0, True)
    # More calls are always welcome, and so is a file that cannot be read as a recording.
    assert record(contract)[1] == 30
    path.write_text("{")
    assert record(contract)[1] == 30
    # A case that is no longer in the contract, or not read-only any more, is not missed.
    smaller = CONTRACT.read_text().replace("name: unknown sku", "name: a new name")
    contract.write_text(smaller.replace("read_only: true", "read_only: false", 1))
    result, calls = record(contract)
    assert (result.returncode, calls) == (0, 19)


def test_an_odd_value_does_not_cost_the_whole_report(extra_url, tmp_path):
    path, recording = tmp_path / "parity.yaml", tmp_path / "recording.json"
    path.write_text("""
version: 1
name: Odd values
target: {base_url: "http://placeholder", mcp_url: /assistant}
mappings:
  - name: odd
    rest: {path: "/odd/{kind}"}
    mcp: {tool: odd}
    read_only: true
    check_schema: false
    cases:
      - {name: half of a pair, args: {kind: half}}
      - {name: wrong, args: {kind: half}, expect: {body: {name: good}}}
      - {name: deep, args: {kind: deep}}
""")
    files = [tmp_path / name for name in ("report.json", "report.html", "report.xml")]
    options = zip(("--json", "--html", "--junit"), files, strict=True)
    target = ("--config", path, "--base-url", extra_url)
    result = run("check", "--verbose", *target, *(item for option in options for item in option))
    assert result.returncode == 1, result.stderr
    statuses = [item["status"] for item in json.loads(files[0].read_text())["results"]]
    assert statuses == ["passed", "failed", "failed"]
    for text in (result.stdout, *(file.read_text(encoding="utf-8") for file in files[:2])):
        assert "ud800 text" in text
        assert "more than 100 levels" in " ".join(text.replace("│", "").split())
    assert ET.parse(files[2]).getroot()[0].get("tests") == "3"
    # The recorded text stands for the same value when it is replayed.
    assert run("record", *target, "--output", recording).returncode == 0
    replayed = run("replay", *target, "--recording", recording)
    assert "3 passed, 0 failed, 1 skipped" in replayed.stdout, replayed.stderr


def test_invalid_configuration_exits_with_2(tmp_path):
    path = tmp_path / "parity.yaml"
    path.write_text("version: 1")
    result = run("check", "--config", path)
    assert result.returncode == 2
    assert "not a valid configuration" in result.stderr
    assert "Traceback" not in result.stderr


def test_an_argument_that_rest_would_not_receive_exits_with_2(tmp_path):
    """`dry_run` reached only the tool, so REST really wrote and the check still passed."""

    def write(rest, **case):
        mapping = {
            "name": "create",
            "rest": {"method": "POST", "path": "/orders", "body_arg": "payload"} | rest,
            "mcp": {"tool": "create"},
            "cases": [{"name": "dry run", "args": {"payload": {"a": 1}}} | case],
        }
        target = {"base_url": "http://127.0.0.1:1"}
        config = {"version": 1, "name": "t", "target": target, "mappings": [mapping]}
        path = tmp_path / "parity.yaml"
        path.write_text(json.dumps(config))
        return path

    both = {"args": {"payload": {"a": 1}, "dry_run": True}}
    # The setting uses the name of the argument, so the message has to as well.
    for rest in ({}, {"arg_names": {"dry_run": "dryRun"}}):
        result = run("check", "--config", write(rest, **both))
        message = " ".join(result.stderr.split())
        assert result.returncode == 2
        assert "case 'dry run' would not send ['dry_run'] to REST" in message
        assert "List it in 'query_args' if REST needs it" in message
        assert "move it to 'mcp_args' if only the tool does" in message

    # Both ways out of the message work.
    for rest, case, query in (
        ({"query_args": ["dry_run"]}, both, {"dry_run": True}),
        ({}, {"mcp_args": {"dry_run": True}}, {}),
    ):
        mapping = load_config(write(rest, **case)).mappings[0]
        loaded = mapping.cases[0]
        assert build_request(mapping.rest, loaded.for_rest) == ("/orders", query, {"a": 1})
        assert loaded.for_mcp == both["args"]


@pytest.mark.parametrize("command", ["check", "record", "replay"])
def test_unreachable_target_exits_with_3(command):
    result = run(command, "--config", CONTRACT, "--base-url", "http://127.0.0.1:1")
    assert result.returncode == 3
    assert "Traceback" not in result.stderr


def test_html_escapes_responses():
    hostile = "<script>alert(1)</script>"
    seen = Observation(outcome=Outcome.SUCCESS, data={"x": hostile}, message=hostile)
    result = CheckResult(
        id=hostile,
        mapping=hostile,
        name=hostile,
        kind=Kind.CONTRACT,
        dimension=Dimension.RESPONSE,
        status=Status.PASSED,
        tool=hostile,
        rest=seen,
        mcp=seen,
    )
    report = Report(
        toolkit_version="0",
        name=hostile,
        command="check",
        generated_at=datetime.now(UTC),
        duration_ms=1,
        rest_url="http://x",
        mcp_url="http://x/mcp",
        results=[result],
    )
    assert "<script" not in html.render(report)
    report.results[0].name = "control \x00 character"
    assert ET.fromstring(junit.render(report))[0][0].get("name") == "control \ufffd character"


def test_the_full_matrix_fits_an_80_column_terminal(fixed_url):
    result = run("check", "--config", CONTRACT, "--base-url", fixed_url, "--replay")
    assert result.returncode == 0
    header = next(line for line in result.stdout.splitlines() if "Mapping" in line)
    assert header.split() == [
        *("Mapping", "Resp", "Authn", "Authz", "Tenant", "Valid", "Error", "Schema", "Logic"),
        "Replay",
    ]
    assert "list_customer_orders " in result.stdout


def test_a_response_cannot_control_the_terminal():
    codes = "a\x1b[2J\x1b]0;title\x07\r\x08\x7f\x9b1mz"
    seen = Observation(outcome=Outcome.SUCCESS, data={codes: codes})
    failed = Observation(outcome=Outcome.FORBIDDEN, message=codes)
    text = {"code": "body", "message": codes, "path": codes, "hint": codes}
    result = CheckResult(
        id=codes,
        mapping=codes,
        name=codes,
        kind=Kind.REPLAY,
        dimension=Dimension.RESPONSE,
        status=Status.FAILED,
        tool=codes,
        identity=codes,
        args={codes: codes},
        rest_args={codes: [codes]},
        expected={"outcome": ["success"]},
        rest=seen,
        mcp=failed,
        recorded=seen,
        findings=[
            Finding(**text, expected=codes, actual={codes: codes}),
            Finding(**text, expected_label=codes, actual_label=codes, expected=[codes], actual=1),
        ],
        notes=[codes, "first\r\nsecond"],
    )
    report = Report(
        toolkit_version="0",
        name=codes,
        command="check",
        generated_at=datetime.now(UTC),
        duration_ms=1,
        rest_url="http://localhost",
        mcp_url="http://localhost",
        results=[result],
    )
    for color in (None, "truecolor"):
        output = io.StringIO()
        console = Console(file=output, width=400, color_system=color, force_terminal=bool(color))
        terminal.render(report, console, verbose=True)
        # What is left after the colours of ToolParity itself.
        shown = re.sub(r"\x1b\[[\d;]*m", "", output.getvalue())
        assert not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", shown)
        assert r"a\x1b[2J\x1b]0;title\x07\x0d\x08\x7f\x9b1mz" in shown
        assert "first" in shown


def test_differences_in_a_root_array_do_not_expose_passwords(extra_url, tmp_path):
    # /keys and the keys tool in tests/extra_app.py each return a rows array.
    mapping = {
        "name": "keys",
        "rest": {"path": "/keys", "result_path": "rows"},
        "mcp": {"tool": "keys", "result_path": "rows"},
        "check_schema": False,
        "cases": [{"name": "list"}],
    }
    config = {
        "version": 1,
        "name": "Synthetic rows",
        "target": {"base_url": extra_url, "mcp_url": "/assistant"},
        "mappings": [mapping],
    }
    path = tmp_path / "parity.yaml"
    path.write_text(json.dumps(config), encoding="utf-8")
    args = ["check", "-c", str(path)]
    for fmt in ("json", "html", "junit"):
        args.extend([f"--{fmt}", str(tmp_path / fmt)])
    run = CliRunner().invoke(main, args)
    assert run.exit_code == 1, run.output
    outputs = {fmt: (tmp_path / fmt).read_text() for fmt in ("json", "html", "junit")}
    outputs["terminal"] = run.output
    assert "$[0].password" in outputs["json"]
    assert [fmt for fmt, text in outputs.items() if "word-of-" in text] == []
