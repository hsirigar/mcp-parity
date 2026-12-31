"""The Python API: a contract used from pytest."""

import asyncio
import subprocess
import sys

import pytest

from tests.conftest import CONTRACT, ROOT
from toolparity.errors import ConfigError, TargetError
from toolparity.testing import Parity

NOTES = {
    "version": 1,
    "name": "Notes",
    "target": {"base_url": "http://127.0.0.1:1", "mcp_url": "/assistant"},
    "identities": {"user": {"bearer_token": "${NOTES_TOKEN}"}},
    "mappings": [
        {
            "name": "create",
            "rest": {"method": "POST", "path": "/notes"},
            "mcp": {"tool": "create_note"},
        },
        {"name": "read", "rest": {"path": "/notes/{note_id}"}, "mcp": {"tool": "get_note"}},
        {"name": "echo", "rest": {"path": "/echo"}, "mcp": {"tool": "echo"}},
    ],
}
TOKEN = {"NOTES_TOKEN": "user-secret-token"}


@pytest.fixture(scope="module")
def notes(extra_url):
    return Parity(NOTES, base_url=extra_url, environ=TOKEN)


@pytest.fixture(scope="module")
def orders(fixed_url):
    return Parity(CONTRACT, base_url=fixed_url)


def test_both_interfaces_read_a_record_that_was_created_first(notes):
    for create in (notes.rest, notes.mcp):
        note = create("create", {"text": "hello"})
        answers = notes.check("read", {"note_id": note["id"]}, body={"text": "hello"})
        assert answers.rest == answers.mcp == note


def test_each_interface_can_continue_with_its_own_record(notes):
    created = notes.check("create", {"text": "hello"}, ignore_fields="id")
    assert created.rest["id"] != created.mcp["id"]
    notes.check(
        "read",
        rest_args={"note_id": created.rest["id"]},
        mcp_args={"note_id": created.mcp["id"]},
        ignore_fields=["id"],
    )


def test_a_difference_fails_and_is_described(notes):
    note = notes.rest("create", {"text": "hello!"})
    with pytest.raises(AssertionError) as failed:
        notes.check("read", {"note_id": note["id"]})
    message = str(failed.value)
    assert "In the MCP response, '$.text' has a different value" in message
    assert "REST: hello!" in message and "MCP: hello" in message
    with pytest.raises(AssertionError, match="must not appear"):
        notes.check("read", {"note_id": note["id"]}, must_not_contain="hello")
    with pytest.raises(AssertionError, match="REST answered 'not_found' instead of 'success'"):
        notes.rest("read", {"note_id": 1})
    with pytest.raises(AssertionError, match="MCP answered 'not_found' instead of 'success'"):
        notes.mcp("read", {"note_id": 1})
    notes.check("read", {"note_id": 1}, outcome="not_found")
    notes.rest("read", {"note_id": 1}, outcome=["forbidden", "not_found"])


def test_data_is_returned_as_it_is_but_messages_hide_credentials(notes):
    answers = notes.check("echo", identity="user")
    assert answers.rest["seen"] == "Bearer user-secret-token"
    with pytest.raises(AssertionError) as failed:
        notes.check("echo", identity="user", body={"seen": "x"})
    assert "[REDACTED]" in str(failed.value)
    assert "user-secret-token" not in str(failed.value) + repr(notes)


def test_it_works_in_an_asynchronous_test(notes):
    async def exercise():
        return notes.rest("create", {"text": "hello"})

    assert asyncio.run(exercise())["text"] == "hello"


def test_the_checks_of_a_contract_can_run_one_by_one(orders, broken_url):
    ids = orders.ids()
    assert len(ids) == len(set(ids)) == 34
    for check_id in ids:
        orders.run(check_id)
    broken = Parity(str(CONTRACT), base_url=broken_url)
    for check_id in (
        "get_order::another tenant's order is hidden",
        "get_order_status::tool schema matches OpenAPI",
    ):
        with pytest.raises(AssertionError, match="✗"):
            broken.run(check_id)


def test_mistakes_are_not_reported_as_differences(notes, orders):
    for wrong, message in (
        (lambda: notes.check("write"), "no mapping 'write'. It has: create, read, echo"),
        (lambda: notes.check("read"), "no argument for path parameter"),
        (lambda: notes.rest("read"), "no argument for path parameter"),
        (lambda: notes.check("echo", outcome="sucess"), "Input should be 'success'"),
        (lambda: notes.check("echo", identity="admin"), "identity 'admin' is not defined"),
        (lambda: orders.run("get_order"), "no check 'get_order'"),
        (lambda: Parity({"version": 1}), "the contract is not a valid configuration"),
        (lambda: Parity(NOTES, environ={}), "NOTES_TOKEN is not set"),
    ):
        with pytest.raises(ConfigError, match=message):
            wrong()


def test_no_answer_is_an_error_and_not_a_difference():
    nobody = Parity(NOTES, environ=TOKEN)
    for call in (nobody.check, nobody.rest, nobody.mcp):
        with pytest.raises(TargetError, match="did not answer"):
            call("read", {"note_id": 1})


def test_writes_elsewhere_need_permission():
    def elsewhere(**settings):
        return Parity(NOTES, base_url="http://api.invalid", environ=TOKEN, **settings)

    for call in (elsewhere().check, elsewhere().rest, elsewhere().mcp):
        with pytest.raises(ConfigError, match="allow_writes=True"):
            call("create", {"text": "x"})
    with pytest.raises(TargetError):
        elsewhere(allow_writes=True).rest("create", {"text": "x"})


def test_only_a_call_of_a_tool_depends_on_what_the_server_declares(extra_url, monkeypatch):
    monkeypatch.setattr("toolparity.runner.is_local", lambda address: False)
    reads = {"rest": {"path": "/profile"}, "mcp": {"tool": "write"}}
    contract = {**NOTES, "mappings": [{"name": "profile", **reads}]}
    parity = Parity(contract, base_url=extra_url, environ=TOKEN)
    assert parity.rest("profile") == {"id": 1}
    for call in (parity.mcp, parity.check):
        with pytest.raises(ConfigError, match="can change data"):
            call("profile")


def test_a_project_can_use_it_with_pytest(broken_url, tmp_path):
    (tmp_path / "test_orders.py").write_text(f"""
import pytest
from toolparity.testing import Parity

parity = Parity({str(CONTRACT)!r}, base_url={broken_url!r})

@pytest.mark.parametrize("check_id", parity.ids())
def test_contract(check_id):
    parity.run(check_id)
""")
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir"]
    done = subprocess.run(
        [*command, str(tmp_path), str(tmp_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=ROOT,
        timeout=60,
    )
    assert "16 failed, 18 passed" in done.stdout
    assert "MCP answered 'success' instead of 'not_found'" in done.stdout
    # Neither credentials nor the insides of ToolParity.
    assert "demo-acme-admin" not in done.stdout
    assert "src/toolparity" not in done.stdout
