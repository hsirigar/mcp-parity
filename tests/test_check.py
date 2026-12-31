"""The contract against real servers: the central integration."""

import asyncio
import io

import httpx2
import pytest
from mcp_types import Tool, ToolAnnotations
from rich.console import Console

from tests.conftest import CONTRACT
from toolparity.config import (
    Case,
    Expectation,
    Normalize,
    ParityConfig,
    RestEndpoint,
    is_local,
    load_config,
)
from toolparity.errors import ConfigError, TargetError
from toolparity.mcp_client import McpClient
from toolparity.models import Observation, Outcome, Status
from toolparity.reporting import terminal
from toolparity.reporting.html import render
from toolparity.rest_client import RestClient, RestReply
from toolparity.runner import Session, judge, run_checks, run_ordered


def test_worker_count_is_bounded_and_results_stay_in_order():
    async def exercise():
        active = peak = 0
        first_finished = asyncio.Event()

        async def read(index):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if index == 0:
                await first_finished.wait()
            else:
                first_finished.set()
            await asyncio.sleep(0)
            active -= 1
            return index

        cases = list(range(1000))
        assert await asyncio.wait_for(run_ordered(cases, read, 4), timeout=5) == cases
        assert peak == 4 and active == 0

    asyncio.run(exercise())


def test_concurrent_reads_wait_for_sequential_cases(extra_url):
    events = []

    class TracedSession(Session):
        async def observe_rest(self, mapping, case):
            events.append(("start", mapping.name))
            return await super().observe_rest(mapping, case)

        async def observe_mcp(self, mapping, identity, args):
            seen = await super().observe_mcp(mapping, identity, args)
            events.append(("end", mapping.name))
            return seen

    def entry(name, method, read_only):
        get = method == "GET"
        return {
            "name": name,
            "rest": {"method": method, "path": "/profile" if get else "/search"},
            "mcp": {"tool": "profile" if get else "search"},
            "read_only": read_only,
            "check_schema": False,
            "cases": [{"name": "first"}, {"name": "second"}],
        }

    config = ParityConfig.model_validate(
        {
            "version": 1,
            "name": "Ordering",
            "target": {"base_url": extra_url, "mcp_url": "/assistant"},
            "mappings": [
                entry("before", "GET", True),
                entry("post", "POST", True),
                entry("unmarked", "GET", False),
                entry("after", "GET", True),
            ],
        }
    )
    results = asyncio.run(run_checks(TracedSession(config, concurrency=4)))
    assert len(results) == 8 and all(r.status == Status.PASSED for r in results)
    assert events == [
        *[("start", "before")] * 2,
        *[("end", "before")] * 2,
        *[("start", "post"), ("end", "post")] * 2,
        *[("start", "unmarked"), ("end", "unmarked")] * 2,
        *[("start", "after")] * 2,
        *[("end", "after")] * 2,
    ]


# Every defect in demo/broken.py and the checks that must reveal it, and nothing else.
BROKEN = {
    # get_order skips authentication, roles, and tenants.
    "get_order::anonymous caller is rejected",
    "get_order::invalid token is rejected",
    "get_order::warehouse may not read order details",
    "get_order::another tenant's order is hidden",
    # list_customer_orders has its own types and response shape.
    "list_customer_orders::tool schema matches OpenAPI",
    "list_customer_orders::admin lists orders",
    "list_customer_orders::status filter",
    "list_customer_orders::limit has an upper bound",
    "list_customer_orders::unknown status is rejected",
    # check_inventory forgets reserved units, and neither interface checks roles.
    "check_inventory::warehouse checks stock",
    "check_inventory::fully reserved stock is not available",
    "check_inventory::support may not check stock",
    # get_order_status takes `principal` as an argument and raises HTTPException.
    "get_order_status::tool schema matches OpenAPI",
    "get_order_status::anonymous caller is rejected",
    "get_order_status::another tenant's order is hidden",
    "get_order_status::unknown order",
}


def check(path, url, **overrides):
    config = load_config(path, base_url=url, environ={})
    for name, value in overrides.items():
        setattr(config, name, value)
    results = asyncio.run(run_checks(Session(config)))
    return {result.id: result for result in results}


