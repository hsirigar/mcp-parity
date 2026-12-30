"""`toolparity init`: which endpoint belongs to which tool, and what ends up in the contract."""

import pytest
from click.testing import CliRunner
from mcp_types import Tool

from toolparity.cli import main
from toolparity.config import load_config
from toolparity.draft import _write, match

TOKEN = "demo-acme-admin"


def tool(name, *arguments, required=()):
    properties = {argument: {} for argument in arguments}
    schema = {"type": "object", "properties": properties, "required": list(required)}
    return Tool(name=name, input_schema=schema)


def api(*operations):
    """Each operation is an address such as `GET /orders/{id}?limit`, its body fields and its id."""
    paths = {}
    for address, fields, identifier in operations:
        method, _, rest = address.partition(" ")
        path, _, query = rest.partition("?")
        names = [part[1:-1] for part in path.split("/") if part.startswith("{")]
        operation = {
            "parameters": [{"name": n, "in": "path", "required": True} for n in names]
            + [{"name": n, "in": "query"} for n in query.split("&") if n]
        }
        if identifier:
            operation["operationId"] = identifier
        if fields is not None:
            schema = {"type": "object", "properties": {name: {} for name in fields}}
            operation["requestBody"] = {"content": {"application/json": {"schema": schema}}}
        paths.setdefault(path, {})[method.lower()] = operation
    return {"openapi": "3.1.0", "paths": paths}


ORDERS = api(
    ("GET /v1/orders?limit", None, None),
    ("GET /v1/orders/{order_id}", None, None),
    ("POST /v1/orders?dry_run", ["sku", "units"], None),
    ("PATCH /v1/orders/{order_id}", ["units"], None),
    ("DELETE /v1/orders/{order_id}", None, None),
    ("GET /v1/customers/{customer_id}/orders", None, None),
    ("GET /v1/companies/{id}", None, None),
)


@pytest.mark.parametrize(
    ("described", "endpoint"),
    [
        (tool("get_order", "order_id"), {"method": "GET", "path": "/v1/orders/{order_id}"}),
        (tool("list_orders", "limit"), {"method": "GET", "path": "/v1/orders"}),
        (tool("listOrders"), {"method": "GET", "path": "/v1/orders"}),
        (tool("remove-order", "order_id"), {"method": "DELETE", "path": "/v1/orders/{order_id}"}),
        (
            tool("list_customer_orders", "customerId"),
            {"method": "GET", "path": "/v1/customers/{customer_id}/orders"}
            | {"arg_names": {"customerId": "customer_id"}},
        ),
        (
            tool("get_company", "company_id"),
            {"method": "GET", "path": "/v1/companies/{id}", "arg_names": {"company_id": "id"}},
        ),
        (
            tool("create_order", "sku", "units", "dry_run"),
            {"method": "POST", "path": "/v1/orders", "query_args": ["dry_run"]},
        ),
        (
            tool("create_order", "order"),
            {"method": "POST", "path": "/v1/orders", "body_arg": "order"},
        ),
        (
            tool("update_order", "id", "units"),
            {"method": "PATCH", "path": "/v1/orders/{order_id}", "arg_names": {"id": "order_id"}},
        ),
    ],
)
def test_a_tool_is_paired_with_the_endpoint_that_its_name_and_arguments_fit(described, endpoint):
    pairs, unmatched = match(ORDERS, [described])
    assert unmatched == {}
    assert pairs[0].endpoint.model_dump(exclude_unset=True) == endpoint
    assert pairs[0].guessed


def test_the_same_name_is_not_a_guess_even_if_the_arguments_differ():
    openapi = api(
        ("GET /a/{x}", None, "fetch_thing_a__x__get"),  # Written by FastAPI
        ("GET /b", None, "Things_ListThings"),
    )
    pairs, _ = match(openapi, [tool("fetch_thing"), tool("things_list_things", "extra")])
    assert [(str(p.operation), p.guessed) for p in pairs] == [
        ("GET /a/{x}", False),
        ("GET /b", False),
    ]


def test_an_unclear_pair_is_left_to_the_user():
    openapi = api(
        ("PUT /orders/{id}", ["units"], None),
        ("PATCH /orders/{id}", ["units"], None),
        ("GET /orders/{id}", None, None),
    )
    tools = [tool("update_order", "id", "units"), tool("get_order"), tool("send_mail", "to")]
    pairs, unmatched = match(openapi, tools)
    assert pairs == []
    assert unmatched == {
        "update_order": ["PUT /orders/{id}", "PATCH /orders/{id}"],
        "get_order": [],  # It has no argument for the path.
        "send_mail": [],
    }


