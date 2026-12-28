from mcp_parity.config import Identity, load_config
from mcp_parity.redact import REDACTED, Redactor, safe_url
from tests.conftest import CONTRACT


def redactor():
    config = load_config(CONTRACT, environ={})
    config.identities["key"] = Identity(
        headers={"X-Api-Key": "key-123456", "X-Tenant": "acme-tenant"}
    )
    return Redactor(config)


def test_configured_credentials_are_removed_wherever_they_appear():
    value = {"echo": ["token demo-acme-admin", "key-123456"], "demo-acme-admin": 1}
    text = str(redactor().scrub(value))
    assert "demo-acme-admin" not in text
    assert "key-123456" not in text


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


def test_ordinary_values_are_kept():
    value = {"tenant": "acme-tenant", "token_count": 3, "keyboard": "x", "total": 7499}
    assert redactor().scrub(value) == value


def test_urls_lose_user_info_and_query():
    assert safe_url("https://user:pw@host:1/mcp?api_key=1") == "https://host:1/mcp"
