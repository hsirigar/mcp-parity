import json

import pytest
import yaml

from tests.conftest import CONTRACT
from toolparity.config import Case, Identity, load_config
from toolparity.errors import ConfigError
from toolparity.rest_client import build_request


def write(tmp_path, *, case=None, **top):
    config = {
        "version": 1,
        "name": "t",
        "target": {"base_url": "http://localhost:1"},
        "mappings": [
            {
                "name": "m",
                "rest": {"path": "/orders/{id}"},
                "mcp": {"tool": "t"},
                "cases": [{"name": "c", "args": {"id": 1}} | (case or {})],
            }
        ],
    } | top
    path = tmp_path / "parity.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


def test_the_example_contract_is_valid():
    config = load_config(CONTRACT, environ={})
    assert config.target.resolved_mcp_url == "http://127.0.0.1:8002/mcp"
    assert config.recording == CONTRACT.parent / "recordings/demo-orders.json"


def test_implicit_anonymous_identity_sends_no_credentials(tmp_path):
    config = load_config(write(tmp_path))
    caller = config.identity(config.mappings[0].cases[0].identity)
    assert caller.for_rest() == caller.for_mcp() == {}
    for credentials in (
        {"bearer_token": "synthetic-value"},
        {"headers": {"X-Api-Key": "synthetic-value"}},
        {"rest_headers": {"Authorization": "synthetic-value"}},
        {"mcp_headers": {"Cookie": "synthetic-value"}},
    ):
        path = write(tmp_path, identities={"anonymous": credentials})
        with pytest.raises(ConfigError, match="'anonymous' is reserved") as error:
            load_config(path)
        assert "synthetic-value" not in str(error.value)


@pytest.mark.parametrize("dimension", ["authentication", "authorization", "tenant_isolation"])
def test_security_cases_must_state_the_correct_decision(tmp_path, dimension):
    for expect in (None, {}, {"body": {"id": 1}}, {"must_not_contain": ["globex"]}):
        case = {"dimension": dimension} | ({} if expect is None else {"expect": expect})
        with pytest.raises(ConfigError, match=r"'c' is a case about .*agree on the wrong decision"):
            load_config(write(tmp_path, case=case))
        stated = case | {"expect": (expect or {}) | {"outcome": "success"}}
        assert load_config(write(tmp_path, case=stated)).mappings[0].cases[0].expect.outcome


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"case": {"as": "nobody"}}, "undefined identities"),
        ({"case": {"args": {}}}, "no argument for path parameter"),
        ({"case": {"expcet": {}}}, "Extra inputs"),
        ({"case": {"expect": {"outcome": "nope"}}}, "Input should be"),
        ({"case": {"expect": {"outcome": "transport_error"}}}, "cannot be an expected outcome"),
        ({"case": {"dimension": "schema"}}, "generated, not written"),
        ({"target": {"base_url": "localhost"}}, "absolute http"),
        ({"error_patterns": [{"pattern": "(", "outcome": "forbidden"}]}, "invalid regular"),
        ({"error_patterns": [{"pattern": ".*", "outcome": "success"}]}, "MCP error pattern"),
        ({"mappings": []}, "at least 1 item"),
        ({"case": {"args": {"id": 1, "x": float("nan")}}}, "must be JSON values"),
    ],
)
def test_mistakes_are_reported(tmp_path, changes, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, **changes))


def test_environment_variables(tmp_path):
    path = write(tmp_path, identities={"a": {"bearer_token": "${TOKEN}"}})
    assert load_config(path, environ={"TOKEN": "s"}).identities["a"].bearer_token == "s"
    with pytest.raises(ConfigError, match="TOKEN is not set"):
        load_config(path, environ={})


def test_unquoted_dates_stay_text(tmp_path):
    path = write(tmp_path)
    path.write_text(path.read_text().replace("id: 1", "id: 1\n      day: 2026-01-01"))
    text = path.read_text()
    assert "day: 2026-01-01" in text
    assert load_config(path).mappings[0].cases[0].args == {"id": 1, "day": "2026-01-01"}


def test_duplicate_names_and_inconsistent_schema_settings(tmp_path):
    mapping = {"name": "orders", "rest": {"path": "/orders"}, "mcp": {"tool": "orders"}}
    with pytest.raises(ConfigError, match="duplicate mapping names"):
        load_config(write(tmp_path, mappings=[mapping, mapping]))
    duplicate = mapping | {"cases": [{"name": "read"}, {"name": "read"}]}
    with pytest.raises(ConfigError, match="duplicate case names"):
        load_config(write(tmp_path, mappings=[duplicate]))
    conflict = mapping | {"check_schema": False, "require_output_schema": True}
    with pytest.raises(ConfigError, match="require_output_schema"):
        load_config(write(tmp_path, mappings=[conflict]))


