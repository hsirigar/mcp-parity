"""The contract against real servers: the central integration."""

import asyncio

import pytest

from mcp_parity.config import load_config
from mcp_parity.models import Outcome, Status
from mcp_parity.runner import Session, run_checks
from tests.conftest import CONTRACT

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
    # get_order_status leaks `principal` and raises HTTPException.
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


def test_leaked_dependency_is_explained(broken):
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
    rest: {path: /missing}
    mcp: {tool: custom_error}
    check_schema: false
    cases: [{name: custom, expect: {outcome: not_found}}]
  - name: typo
    rest: {path: /healthz}
    mcp: {tool: no_such_tool}
    cases: [{name: typo}]
"""


@pytest.fixture(scope="module")
def extra(extra_url, tmp_path_factory):
    path = tmp_path_factory.mktemp("extra") / "parity.yaml"
    path.write_text(EXTRA)
    return check(path, extra_url, timeout_seconds=1)


def test_an_unrelated_app_with_bodies_envelopes_and_renamed_fields(extra):
    for name in ("tool schema matches OpenAPI", "ok", "bad", "no expectation"):
        result = extra[f"quote::{name}"]
        assert (result.status, result.findings) == (Status.PASSED, [])


def test_timeouts_are_reported_for_both_interfaces(extra):
    result = extra["slow::times out"]
    assert result.status is Status.ERROR
    assert ["within 1s" in finding.message for finding in result.findings] == [True, True]


def test_two_crashes_are_not_agreement(extra):
    assert extra["crash::both crash"].status is Status.FAILED


def test_a_validation_error_inside_a_tool_is_a_server_error(extra):
    assert extra["bad_output::tool bug"].status is Status.PASSED


def test_custom_error_patterns(extra):
    assert extra["custom_error::custom"].status is Status.PASSED


def test_a_missing_tool_is_reported(extra):
    assert extra["typo::tool schema matches OpenAPI"].findings[0].code == "unknown_tool"
    assert extra["typo::typo"].status is Status.FAILED