@pytest.fixture(scope="module")
def broken(broken_url):
    return check(CONTRACT, broken_url)


def test_fixed_app_passes_every_check(fixed_url):
    results = check(CONTRACT, fixed_url)
    assert len(results) == 34
    assert {r.id: r.findings for r in results.values() if r.status is not Status.PASSED} == {}


def test_broken_app_fails_exactly_the_intended_checks(broken):
    assert {r.id for r in broken.values() if r.status is Status.FAILED} == BROKEN
    assert {r.status for r in broken.values()} == {Status.PASSED, Status.FAILED}


def test_agreement_on_a_wrong_authorization_decision_fails(broken):
    result = broken["check_inventory::support may not check stock"]
    assert result.rest.data == result.mcp.data
    assert [f.code for f in result.findings] == ["outcome", "outcome", "agreed_but_wrong"]


def test_a_caller_that_clients_can_forge_is_explained(broken):
    [finding] = broken["get_order_status::tool schema matches OpenAPI"].findings
    assert finding.path == "arguments.principal"
    assert "Depends" in finding.hint


def test_masked_http_exception_is_explained(broken):
    result = broken["get_order_status::unknown order"]
    assert (result.rest.outcome, result.mcp.outcome) == (Outcome.NOT_FOUND, Outcome.SERVER_ERROR)
    assert "ToolError" in result.findings[0].hint


def test_an_unreachable_app_is_an_error_not_an_agreement(tmp_path):
    results = check(CONTRACT, "http://127.0.0.1:1")
    assert {result.status for result in results.values()} == {Status.ERROR}


def test_a_wrong_mcp_url_is_an_error_even_where_not_found_is_expected(fixed_url):
    config = load_config(CONTRACT, base_url=fixed_url, mcp_url="/nope", environ={})
    results = asyncio.run(run_checks(Session(config)))
    assert {result.status for result in results} == {Status.ERROR}


EXTRA = """
version: 1
name: Extra
target: {base_url: "http://placeholder", mcp_url: /assistant}
identities: {user: {bearer_token: user-secret-token}}
error_patterns: [{pattern: "^E-1234", outcome: not_found}]
mappings:
  - name: quote
    rest:
      method: POST
      path: /quotes
      arg_names: {product_name: product}
      query_args: [currency]
      result_path: data
    mcp: {tool: quote}
    normalize: {rename_mcp_fields: {product_name: productName}}
    cases:
      - {name: ok, args: {product_name: a, units: 2, currency: USD}, expect: {body: {price: 5}}}
      - {name: bad, args: {product_name: a, units: 0}, expect: {outcome: invalid_input}}
      - {name: no expectation, args: {product_name: a, units: 1}}
  - name: search
    rest: {method: POST, path: /search}
    mcp: {tool: search}
    cases: [{name: only defaults, expect: {body: {limit: 10}}}]
  - name: report
    rest: {method: POST, path: /reports}
    mcp: {tool: report}
    cases:
      - {name: without a body, expect: {body: {about: everything}}}
      - {name: with a body, args: {product: tea, units: 1}, expect: {body: {about: tea}}}
  - name: slow
    rest: {path: /slow}
    mcp: {tool: slow}
    cases: [{name: times out}]
  - name: crash
    rest: {path: /crash}
    mcp: {tool: crash}
    cases: [{name: both crash}]
  - name: bad_output
    rest: {path: /crash}
    mcp: {tool: bad_output}
    cases: [{name: tool bug, expect: {outcome: server_error}}]
  - name: custom_error
    rest: {path: "/tasks/{task_id}"}
    mcp: {tool: custom_error}
    check_schema: false
    cases: [{name: custom, rest_args: {task_id: 2}, expect: {outcome: not_found}}]
  - name: delete
    rest: {method: DELETE, path: "/items/{item_id}"}
    mcp: {tool: delete_item}
    cases:
      - {name: each its own, rest_args: {item_id: 1}, mcp_args: {item_id: 2}}
      - {name: both gone, args: {item_id: 1}, expect: {outcome: not_found}}
  - name: profile
    rest: {path: /profile}
    mcp: {tool: profile}
    check_schema: false
    cases: [{name: leak in text, expect: {must_not_contain: [Müller]}}]
  - name: typo
    rest: {path: /healthz}
    mcp: {tool: no_such_tool}
    cases: [{name: typo}]
"""


