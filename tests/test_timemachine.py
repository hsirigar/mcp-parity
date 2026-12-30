import asyncio
import json
import time

import httpx2
import pytest
from mcp_types import Tool

from tests.conftest import CONTRACT
from toolparity.config import Expectation, Identity, load_config
from toolparity.errors import ConfigError
from toolparity.models import Dimension, Kind, Outcome, Status
from toolparity.reporting import html, junit
from toolparity.runner import Session, run_checks
from toolparity.schema import compare_tool_versions
from toolparity.timemachine import (
    _redacted,
    load_recording,
    record,
    replay,
    save_recording,
)


def session(url, path=CONTRACT):
    return Session(load_config(path, base_url=url, environ={}))


@pytest.fixture(scope="module")
def recording_path(fixed_url, tmp_path_factory):
    recording, skipped = asyncio.run(record(session(fixed_url)))
    assert skipped == []
    path = tmp_path_factory.mktemp("recording") / "baseline.json"
    save_recording(recording, path)
    return path


def test_unchanged_backend_has_no_regressions(fixed_url, recording_path):
    results = asyncio.run(replay(session(fixed_url), load_recording(recording_path)))
    assert len(results) == 34
    assert {result.status for result in results} == {Status.PASSED}


def test_changed_backend_reports_output_error_and_schema_changes(regressed_url, recording_path):
    results = asyncio.run(replay(session(regressed_url), load_recording(recording_path)))
    failed = {r.id: {f.code for f in r.findings} for r in results if r.status is Status.FAILED}
    assert failed == {
        "replay::get_order::volume discount applies from 10 units": {"output_change"},
        "replay::list_customer_orders::admin lists orders": {"output_change"},
        "replay::list_customer_orders::status filter": {"output_change"},
        "replay::list_customer_orders::tool schema": {"schema_change"},
        "replay::check_inventory::unknown sku": {"outcome_change"},
    }


def test_replay_compares_the_data_of_a_tool_even_if_rest_answers_differently(
    regressed_url, recording_path
):
    changed = session(regressed_url)
    changed.config.normalize.compare_data = False
    results = asyncio.run(replay(changed, load_recording(recording_path)))
    codes = {f.code for result in results for f in result.findings}
    assert codes == {"output_change", "schema_change", "outcome_change"}


def test_recordings_contain_no_credentials(recording_path):
    text = recording_path.read_text()
    for forbidden in ("demo-acme", "demo-globex", "not-a-valid-token", "Bearer", "uthorization"):
        assert forbidden not in text


def test_the_committed_recording_matches_the_fixed_app(fixed_url):
    recording = load_recording(CONTRACT.parent / "recordings/demo-orders.json")
    results = asyncio.run(replay(session(fixed_url), recording))
    assert {result.status for result in results} == {Status.PASSED}


SAFETY = """
version: 1
name: Safety
target: {base_url: "http://placeholder", mcp_url: /assistant}
identities: {user: {bearer_token: user-secret-token}}
mappings:
  - name: echo
    rest: {path: /echo}
    mcp: {tool: echo}
    read_only: true
    cases:
      - {name: echoes, as: user}
      - {name: secret argument, as: user, args: {password: hunter2hunter2}}
  - name: not designated
    rest: {path: /echo}
    mcp: {tool: write}
    cases: [{name: a}]
  - name: wrongly designated
    rest: {path: /echo}
    mcp: {tool: write}
    read_only: true
    cases: [{name: a}]
"""


@pytest.fixture
def safety(tmp_path):
    path = tmp_path / "parity.yaml"
    path.write_text(SAFETY)
    return path


def test_only_read_only_tools_are_called_and_echoed_secrets_are_removed(extra_url, safety):
    recording, skipped = asyncio.run(record(session(extra_url, safety)))
    assert [call.name for call in recording.calls] == ["echoes"]
    text = recording.model_dump_json()
    assert "user-secret-token" not in text
    assert '"abc"' not in text
    assert len(skipped) == 3
    assert httpx2.get(f"{extra_url}/healthz").json() == {"writes": []}
    # The redacted baseline still compares equal to a fresh, redacted answer.
    # Cases that can never be recorded are listed, but they are nobody's mistake.
    for required in (False, True):
        results = asyncio.run(
            replay(session(extra_url, safety), recording, require_recorded=required)
        )
        assert [(result.mapping, result.name, result.status) for result in results] == [
            ("echo", "tool schema", Status.PASSED),
            ("echo", "echoes", Status.PASSED),
            ("echo", "secret argument", Status.SKIPPED),
            ("wrongly designated", "tool schema", Status.SKIPPED),
            ("wrongly designated", "a", Status.SKIPPED),
        ]
    assert [result.notes for result in results[2:4]] == [
        ["It cannot be recorded: its arguments contain credentials."],
        ["It cannot be recorded: the server declares this tool is not read-only."],
    ]


