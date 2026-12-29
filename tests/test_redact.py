import pytest

from tests.conftest import CONTRACT
from toolparity.config import Identity, ParityConfig, load_config
from toolparity.models import (
    CheckResult,
    Dimension,
    Finding,
    Kind,
    Observation,
    Outcome,
    Status,
)
from toolparity.redact import REDACTED, Redactor, safe_url


def redactor():
    config = load_config(CONTRACT, environ={})
    config.identities["key"] = Identity(
        headers={"X-Api-Key": "key-123456", "X-Tenant": "acme-tenant"},
        public_headers=["x-tenant"],
    )
    return Redactor(config)


def test_configured_credentials_are_removed_wherever_they_appear():
    value = {"echo": ["token demo-acme-admin", "key-123456"], "demo-acme-admin": 1}
    text = str(redactor().scrub(value))
    assert "demo-acme-admin" not in text
    assert "key-123456" not in text


@pytest.mark.parametrize(
    ("header", "value", "echoed"),
    [
        ("X-Auth", "super-secret-1", "super-secret-1"),
        ("Ocp-Apim-Subscription-Key", "super-secret-1", "super-secret-1"),
        ("X-Signature", "v1 super-secret-1", "super-secret-1"),
        ("Cookie", "theme=dark; session=super-secret-1; x=1", "super-secret-1"),
        ("X-Auth", "super-secret-1\n", "b'super-secret-1\\n'"),
    ],
)
def test_every_configured_header_is_a_credential_unless_declared_public(header, value, echoed):
    config = load_config(CONTRACT, environ={})
    config.identities["key"] = Identity(headers={header: value, "Accept": "application/json"})
    redactor = Redactor(config)
    assert "super-secret-1" not in redactor.scrub(echoed)
    assert redactor.scrub("application/json") == "application/json"
    config.identities["key"].public_headers = [header]
    assert "super-secret-1" in Redactor(config).scrub(echoed)


def test_an_interface_specific_header_does_not_hide_the_other_one():
    config = load_config(CONTRACT, environ={})
    config.identities["key"] = Identity(
        rest_headers={"X-Auth": "rest-secret"}, mcp_headers={"X-Auth": "mcp-secret"}
    )
    assert Redactor(config).scrub(["rest-secret", "mcp-secret"]) == [REDACTED, REDACTED]


def test_a_header_that_is_replaced_is_still_a_credential():
    config = load_config(CONTRACT, environ={})
    config.identities["key"] = Identity(
        bearer_token="secret-1",
        headers={"authorization": "Bearer secret-2"},
        rest_headers={"Authorization": "Bearer secret-3"},
        mcp_headers={"AUTHORIZATION": "Bearer secret-4"},
    )
    assert "secret" not in Redactor(config).scrub("secret-1 secret-2 secret-3 secret-4")


def test_unknown_credentials_are_recognised_by_field_name_or_format():
    value = {
        "access_token": "x",
        "Set-Cookie": "sid=1",
        "nested": {"password": 1234, "apiKey": "x"},
        "text": "Authorization: Bearer abcdefgh12345 eyJhbGciOi.eyJzdWIi.sig",
    }
    clean = redactor().scrub(value)
    assert clean["access_token"] == clean["Set-Cookie"] == REDACTED
    assert clean["nested"] == {"password": REDACTED, "apiKey": REDACTED}
    assert "abcdefgh12345" not in clean["text"]
    assert "eyJ" not in clean["text"]


def test_a_list_in_a_credential_field_is_hidden_like_a_single_value():
    value = {"api_key": ["one", 2, None], "password": [["one"], {"name": "x", "token": "one"}]}
    clean = redactor().scrub(value)
    assert clean["api_key"] == [REDACTED, REDACTED, None]
    # An object has names of its own, which say what is a credential.
    assert clean["password"] == [[REDACTED], {"name": "x", "token": REDACTED}]