@pytest.fixture(scope="module")
def extra(extra_url, tmp_path_factory):
    path = tmp_path_factory.mktemp("extra") / "parity.yaml"
    path.write_text(EXTRA, encoding="utf-8")
    return check(path, extra_url, timeout_seconds=1)


def test_an_unrelated_app_with_bodies_envelopes_and_renamed_fields(extra):
    for name in ("tool schema matches OpenAPI", "ok", "bad", "no expectation"):
        result = extra[f"quote::{name}"]
        assert (result.status, result.findings) == (Status.PASSED, [])


def test_a_body_whose_fields_are_all_optional(extra):
    assert extra["search::only defaults"].findings == []
    assert extra["search::tool schema matches OpenAPI"].findings == []


def test_an_optional_body_is_left_out(extra):
    assert extra["report::tool schema matches OpenAPI"].findings == []
    assert extra["report::without a body"].findings == []
    assert extra["report::with a body"].findings == []


def test_timeouts_are_reported_for_both_interfaces(extra):
    result = extra["slow::times out"]
    assert result.status is Status.ERROR
    assert ["within 1s" in finding.message for finding in result.findings] == [True, True]


def test_an_answer_that_never_ends_is_no_answer(extra_url):
    client = RestClient(extra_url, 0.5)

    async def exercise():
        async with asyncio.timeout(10):  # Without a limit, this test would never end either.
            reply = await client.call(RestEndpoint(path="/endless"), {}, {})
            with pytest.raises(TargetError, match=r"no answer within 0\.5s"):
                await client.fetch_openapi(f"{extra_url}/endless", {})
            return reply

    assert asyncio.run(exercise()) == RestReply(None, error="no answer within 0.5s")


def test_two_crashes_are_not_agreement(extra):
    assert extra["crash::both crash"].status is Status.FAILED


def test_a_validation_error_inside_a_tool_is_a_server_error(extra):
    assert extra["bad_output::tool bug"].status is Status.PASSED


def test_a_write_can_use_a_different_record_on_each_interface(extra):
    result = extra["delete::each its own"]
    assert (result.status, result.findings) == (Status.PASSED, [])
    assert (result.rest_args, result.args) == ({"item_id": 1}, {"item_id": 2})
    assert extra["delete::both gone"].status is Status.PASSED


def test_a_leak_that_only_the_model_sees_is_found(extra):
    [finding] = extra["profile::leak in text"].findings
    assert (finding.code, "MCP" in finding.message) == ("forbidden_content", True)


def test_custom_error_patterns(extra):
    assert extra["custom_error::custom"].status is Status.PASSED


def test_a_missing_tool_is_reported(extra):
    assert extra["typo::tool schema matches OpenAPI"].findings[0].code == "unknown_tool"
    assert extra["typo::typo"].status is Status.FAILED


HIDDEN = """
version: 1
name: Hidden tools
target: {base_url: "http://placeholder", mcp_url: /assistant}
identities: {user: {bearer_token: user-secret-token}, guest: {bearer_token: guest-token}}
error_patterns: [{pattern: "^unknown tool", outcome: forbidden}]
mappings:
  - name: audit
    rest: {path: /audit}
    mcp: {tool: audit}
    check_schema: false
    cases:
      - {name: allowed, as: user}
      - {name: hidden, as: guest, dimension: authorization, expect: {outcome: forbidden}}
"""