def test_a_case_without_a_recorded_answer_is_reported(fixed_url):
    config = load_config(CONTRACT, base_url=fixed_url, environ={})
    recording = load_recording(config.recording)
    everything = len(recording.calls) + len(recording.tools)
    # As if a case and a mapping had been added to the contract later.
    dropped = recording.calls.pop(0)
    del recording.tools["get_order_status"]
    later = [call.name for call in recording.calls if call.tool == "get_order_status"]
    recording.calls = [call for call in recording.calls if call.tool != "get_order_status"]
    for required, status in ((False, Status.SKIPPED), (True, Status.FAILED)):
        results = asyncio.run(replay(Session(config), recording, require_recorded=required))
        assert len(results) == everything
        assert [(r.mapping, r.name) for r in results if r.status is status] == [
            (dropped.mapping, dropped.name),
            ("get_order_status", "tool schema"),
            *(("get_order_status", name) for name in later),
        ]
        assert {r.status for r in results} == {Status.PASSED, status}
    assert results[-1].findings[0].code == "not_recorded"
    chosen = Session(config, (dropped.name,))
    assert [r.name for r in asyncio.run(replay(chosen, recording))].count(dropped.name) == 1


def test_an_answer_that_contradicts_the_contract_is_not_recorded(fixed_url):
    current = session(fixed_url)
    current.config.identities["acme_admin"].bearer_token = "expired-token"
    current.config.discovery_identity = "acme_support"
    recording, skipped = asyncio.run(record(current))
    assert "acme_admin" not in {call.identity for call in recording.calls}
    reason = "get_order::admin reads an order: answered 'unauthenticated' instead of 'success'"
    assert reason in skipped


def test_replay_can_be_limited(fixed_url, recording_path):
    config = load_config(CONTRACT, base_url=fixed_url, environ={})
    results = asyncio.run(
        replay(Session(config, ("Unknown Order",)), load_recording(recording_path))
    )
    assert [result.id for result in results] == [
        "replay::get_order::unknown order",
        "replay::get_order_status::unknown order",
    ]


def test_an_edited_recording_cannot_call_other_tools(extra_url, safety, tmp_path):
    recording, _ = asyncio.run(record(session(extra_url, safety)))
    data = json.loads(recording.model_dump_json())
    for mapping, tool in (("not designated", "write"), ("echo", "write"), ("unknown", "echo")):
        data["calls"][0] |= {"mapping": mapping, "tool": tool}
        path = tmp_path / "edited.json"
        path.write_text(json.dumps(data))
        with pytest.raises(ConfigError, match="does not designate as read-only"):
            asyncio.run(replay(session(extra_url, safety), load_recording(path)))
    # The server's own annotation blocks the call even if the configuration allows it.
    data["calls"][0] |= {"mapping": "wrongly designated", "tool": "write"}
    path.write_text(json.dumps(data))
    with pytest.raises(ConfigError, match="no schema for the tool 'write'"):
        asyncio.run(replay(session(extra_url, safety), load_recording(path)))
    data["tools"] = {"write": data["tools"]["echo"] | {"name": "write"}}
    path.write_text(json.dumps(data))
    results = asyncio.run(replay(session(extra_url, safety), load_recording(path)))
    results = [result for result in results if result.status is not Status.SKIPPED]
    assert [result.name for result in results] == ["tool schema", "echoes"]
    assert all(result.status == Status.FAILED for result in results)
    assert all(result.findings[0].code == "tool_unsafe" for result in results)
    filtered = Session(load_config(safety, base_url=extra_url), ("echoes",))
    [blocked, _] = asyncio.run(replay(filtered, load_recording(path)))
    assert blocked.status == Status.FAILED and blocked.findings[0].code == "tool_unsafe"
    assert httpx2.get(f"{extra_url}/healthz").json() == {"writes": []}