@pytest.mark.parametrize(
    ("path", "hidden"),
    [
        ("$.api_key", True),
        ("$.rows[2].password", True),
        ("$.rows[2].api_key[0]", True),
        ("$.password.length", False),
        ("$.total", False),
        ("$", False),
        # What a schema says about a field is not its value.
        ("arguments.api_key", False),
        ("output.api_key", False),
    ],
)
def test_the_values_of_a_finding_are_recognised_by_its_path(path, hidden):
    for expected, actual in (("one", "two"), (1, 2), (True, False), (["one"], ["two"])):
        finding = Finding(code="x", message="m", path=path, expected=expected, actual=actual)
        clean = redactor().scrub(finding)
        kept = (expected, actual)
        if hidden:
            kept = ([REDACTED],) * 2 if isinstance(expected, list) else (REDACTED,) * 2
        assert (clean.expected, clean.actual, clean.path) == (*kept, path)
    # Whether there was a value is not a secret.
    assert redactor().scrub(Finding(code="x", message="m", path=path)).expected is None


def test_ordinary_values_are_kept():
    value = {"tenant": "acme-tenant", "token_count": 3, "keyboard": "x", "total": 7499}
    assert redactor().scrub(value) == value


def test_urls_lose_user_info_and_query():
    assert safe_url("https://user:pw@host:1/mcp?api_key=1") == "https://host:1/mcp"
    # Without percent-encoding, the password ends up in other parts of the address.
    assert "secret" not in safe_url("https://user:secret/1@host/mcp")


def test_credentials_in_an_address_are_removed_from_messages():
    target = {
        "base_url": "http://user:pass%2Fword@127.0.0.1:1",
        "mcp_url": "http://127.0.0.1:1/mcp?profile=long-profile&api_key=key-in-query",
    }
    config = ParityConfig.model_validate(
        {"version": 1, "name": "t", "target": target}
        | {"mappings": [{"name": "m", "rest": {"path": "/a"}, "mcp": {"tool": "t"}}]}
    )
    scrub = Redactor(config).scrub
    for text in (
        "for url 'http://user:pass%2Fword@127.0.0.1:1/a?b=1'",
        "password pass/word",
        f"for url '{target['mcp_url']}'",
        "the key is key-in-query",
        "see http://someone:else@other.example/x",
    ):
        cleaned = scrub(text)
        for secret in ("pass%2F", "pass/word", "key-in-query", "long-profile", "someone:else"):
            assert secret not in cleaned
    # Links of the application itself are data.
    link = "http://127.0.0.1:1/items?page=2"
    assert scrub(link) == link


def test_only_text_and_data_of_the_application_are_searched():
    config = load_config(CONTRACT, environ={})
    config.identities["key"] = Identity(headers={"X-Suite": "contract", "X-Key": "secret-1"})
    secret = "contract secret-1"
    seen = Observation(outcome=Outcome.SUCCESS, data={secret: [secret]}, message=secret, raw=secret)
    finding = Finding(code="x", message=secret, path=secret, expected=secret, actual=[secret])
    result = CheckResult(
        id="contract::a",
        mapping="contract",
        name="a",
        kind=Kind.CONTRACT,
        dimension=Dimension.RESPONSE,
        status=Status.FAILED,
        tool="contract",
        endpoint=f"GET /{secret}",
        args={"a": secret},
        rest_args={"a": secret},
        expected={"outcome": ["success"], "body": secret, "must_not_contain": [secret]},
        rest=seen,
        mcp=seen,
        recorded=seen,
        findings=[finding],
        notes=[secret],
    )
    clean = Redactor(config).scrub_result(result)
    own = ("id", "mapping", "name", "kind", "dimension", "status", "tool")
    assert all(getattr(clean, name) == getattr(result, name) for name in own)
    assert clean.expected["outcome"] == ["success"]
    # A new field must not be forgotten, so everything else is compared as a whole.
    rest = repr(clean.model_dump(exclude=set(own))) + clean.rest.raw
    assert "contract" not in rest
    assert "secret-1" not in rest
    assert "secret-1" in repr(result)


def test_list_values_under_a_sensitive_key_are_hidden():
    redactor = Redactor(load_config(CONTRACT, environ={}))
    assert "synthetic-value" not in str(redactor.scrub({"api_key": ["synthetic-value"]}))