def test_a_tool_that_is_hidden_from_a_caller_can_count_as_forbidden(extra_url, tmp_path):
    path = tmp_path / "parity.yaml"
    path.write_text(HIDDEN)
    results = check(path, extra_url)
    assert {name: result.findings for name, result in results.items()} == {
        "audit::allowed": [],
        "audit::hidden": [],
    }

    # Without the pattern the report explains what to do.
    path.write_text(HIDDEN.replace("^unknown tool", "^something else"))
    result = check(path, extra_url)["audit::hidden"]
    assert result.mcp.outcome is Outcome.UNCLASSIFIED_ERROR
    hint = result.findings[0].hint
    assert "Check the name" in hint and "error_patterns" in hint


def test_a_misspelled_tool_never_counts_as_forbidden(extra_url, tmp_path):
    path = tmp_path / "parity.yaml"
    path.write_text(HIDDEN.replace("{tool: audit}", "{tool: audti}"))
    result = check(path, extra_url)["audit::hidden"]
    assert (result.status, result.rest.outcome) == (Status.FAILED, Outcome.FORBIDDEN)
    assert result.mcp.outcome is Outcome.UNCLASSIFIED_ERROR
    # The same if nobody can tell whether the tool exists.
    config = load_config(path, base_url=extra_url, environ={})
    session = Session(config)

    async def unavailable(**_):
        raise TargetError("no list")

    session.list_tools = unavailable
    assert asyncio.run(run_checks(session))[1].mcp.outcome is Outcome.UNCLASSIFIED_ERROR


PROSE = """
version: 1
name: Prose
target: {base_url: "http://placeholder", mcp_url: /assistant}
normalize: {compare_data: false}
mappings:
  - name: task
    rest: {path: "/tasks/{task_id}"}
    mcp: {tool: task}
    cases:
      - {name: found, args: {task_id: 1}}
      - {name: missing, args: {task_id: 2}, expect: {outcome: not_found}}
      - {name: leak, args: {task_id: 1}, expect: {must_not_contain: [private note]}}
      - {name: another outcome, args: {task_id: 3}, expect: {outcome: [success, not_found]}}
      - {name: stated body, args: {task_id: 1}, expect: {body: {id: 1}}}
"""


LOUD = {
    "leak": ["forbidden_content"],
    "another outcome": ["parity_outcome"],
    "stated body": ["body"],
}


def test_a_tool_that_answers_in_prose_can_be_compared_without_its_data(extra_url, tmp_path):
    path = tmp_path / "parity.yaml"
    path.write_text(PROSE)
    results = check(path, extra_url)
    schema = results["task::tool schema matches OpenAPI"]
    assert (schema.findings, "compare_data" in schema.notes[0]) == ([], True)
    found = results["task::found"]
    assert (found.findings, "not compared" in found.notes[0]) == ([], True)
    assert (results["task::missing"].findings, results["task::missing"].notes) == ([], [])
    # Everything else still counts.
    codes = {name: [f.code for f in results[f"task::{name}"].findings] for name in LOUD}
    assert codes == LOUD

    path.write_text(PROSE.replace("compare_data: false", ""))
    result = check(path, extra_url)["task::found"]
    assert [finding.code for finding in result.findings] == ["parity_data"]

    # A mapping has the last word.
    override = "normalize: {compare_data: true}\n    cases:"
    path.write_text(PROSE.replace("cases:", override))
    assert check(path, extra_url)["task::found"].status is Status.FAILED


def test_a_fitting_address_of_the_openapi_document_is_suggested(extra_url, tmp_path):
    path = tmp_path / "parity.yaml"
    contract = """
version: 1
name: Fixed parts
target: {base_url: "http://placeholder", mcp_url: /assistant}
mappings:
  - name: any_page
    rest: {path: "/{page}"}
    mcp: {tool: profile}
    schema_ignore: [page]
"""
    path.write_text(contract)
    [finding] = check(path, extra_url)["any_page::tool schema matches OpenAPI"].findings
    assert finding.code == "unknown_operation"
    assert "GET /healthz" in finding.hint and "openapi_path" in finding.hint

    path.write_text(contract.replace('"/{page}"', '"/{page}", openapi_path: /profile'))
    assert check(path, extra_url)["any_page::tool schema matches OpenAPI"].findings == []

    path.write_text(contract.replace('"/{page}"', '"/{page}", openapi_path: /typo'))
    [finding] = check(path, extra_url)["any_page::tool schema matches OpenAPI"].findings
    assert "does not describe GET /typo" in finding.message