def test_invalid_recordings_are_rejected(tmp_path):
    with pytest.raises(ConfigError, match="toolparity record"):
        load_recording(tmp_path / "missing.json")
    path = tmp_path / "bad.json"
    path.write_text("{}")
    with pytest.raises(ConfigError, match="not a valid recording"):
        load_recording(path)
    # Some editors and shells on Windows save text this way.
    path.write_text("{}", encoding="utf-16")
    with pytest.raises(ConfigError, match="not a valid recording: it is not UTF-8 text"):
        load_recording(path)


def test_a_header_value_can_be_any_word(fixed_url, regressed_url, broken_url, tmp_path):
    """It is removed from the answers of the application, but not from the report itself."""
    words = [*Outcome, *Dimension, *Kind, *Status, "get_order", "order 1001", "object", "string"]
    words += ["integer", "outcome", "message", "findings", "REST", "recorded", "acme_admin"]

    def config(url, headers):
        config = load_config(CONTRACT, base_url=url, environ={})
        config.identities["words"] = Identity(headers=headers)
        return config

    headers = {f"X-Word-{number}": str(word) for number, word in enumerate(words)}
    seen = {}
    for name, given in (("plain", {}), ("words", headers)):
        path = tmp_path / f"{name}.json"
        checking, recording = Session(config(broken_url, given)), Session(config(fixed_url, given))
        save_recording(asyncio.run(record(recording))[0], path)
        results = asyncio.run(run_checks(checking))
        for url in (fixed_url, regressed_url):
            results += asyncio.run(replay(Session(config(url, given)), load_recording(path)))
        report = checking.report("check", 0, results)
        for render in (html.render, junit.render):
            assert render(report)
        seen[name] = [(r.id, r.kind, r.status, len(r.findings)) for r in report.results]
    assert seen["words"] == seen["plain"]
    assert {status for _, _, status, _ in seen["plain"]} == {Status.PASSED, Status.FAILED}


def test_selected_call_on_a_removed_tool_cannot_vanish(fixed_url):
    config = load_config(CONTRACT, environ={}, base_url=fixed_url)
    recording = load_recording(config.recording)
    # Model an older deployment in which one of two selected tools had a different name.
    previous = "legacy_order_status"
    current = "get_order_status"
    mapping = next(item for item in config.mappings if item.mcp.tool == current)
    mapping.mcp.tool = previous
    recording.tools[previous] = recording.tools.pop(current) | {"name": previous}
    for call in recording.calls:
        if call.tool == current:
            call.tool = previous
    assert sum(call.name == "unknown order" for call in recording.calls) == 2
    session = Session(config, ("unknown order",))
    started = time.perf_counter()
    results = asyncio.run(replay(session, recording))
    report = session.report("replay", started, results)
    assert report.exit_code == 1, [(r.id, r.status) for r in report.results]
    assert [(r.mapping, r.status) for r in results] == [
        ("get_order", Status.PASSED),
        ("get_order_status", Status.FAILED),
    ]
    assert results[1].findings[0].code == "tool_removed"
    assert results[1].mcp is None


def test_a_recording_keeps_the_schema_of_a_credential_argument():
    def recorded(kind):
        schema = {"type": "object", "properties": {"password": {"type": kind}}}
        tool = Tool(name="login", input_schema=schema)
        session = Session(load_config(CONTRACT, environ={}))
        return Tool.model_validate(_redacted(session, tool))

    assert recorded("string").input_schema["properties"] == {"password": {"type": "string"}}
    assert compare_tool_versions(recorded("string"), recorded("integer")).breaking


def test_a_recording_hides_what_a_result_path_selects_from_a_credential_field(fixed_url):
    selecting = session(fixed_url)
    selecting.config.redact_fields = ["items"]
    mapping = selecting.config.mappings[0]
    mapping.mcp.result_path = "items"
    del selecting.config.mappings[1:], mapping.cases[1:]
    mapping.cases[0].expect = Expectation()
    selecting = Session(selecting.config)
    recording, skipped = asyncio.run(record(selecting))
    assert skipped == []
    values = {value for item in recording.calls[0].data for value in item.values()}
    assert values == {"[REDACTED]"}
    results = asyncio.run(replay(selecting, recording))
    assert {result.status for result in results} == {Status.PASSED}