def test_arguments_can_differ_per_interface(tmp_path):
    case = {"args": {"soft": True}, "rest_args": {"id": 1}, "mcp_args": {"id": 2}}
    parsed = load_config(write(tmp_path, case=case)).mappings[0].cases[0]
    assert parsed.for_rest == {"soft": True, "id": 1}
    assert parsed.for_mcp == {"soft": True, "id": 2}


def test_errors_do_not_reveal_credentials(tmp_path):
    path = write(tmp_path, identities={"a": {"bearer_tokn": "super-secret-value"}})
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert "super-secret-value" not in str(caught.value)
    assert "super-secret-value" not in repr(
        load_config(write(tmp_path, identities={"a": {"bearer_token": "super-secret-value"}}))
    )


@pytest.mark.parametrize(
    ("identity", "message"),
    [
        ('{bearer_token: "sk-SECRET-123" x}', "line 4: expected ',' or '}', but got '<scalar>'"),
        ("{bearer_token: *sk-SECRET-123}", "line 4: found undefined alias (hidden)"),
        ("{bearer_token: !sk-SECRET-123 x}", "constructor for the tag (hidden)"),
        ("{bearer_token: !!int sk-SECRET-123}", "a value or character that cannot be read"),
        ("{bearer_token: @sk-SECRET-123}", "line 4: found character '@' that cannot start"),
        ('{bearer_token: "sk-SECRET-123}', "line 5: found unexpected end of stream"),
        ("{bearer_token: sk-SECRET-123\0}", "a value or character that cannot be read"),
        # A forgotten colon makes the token part of a name.
        ("{bearer_token sk-SECRET-123}", "expected one of: bearer_token, headers"),
        ("{headers: {X-Key sk-SECRET-123}}", "identities.a.headers.(hidden): Input should be"),
    ],
)
def test_broken_yaml_is_explained_without_quoting_it(tmp_path, identity, message):
    path = tmp_path / "parity.yaml"
    path.write_text(f"version: 1\nname: t\nidentities:\n  a: {identity}\n")
    with pytest.raises(ConfigError) as caught:
        load_config(path)
    assert message in str(caught.value)
    # The cause would be part of a traceback.
    assert "SECRET" not in f"{caught.value}{caught.value.__cause__}"


def test_mapping_normalization_extends_the_global_settings(tmp_path):
    path = write(tmp_path, normalize={"ignore_fields": ["a"], "ignore_order": True})
    config = load_config(path)
    config.mappings[0].normalize.ignore_fields = ["b"]
    merged = config.normalize_for(config.mappings[0])
    assert merged.ignore_fields == ["a", "b"]
    assert merged.ignore_order is True


@pytest.mark.parametrize(
    "address",
    [
        "http://user:SECRET/1@host/mcp",
        "http://user:SECRET@[host/mcp",
        "http://user:SECRET\u2100@host/mcp",
        "http://user:SECRET@/mcp",
    ],
)
def test_an_invalid_address_is_not_quoted(tmp_path, address):
    for name in ("base_url", "mcp_url", "openapi_url"):
        target = {"base_url": "http://host"} | {name: address}
        path = tmp_path / "parity.yaml"
        mapping = {"name": "m", "rest": {"path": "/a"}, "mcp": {"tool": "t"}}
        config = {"version": 1, "name": "t", "target": target, "mappings": [mapping]}
        path.write_text(json.dumps(config))
        with pytest.raises(ConfigError, match="percent-encoded") as caught:
            load_config(path)
        assert "SECRET" not in str(caught.value)


def test_a_header_is_sent_once_whatever_its_case():
    identity = Identity(
        bearer_token="alice",
        headers={"authorization": "Bearer bob", "X-Tenant": "acme"},
        rest_headers={"AUTHORIZATION": "Bearer carol", "x-tenant": "globex"},
    )
    assert identity.for_rest() == {"AUTHORIZATION": "Bearer carol", "x-tenant": "globex"}
    assert identity.for_mcp() == {"authorization": "Bearer bob", "X-Tenant": "acme"}
    assert Identity(bearer_token="alice").for_mcp() == {"Authorization": "Bearer alice"}


@pytest.mark.parametrize("where", ["headers", "rest_headers", "mcp_headers"])
def test_one_header_with_two_values_is_an_error(tmp_path, where):
    headers = {"X-Key sk-SECRET-1": "a", "x-key sk-secret-1": "b"}
    with pytest.raises(ConfigError, match="a header is set twice") as caught:
        load_config(write(tmp_path, identities={"a": {where: headers}}))
    assert "secret" not in str(caught.value).lower()