def test_names_from_a_server_cannot_read_variables_or_add_settings(tmp_path):
    openapi = api(("GET /a/${HOME}", None, "a"), ("GET /b", None, "b"), ("GET /c", None, "c\nx: 1"))
    pairs, unmatched = match(
        openapi, [tool("a"), tool("b", "${HOME}", "# x", required=["${HOME}", "# x"])]
    )
    assert [pair.tool.name for pair in pairs] == ["b"]
    target = {"base_url": "http://a", "mcp_url": "/mcp", "openapi_url": "/o"}
    head = {"version": 1, "name": "x: # y", "target": target}
    text = _write(head, pairs, unmatched)
    assert "$" not in text and "'# x': FILL_IN" in text
    path = tmp_path / "parity.yaml"
    path.write_text(text)
    assert load_config(path).name == "x: # y"


def init(path, url, *args, **env):
    command = ["init", "--base-url", url, "-o", str(path), *args]
    return CliRunner().invoke(main, command, env=env)


def test_a_draft_runs_and_does_not_contain_the_token(broken_url, fixed_url, tmp_path):
    for name, url, code in (("broken", broken_url, 1), ("fixed", fixed_url, 0)):
        path = tmp_path / f"{name}.yaml"
        result = init(path, url, "--token-env", "MY_TOKEN", MY_TOKEN=TOKEN)
        assert result.exit_code == 0, result.output
        assert "Matched 4 of 4 tools" in result.output
        assert TOKEN not in path.read_text() + result.output
        config = load_config(path, environ={"MY_TOKEN": TOKEN})
        assert config.identities["me"].bearer_token == TOKEN
        assert {str(mapping.rest) for mapping in config.mappings} == {
            "GET /orders/{order_id}",
            "GET /orders/{order_id}/status",
            "GET /customers/{customer_id}/orders",
            "GET /inventory/{sku}",
        }
        # The fixed demo declares that its tools are read-only.
        assert all(m.read_only for m in config.mappings) is (name == "fixed")
        checked = CliRunner().invoke(main, ["check", "-c", str(path)], env={"MY_TOKEN": TOKEN})
        assert checked.exit_code == code, checked.output
    assert "The tool accepts 'principal'" not in checked.output


def test_a_read_without_arguments_is_compared_and_other_tools_are_listed(
    sdk_url, extra_url, tmp_path
):
    path = tmp_path / "sdk.yaml"
    assert init(path, sdk_url).exit_code == 0
    cases = {mapping.name: mapping.cases for mapping in load_config(path).mappings}
    assert [case.name for case in cases["list_tags"]] == ["same answer"]
    assert cases["get_order"] == []

    path = tmp_path / "extra.yaml"
    result = init(path, extra_url, "--mcp-url", "/assistant")
    assert "write  no endpoint found" in result.output
    assert "\n#   write\n" in path.read_text()
    # Nothing that could change data is called.
    assert not any(m.cases or m.read_only for m in load_config(path).mappings if "delete" in m.name)


def test_commented_cases_are_valid_once_they_are_filled_in(sdk_url, tmp_path):
    path = tmp_path / "parity.yaml"
    init(path, sdk_url)
    head, _, mappings = path.read_text().partition("mappings:")
    text = head + "mappings:" + mappings.replace("    # ", "    ")
    path.write_text(text.replace("outcome: FILL_IN", "outcome: success").replace("FILL_IN", "1"))
    assert all(mapping.cases for mapping in load_config(path).mappings)


def test_an_existing_contract_is_only_replaced_on_request(sdk_url, tmp_path):
    path = tmp_path / "parity.yaml"
    path.write_text("mine")
    result = init(path, sdk_url)
    assert result.exit_code == 2 and "already exists" in result.output
    assert path.read_text() == "mine"
    assert init(path, sdk_url, "--force").exit_code == 0
    assert load_config(path)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--token-env", "not-a-name-but-a-token"], "needs the name of an environment variable"),
        (["--token-env", "TOOLPARITY_NOT_SET"], "is not set"),
        (["--mcp-url", "/mcp?api_key=not-a-name-but-a-token"], "must not contain credentials"),
        (["--openapi-url", "https://u:not-a-name-but-a-token@x/o"], "must not contain credentials"),
    ],
)
def test_credentials_are_not_written_or_repeated(args, message, tmp_path):
    path = tmp_path / "parity.yaml"
    result = init(path, "http://127.0.0.1:1", *args)
    assert result.exit_code == 2 and message in " ".join(result.output.split())
    assert "not-a-name-but-a-token" not in result.output
    assert not path.exists()


def test_an_application_that_does_not_answer_leaves_no_file(tmp_path):
    path = tmp_path / "parity.yaml"
    assert init(path, "http://127.0.0.1:1").exit_code == 3
    assert not path.exists()