STALE = """
version: 1
name: Stale token
target: {base_url: "http://placeholder"}
identities: {alice: {bearer_token: expired-token}}
mappings:
  - name: get_order
    rest: {path: "/orders/{order_id}"}
    mcp: {tool: get_order}
    read_only: true
    check_schema: false
    cases:
      - {name: no expectation, as: alice, args: {order_id: 1001}}
      - {name: declared, as: alice, args: {order_id: 1001}, expect: {outcome: unauthenticated}}
"""


def test_two_rejections_of_an_expired_token_are_not_agreement(fixed_url, tmp_path):
    path = tmp_path / "parity.yaml"
    path.write_text(STALE)
    results = check(path, fixed_url)
    failed = results["get_order::no expectation"]
    assert failed.status is Status.FAILED
    assert [f.code for f in failed.findings] == ["outcome", "outcome", "agreed_but_wrong"]
    assert "Check its credentials" in failed.findings[0].hint
    assert results["get_order::declared"].status is Status.PASSED


@pytest.mark.parametrize(
    ("document", "advice"), [("/openapi.json", True), ("/there-is-none", False)]
)
def test_an_open_tool_gets_advice_about_fastapi_only_if_the_app_uses_it(
    broken_url, tmp_path, document, advice
):
    path = tmp_path / "parity.yaml"
    contract = STALE.replace("declared, as: alice", "declared, dimension: authentication")
    path.write_text(contract.replace('placeholder"', f'placeholder", openapi_url: {document}'))
    findings = check(path, broken_url)["get_order::declared"].findings
    [hint] = [finding.hint for finding in findings if finding.hint]
    assert "Authenticate MCP requests too" in hint
    assert ("app.mcp(auth=" in hint) is advice


@pytest.mark.parametrize("written", ["2026-11-02T09:30:00Z", "2026-11-02T10:30:00+01:00"])
def test_an_expected_timestamp_can_be_copied_from_the_response(fixed_url, tmp_path, written):
    path = tmp_path / "parity.yaml"
    contract = STALE.replace("expired-token", "demo-acme-admin")
    # Unquoted, as people write it.
    path.write_text(
        contract.replace("outcome: unauthenticated", f"body: {{created_at: {written}}}")
    )
    assert check(path, fixed_url)["get_order::declared"].findings == []


SDK = """
version: 1
name: Official SDK
target: {base_url: "http://placeholder"}
mappings:
  - name: get_order
    rest: {path: "/orders/{order_id}"}
    mcp: {tool: get_order}
    cases:
      - {name: ok, args: {order_id: 1}, expect: {body: {id: 1}}}
      - {name: missing, args: {order_id: 7}, expect: {outcome: not_found}}
      - {name: invalid, args: {order_id: 0}, expect: {outcome: invalid_input}}
  - name: tags
    rest: {path: /tags}
    mcp: {tool: list_tags}
    cases:
      - {name: all, expect: {body: [a, ab, b]}}
      - {name: one, args: {prefix: b}}
      - {name: none, args: {prefix: x}, expect: {body: []}}
  - name: count
    rest: {path: /count}
    mcp: {tool: count}
    cases: [{name: scalar, expect: {body: 3}}]
  - name: crash
    rest: {path: /crash}
    mcp: {tool: crash}
    cases: [{name: both, expect: {outcome: server_error}}]
"""


def test_a_correct_server_built_with_the_official_sdk_passes(sdk_url, tmp_path):
    path = tmp_path / "parity.yaml"
    path.write_text(SDK)
    results = check(path, sdk_url)
    assert len(results) == 12
    assert {r.id: r.findings for r in results.values() if r.status is not Status.PASSED} == {}