@pytest.mark.parametrize(
    ("repeated", "message"),
    [
        # PyYAML keeps the last value, so the first one would silently not apply.
        ("must_not_contain: [globex]\n          must_not_contain: []", "line 13: "),
        ("outcome: not_found\n          'outcome': success", "line 13: "),
        # A key can be a credential if its colon is missing or in the wrong place.
        ("body: {sk-SECRET-123: 1, sk-SECRET-123: 2}", "line 12: "),
    ],
)
def test_a_key_that_is_written_twice_is_an_error(tmp_path, repeated, message):
    path = tmp_path / "parity.yaml"
    path.write_text(CASE.format(repeated))
    with pytest.raises(ConfigError) as caught:
        load_config(path, environ={})
    assert str(caught.value).endswith(f"{message}this key is already used in line 12")
    assert "SECRET" not in str(caught.value)


def test_a_mapping_can_still_override_what_it_merges(tmp_path):
    path = tmp_path / "parity.yaml"
    # The inner anchor is merged before PyYAML reads the mapping that defines it.
    expect = "body: {a: &a {x: 1, y: 1}, b: {c: &b {<<: *a, x: 2}}, d: {<<: *b, y: 3}}"
    path.write_text(CASE.format(expect))
    body = load_config(path, environ={}).mappings[0].cases[0].expect.body
    assert body == {"a": {"x": 1, "y": 1}, "b": {"c": {"x": 2, "y": 1}}, "d": {"x": 2, "y": 3}}


CASE = """version: 1
name: t
target: {{base_url: "http://localhost:1"}}
mappings:
  - name: m
    rest: {{path: /a}}
    mcp: {{tool: t}}
    cases:
      - name: c
        args: {{}}
        expect:
          {}
"""


def test_an_argument_cannot_lead_to_another_endpoint(tmp_path):
    def load(path, value):
        mapping = {
            "name": "m",
            "rest": {"path": path, "arg_names": {"key": "id"}},
            "mcp": {"tool": "t"},
            "cases": [{"name": "c", "args": {"key": 1}, "rest_args": {"key": value}}],
        }
        return load_config(write(tmp_path, mappings=[mapping]))

    for path, value in (("/a/{id}", ".."), ("/a/{id}/b", "."), ("/a/.{id}", "."), ("/a/.{id}", "")):
        with pytest.raises(ConfigError, match=r"case 'c' puts '\.' or '\.\.' into"):
            load(path, value)
    # These are sent as they are, because the slash is encoded.
    for path, value in (("/a/{id}", "../b"), ("/a/{id}", "..."), ("/a/{id}.json", "..")):
        assert load(path, value)


@pytest.mark.parametrize(
    ("rest", "args", "clash"),
    [
        ({"path": "/a/{id}"}, {"key": 999, "id": 9}, True),
        ({"path": "/a"}, {"key": 999, "id": 9}, True),
        ({"path": "/a", "method": "POST"}, {"key": 999, "id": 9}, True),
        ({"path": "/a", "method": "POST", "query_args": ["key", "id"]}, {"key": 1, "id": 1}, True),
        # Nothing is lost here: one is in the query and one in the body, or one is not sent.
        ({"path": "/a", "method": "POST", "query_args": ["key"]}, {"key": 999, "id": 9}, False),
        ({"path": "/a"}, {"key": None, "id": 9}, False),
        ({"path": "/a", "arg_names": {"key": "id", "id": "key"}}, {"key": 999, "id": 9}, False),
    ],
)
def test_two_arguments_cannot_have_the_same_rest_name(tmp_path, rest, args, clash):
    mapping = {
        "name": "m",
        "rest": {"arg_names": {"key": "id"}} | rest,
        "mcp": {"tool": "t"},
        "cases": [{"name": "c", "args": args}],
    }
    path = write(tmp_path, mappings=[mapping])
    if clash:
        with pytest.raises(ConfigError, match=r"'c' has more than one argument .*\['id'\]"):
            load_config(path)
    else:
        loaded = load_config(path).mappings[0]
        path, query, body = build_request(loaded.rest, loaded.cases[0].for_rest)
        sent = [*query.values(), *(body or {}).values()]
        assert sorted(sent) == sorted(value for value in args.values() if value is not None)


@pytest.mark.parametrize(
    "identity",
    [
        "{bearer_token: tökén-1234}",
        "{headers: {X-Key: tökén-1234}}",
        "{mcp_headers: {X-Käy: abc}}",
    ],
)
def test_a_header_that_cannot_be_sent_is_refused_without_showing_it(tmp_path, identity):
    path = tmp_path / "parity.yaml"
    path.write_text(
        "version: 1\nname: t\ntarget: {base_url: http://a}\nmappings: "
        "[{name: m, rest: {path: /}, mcp: {tool: t}}]\n"
        f"identities: {{a: {identity}}}\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="HTTP cannot send in a header") as refused:
        load_config(path)
    assert "1234" not in str(refused.value) and "X-K" not in str(refused.value)


def test_an_argument_that_cannot_be_sent_is_refused():
    with pytest.raises(ValueError, match="arguments must be JSON values"):
        Case.model_validate({"name": "c", "args": {"text": "\ud800"}})
