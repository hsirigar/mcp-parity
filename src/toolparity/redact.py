"""Remove credentials from anything that is displayed or written to disk."""

import re
from typing import Any, TypeVar
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

from pydantic import BaseModel

from toolparity.compare import without_indexes
from toolparity.config import ParityConfig
from toolparity.models import CheckResult, Finding

Model = TypeVar("Model", bound=BaseModel)
REDACTED = "[REDACTED]"
_SENSITIVE_KEY = re.compile(
    r"^(proxy[-_]?)?authorization$|^(set[-_]?)?cookies?$|passw(or)?ds?$|passphrases?$|secrets?$"
    r"|credentials?$|(^|[-_])tokens?$|(access|refresh|id|auth|api|bearer|session)tokens?$"
    r"|(api|private|access|secret|signing|encryption)[-_]?keys?$|session[-_]?ids?$",
    re.IGNORECASE,
)
# A number in a field such as `tokens` or `secrets` says how many there are.
_SEVERAL = re.compile(r"(cookie|passw(or)?d|passphrase|secret|token|key|id)s$", re.IGNORECASE)
_CREDENTIAL_TEXT = re.compile(
    r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"  # Authorization header values
    r"|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"  # JSON Web Tokens
    r"|(?<=://)[^\s/?#@]+(?=@)"  # The user name and password of a URL
    # Keys of well-known services: OpenAI and others, Stripe, AWS, GitHub, GitLab, Slack, Google.
    r"|\bsk-(?=[\w-]*\d)[\w-]{16,}|\b[sr]k_(live|test)_\w{10,}|\b(AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\bgh[opsur]_\w{36,}|\bgithub_pat_\w{22,}|\bglpat-[\w-]{20,}|\bxox[a-z]-[\w-]{10,}"
    r"|\bAIza[\w-]{35}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)"
)
_LINK = re.compile(r"https?://[^\s'\"<>]+")
# Standard headers that describe a request. Any other configured header may be a credential.
_ORDINARY_HEADERS = {
    *("accept", "accept-encoding", "accept-language", "cache-control", "content-type"),
    *("host", "mcp-protocol-version", "origin", "referer", "user-agent"),
}
# Fields of a result that ToolParity or the configuration fills in. They are kept, because a header
# can have a value such as "contract", which is also a kind of check. Any other field is searched.
_OWN_FIELDS = {
    *("id", "mapping", "name", "kind", "dimension", "status", "tool", "identity"),
    *("outcome", "code", "expected_label", "actual_label", "hint"),
}
# Replacing very short values would corrupt unrelated text.
_MIN_SECRET_LENGTH = 6


class Redactor:
    def __init__(self, config: ParityConfig) -> None:
        secrets: set[str] = set()
        for identity in config.identities.values():
            if identity.bearer_token:
                secrets.add(identity.bearer_token.strip())
            public = _ORDINARY_HEADERS | {name.lower() for name in identity.public_headers}
            sent = [*identity.for_rest().items(), *identity.for_mcp().items()]
            # A header that another one replaces is not sent, but is still a credential.
            for name, value in [*sent, *identity.headers.items()]:
                if name.lower() in public:
                    continue
                # The whole value, and the credential after a scheme such as "Bearer".
                secrets.update({value.strip(), value.strip().rpartition(" ")[2]})
                if name.lower() == "cookie":
                    secrets.update(part.partition("=")[2].strip() for part in value.split(";"))
        target = config.target
        addresses = (target.base_url, target.resolved_mcp_url, target.resolved_openapi_url)
        for address in addresses:
            password = urlsplit(address).password or ""
            secrets.update({password, unquote(password)})
            for name, value in parse_qsl(urlsplit(address).query):
                if _SENSITIVE_KEY.search(name):
                    secrets.add(value)
        self._fields = {name.casefold() for name in config.redact_fields}
        self._addresses = {safe_url(address) for address in addresses if urlsplit(address).query}
        # Longest first, so a secret containing another one is replaced whole.
        self._secrets = sorted(
            (secret for secret in secrets if len(secret) >= _MIN_SECRET_LENGTH),
            key=len,
            reverse=True,
        )

    def scrub_result(self, result: CheckResult) -> CheckResult:
        clean = self._model(result)
        if result.expected:
            # The outcomes are names of ToolParity as well, but not in a field of their own.
            expected = {key: self.scrub(value) for key, value in result.expected.items()}
            clean.expected = expected | {"outcome": result.expected["outcome"]}
        return clean

    def _model(self, model: Model) -> Model:
        changes = {name: self.scrub(value) for name, value in model if name not in _OWN_FIELDS}
        return model.model_copy(update=changes)

    def _finding(self, finding: Finding) -> Finding:
        """The two values stand alone here. Only the path tells which field they come from."""
        clean = self._model(finding)
        # A response may itself be an array, as in $[0].password.
        path = without_indexes(finding.path or "")
        if path.startswith("$."):  # Other paths describe schemas.
            name = path.rpartition(".")[2]
            listed = str(finding.path).endswith("]")
            clean.expected = self._field(name, finding.expected, listed)
            clean.actual = self._field(name, finding.actual, listed)
        return clean

    def _field(self, name: Any, value: Any, listed: bool = False) -> Any:
        """The value of a field. If the name is that of a credential, so is each value in a list."""
        if isinstance(name, str) and self._is_sensitive(name):
            if isinstance(value, list):
                return [self._field(name, item, listed=True) for item in value]
            is_number = isinstance(value, int | float)
            if is_number and not listed and name.casefold() not in self._fields:
                return value if _SEVERAL.search(name) else REDACTED
            if is_number or isinstance(value, str):
                return REDACTED
        return self.scrub(value)

    def _is_sensitive(self, name: str) -> bool:
        return name.casefold() in self._fields or _SENSITIVE_KEY.search(name) is not None

    def scrub(self, value: Any) -> Any:
        if isinstance(value, Finding):
            return self._finding(value)
        if isinstance(value, BaseModel):
            return self._model(value)
        if isinstance(value, dict):
            return {
                self._text(key) if isinstance(key, str) else key: self._field(key, item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.scrub(item) for item in value]
        return self._text(value) if isinstance(value, str) else value

    def _text(self, text: str) -> str:
        if self._addresses:
            text = _LINK.sub(self._link, text)
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
        return _CREDENTIAL_TEXT.sub(REDACTED, text)

    def _link(self, match: re.Match[str]) -> str:
        """Shorten a configured address that has a query. Links in responses stay as they are."""
        shortened = safe_url(match[0])
        return shortened if shortened in self._addresses else match[0]


def safe_url(url: str) -> str:
    """Drop user info and the query string, where credentials are sometimes placed."""
    try:
        parts = urlsplit(url)
        _ = parts.port  # Not a number if a password contains a slash, for example.
    except ValueError:
        return "(an address that is not valid)"
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def same_origin(one: str, other: str) -> bool:
    def origin(url: str) -> tuple[str, str | None, int | None]:
        parts = urlsplit(url)
        return parts.scheme, parts.hostname, parts.port or {"http": 80, "https": 443}[parts.scheme]

    return origin(one) == origin(other)