def test_an_expected_null_is_not_the_same_as_no_expectation():
    def verdict(expect, data):
        case = Case.model_validate({"name": "c", "expect": expect})
        seen = Observation(outcome=Outcome.SUCCESS, data=data)
        return [(finding.code, finding.path) for finding in judge(case, seen, seen, Normalize())]

    for data in ({"id": 1}, {}, [], 0, False, ""):
        assert verdict({"body": None}, data) == [("body", "$")] * 2
        assert verdict({}, data) == []
    assert verdict({"body": None}, None) == []
    # Inside an object, null keeps its meaning: the field is null or missing.
    assert verdict({"body": {"note": None}}, {"id": 1}) == []
    with pytest.raises(ValueError, match="only checked for successful calls"):
        Case.model_validate({"name": "c", "expect": {"outcome": "not_found", "body": None}})


def test_reports_tell_an_expected_null_from_no_expectation(fixed_url):
    config = load_config(CONTRACT, base_url=fixed_url, environ={})
    for expect in ({}, {"body": None}):
        config.mappings[0].cases[0].expect = Expectation.model_validate(expect)
        session = Session(config, ("get_order::admin reads an order",))
        [result] = asyncio.run(run_checks(session))
        assert {"outcome": ["success"], "must_not_contain": []} | expect == result.expected
        assert len(result.findings) == 2 * len(expect)
        report = session.report("check", 0, [result])
        assert ("Response includes" in render(report)) == bool(expect)


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("http://localhost:8000", True),
        ("http://app.localhost", True),
        ("http://127.0.0.2:1/x", True),
        ("http://[::1]:8000", True),
        ("http://0.0.0.0:8000", True),
        ("https://api.example.com", False),
        ("http://localhost.example.com", False),
        ("http://127.0.0.1.example.com", False),
        ("http://localhost@example.com", False),
        ("http://10.0.0.1", False),
        ("http://app:8000", False),
    ],
)
def test_only_addresses_of_this_computer_are_local(url, local):
    assert is_local(url) is local


def writing(method="DELETE", tool="delete_item", **settings):
    """A contract with one case for a target that cannot answer."""
    mapping = {"name": "m", "rest": {"method": method, "path": "/a"}, "mcp": {"tool": tool}}
    mapping |= {"check_schema": False, "cases": [{"name": "c"}], **settings}
    target = {"base_url": "https://api.invalid", "mcp_url": "http://127.0.0.1:1/mcp"}
    return ParityConfig.model_validate(
        {"version": 1, "name": "t", "timeout_seconds": 1, "target": target, "mappings": [mapping]}
    )


def test_writes_elsewhere_need_permission():
    with pytest.raises(ConfigError, match="m::c") as refused:
        asyncio.run(run_checks(Session(writing())))
    assert "--allow-writes" in str(refused.value)
    for config, allowed in ((writing(), True), (writing(read_only=True), False)):
        results = asyncio.run(run_checks(Session(config, allow_writes=allowed)))
        assert [result.status for result in results] == [Status.ERROR]
    assert asyncio.run(run_checks(Session(writing("GET"))))
    # Checks that --only leaves out do not matter.
    assert asyncio.run(run_checks(Session(writing(), ("other",)))) == []


@pytest.mark.parametrize(("hint", "refused"), [(False, True), (True, False), (None, False)])
def test_a_tool_that_declares_that_it_writes_needs_permission_even_for_a_get(hint, refused):
    session = Session(writing("GET", read_only=True))
    annotations = ToolAnnotations(read_only_hint=hint)
    tool = Tool(name="delete_item", input_schema={"type": "object"}, annotations=annotations)
    session._tools = {"delete_item": tool}
    if refused:
        with pytest.raises(ConfigError, match="can change data"):
            asyncio.run(run_checks(session))
    else:
        assert asyncio.run(run_checks(session))


HIDDEN_RECORD = """
version: 1
name: Hidden record
target: {base_url: "http://placeholder"}
identities: {ada: {bearer_token: demo-acme-admin}, gil: {bearer_token: demo-globex-admin}}
discovery_identity: ada
mappings:
  - name: get_order_status
    rest: {path: "/orders/{order_id}/status"}
    mcp: {tool: get_order_status}
    cases:
      - name: hidden
        dimension: tenant_isolation
        as: ada
        args: {order_id: 2001}
        expect: {outcome: not_found}
  - name: get_order
    rest: {path: "/orders/{order_id}"}
    mcp: {tool: get_order}
    cases:
      - {name: owner, as: gil, args: {order_id: 2001}}
"""


@pytest.mark.parametrize(
    ("change", "proven"),
    [
        (("", ""), True),
        # The same address, but nobody has to see the record.
        (
            ("args: {order_id: 2001}}", "args: {order_id: 2001}, expect: {outcome: not_found}}"),
            False,
        ),
        (("as: gil, args: {order_id: 2001}", "as: ada, args: {order_id: 1001}"), False),
        # Each interface can be asked for its own record. Here, one of them does not exist.
        (
            (
                "args: {order_id: 2001}\n",
                "args: {order_id: 2001}\n        mcp_args: {order_id: 2999}\n",
            ),
            False,
        ),
    ],
)
def test_a_hidden_record_has_to_exist(fixed_url, tmp_path, change, proven):
    path = tmp_path / "parity.yaml"
    path.write_text(HIDDEN_RECORD.replace(*change))
    config = load_config(path, base_url=fixed_url, environ={})
    session = Session(config)
    results = asyncio.run(run_checks(session))
    hidden = next(result for result in results if result.name == "hidden")
    assert (hidden.status, hidden.unproven) == (Status.PASSED, not proven)
    report = session.report("check", 0, results)
    console = Console(file=io.StringIO(), width=300)
    terminal.render(report, console)
    for text in (console.file.getvalue(), render(report), report.model_dump_json()):
        assert ("No case shows that /orders/2" in text) is not proven


def test_a_field_of_an_expected_body_can_name_the_record():
    def unproven(name, body):
        case = {"name": "a", "dimension": "authorization", "expect": {"outcome": "not_found"}}
        other = {"name": "o", "rest": {"path": "/orders"}, "mcp": {"tool": "o"}}
        mapping = {"name": "c", "rest": {"path": f"/c/{{{name}}}/x"}, "mcp": {"tool": "c"}}
        mapping["cases"] = [case | {"args": {name: 3}}]
        other["cases"] = [{"name": "b", "expect": {"body": body}}]
        config = ParityConfig.model_validate(
            {
                "version": 1,
                "name": "t",
                "target": {"base_url": "http://a"},
                "mappings": [mapping, other],
            }
        )
        return config.unproven_records(config.mappings[0], config.mappings[0].cases[0])

    assert unproven("customer_id", {"customer_id": 3}) == []
    assert unproven("customer_id", {"customer_id": 4}) == ["/c/3"]
    assert unproven("customer_id", [{"customer_id": 3}]) == ["/c/3"]
    # This can be the id of anything.
    assert unproven("id", {"id": 3}) == ["/c/3"]


def test_a_record_below_another_shows_that_both_exist():
    def mapping(name, path, args, **case):
        cases = [{"name": "c", "args": args, **case}]
        return {"name": name, "rest": {"path": path}, "mcp": {"tool": name}, "cases": cases}

    hidden = {"dimension": "tenant_isolation", "expect": {"outcome": "not_found"}}
    for number, expected in ((3, []), (30, ["/customers/3"])):
        mappings = [
            mapping("customer", "/customers/{c}", {"c": 3}, **hidden),
            mapping("order", "/customers/{c}/orders/{o}", {"c": number, "o": 1}),
        ]
        config = ParityConfig.model_validate(
            {"version": 1, "name": "t", "target": {"base_url": "http://a"}, "mappings": mappings}
        )
        first = config.mappings[0]
        assert config.unproven_records(first, first.cases[0]) == expected


def test_the_demo_contract_shows_that_every_hidden_record_exists():
    config = load_config(CONTRACT, environ={})
    for mapping in config.mappings:
        for case in mapping.cases:
            assert config.unproven_records(mapping, case) == []


def test_a_misspelled_address_never_counts_as_not_found(fixed_url, tmp_path):
    def answer(contract):
        path = tmp_path / "parity.yaml"
        path.write_text(contract.replace("    cases:", "    check_schema: false\n    cases:"))
        config = load_config(path, base_url=fixed_url, environ={})
        return asyncio.run(run_checks(Session(config, ("::hidden",))))[0]

    assert answer(HIDDEN_RECORD).status is Status.PASSED
    typo = HIDDEN_RECORD.replace("/orders/{order_id}/status", "/ordrs/{order_id}/status")
    wrong = answer(typo)
    assert (wrong.status, wrong.rest.http_status) == (Status.FAILED, 404)
    assert wrong.rest.outcome is Outcome.UNCLASSIFIED_ERROR
    assert "Check 'rest.path'" in wrong.findings[0].hint
    # Nobody can tell without a document. A case that must succeed would fail with a wrong address.
    unknown = typo.replace('placeholder"', 'placeholder", openapi_url: /there-is-none')
    assert answer(unknown).status is Status.PASSED
    owner = "    cases:\n      - {name: owner, as: gil, args: {order_id: 2001}}\n"
    assert answer(typo.replace("    cases:\n", owner, 1)).status is Status.PASSED


@pytest.fixture
def elsewhere(monkeypatch):
    """The servers of the tests seem to be on another computer."""
    monkeypatch.setattr("toolparity.runner.is_local", lambda address: False)


def hidden_tool(url, *callers, tool="purge", **settings):
    identities = {
        "user": {"bearer_token": "user-secret-token"},
        "guest": {"bearer_token": "guest-1"},
    }
    cases = [{"name": f"as {caller}", "as": caller} for caller in callers]
    mapping = {"name": "m", "rest": {"path": "/profile"}, "mcp": {"tool": tool}, "cases": cases}
    target = {"base_url": url, "mcp_url": "/assistant"}
    config = {"version": 1, "name": "t", "target": target, "identities": identities, **settings}
    return ParityConfig.model_validate(config | {"mappings": [mapping | {"check_schema": False}]})


def test_a_tool_that_the_discovery_identity_cannot_see_needs_permission(extra_url, elsewhere):
    # The user can see what the server declares. The guest cannot, so nobody knows.
    for callers, reason in (
        (("user",), "These can change data there:\n  m::as user"),
        (("guest", "user"), "These can change data there:\n  m::as guest\n  m::as user"),
        (("guest",), r"whether they change data there:\n  m::as guest \(tool 'purge'\)"),
    ):
        with pytest.raises(ConfigError, match=reason) as refused:
            asyncio.run(run_checks(Session(hidden_tool(extra_url, *callers))))
        assert "Nothing was sent" in str(refused.value)
    assert httpx2.get(f"{extra_url}/healthz").json() == {"writes": []}
    # A tool without such a declaration is still allowed.
    [result] = asyncio.run(run_checks(Session(hidden_tool(extra_url, "guest", tool="profile"))))
    assert result.status is Status.PASSED


def test_a_caller_can_say_what_the_discovery_identity_may_not_list(fixed_url, elsewhere):
    config = load_config(CONTRACT, base_url=fixed_url, environ={})
    config.discovery_identity = "anonymous"
    for mapping in config.mappings:
        mapping.check_schema = False
    results = asyncio.run(run_checks(Session(config)))
    assert {result.status for result in results} == {Status.PASSED}
    with pytest.raises(ConfigError, match="set 'discovery_identity'"):
        asyncio.run(run_checks(Session(config, ("get_order::anonymous",))))


def test_nothing_is_sent_if_the_tool_list_does_not_answer(extra_url, elsewhere):
    session = Session(hidden_tool(extra_url, "user", timeout_seconds=1))
    session.mcp = McpClient("http://127.0.0.1:1/mcp", 1)
    results = asyncio.run(run_checks(session))
    assert [(result.status, result.rest, result.mcp) for result in results] == [
        (Status.ERROR, None, None)
    ]
    assert results[0].findings[0].message.startswith("The case was not sent: cannot list MCP tools")
    report = session.report("check", 0, results)
    assert report.exit_code == 3
    assert "The case was not sent" in render(report)
