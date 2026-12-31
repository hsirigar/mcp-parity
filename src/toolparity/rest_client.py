"""Real REST requests over HTTP."""

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx2

from toolparity.config import RestEndpoint, as_text, parse_yaml
from toolparity.errors import TargetError
from toolparity.redact import safe_url, same_origin

# httpx2 uses json=None to mean no body. An explicit JSON null needs its own encoding.
_JSON_NULL = object()


@dataclass(frozen=True)
class RestReply:
    status: int | None
    text: str = ""
    error: str | None = None


class RestClient:
    """Each request has one time limit. Those of httpx2 start again with every part of an answer."""

    def __init__(self, base_url: str, timeout: float) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    def _client(self) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(timeout=self._timeout)

    async def call(
        self,
        endpoint: RestEndpoint,
        args: dict[str, Any],
        headers: dict[str, str],
        body_required: bool = False,
    ) -> RestReply:
        path, query, body = build_request(endpoint, args, body_required)
        content = None
        if body is _JSON_NULL:
            content, body = b"null", None
            if not any(name.lower() == "content-type" for name in headers):
                headers = {**headers, "Content-Type": "application/json"}
        try:
            async with asyncio.timeout(self._timeout), self._client() as client:
                response = await client.request(
                    endpoint.method,
                    self._base_url + path,
                    params=query or None,
                    content=content,
                    json=body,
                    headers=headers,
                )
        except (TimeoutError, httpx2.TimeoutException):
            return RestReply(None, error=f"no answer within {self._timeout:g}s")
        except httpx2.InvalidURL:  # Its message can quote a part of the address.
            return RestReply(None, error="the address is not valid")
        except httpx2.HTTPError as exc:
            return RestReply(None, error=f"{type(exc).__name__}: {exc}")
        return RestReply(response.status_code, response.text)

    async def fetch_openapi(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        # The messages of httpx2 contain the whole address, which can hold credentials.
        problem = f"cannot read the OpenAPI document at {safe_url(url)}"
        # The document can be somewhere else, such as on GitHub, where credentials must not go.
        elsewhere = not same_origin(url, self._base_url)
        try:
            async with asyncio.timeout(self._timeout), self._client() as client:
                response = await client.get(url, headers={} if elsewhere else headers)
        except (TimeoutError, httpx2.TimeoutException):
            raise TargetError(f"{problem}: no answer within {self._timeout:g}s") from None
        except httpx2.InvalidURL:
            raise TargetError(f"{problem}: the address is not valid") from None
        except httpx2.HTTPError as exc:
            raise TargetError(f"{problem}: {type(exc).__name__}: {exc}") from None
        if not response.is_success:
            problem += f": HTTP {response.status_code}"
            if elsewhere and headers and response.status_code in (401, 403):
                problem += ". Credentials are sent only to the scheme, host and port of 'base_url'."
            raise TargetError(problem)
        try:
            document = _read_document(response)
        except RecursionError:
            raise TargetError(f"{problem}: it is nested too deeply") from None
        except ValueError:
            raise TargetError(f"{problem}: it is neither JSON nor YAML") from None
        if not isinstance(document, dict) or not isinstance(document.get("paths"), dict):
            raise TargetError(f"{problem}: it has no 'paths'")
        return document


def _read_document(response: httpx2.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return _with_text_keys(parse_yaml(response.text))


def _with_text_keys(value: Any) -> Any:
    """In YAML, a status code without quotes is a number."""
    if isinstance(value, dict):
        return {str(key): _with_text_keys(item) for key, item in value.items()}
    return [_with_text_keys(item) for item in value] if isinstance(value, list) else value


def build_request(
    endpoint: RestEndpoint, args: dict[str, Any], body_required: bool = False
) -> tuple[str, dict[str, Any], Any]:
    """Split one set of arguments into a path, a query string, and a JSON body."""
    path = endpoint.fill_path(args)
    query: dict[str, Any] = {}
    fields: dict[str, Any] = {}
    body: Any = None
    for _, part, name, value in endpoint.place(args):
        if part == "body":
            body = _JSON_NULL if value is None else value
        elif part == "field":
            fields[name] = value
        elif part == "query":
            # A list becomes one parameter per item.
            items = isinstance(value, list)
            query[name] = [_query_value(i) for i in value] if items else _query_value(value)
    if not endpoint.body_arg and (fields or (endpoint.has_body and body_required)):
        # A required body whose fields are all optional still has to be an object. An optional one
        # must stay away: an empty object can lack fields that are required once there is a body.
        body = fields
    return path, query, body


def _query_value(value: Any) -> Any:
    """httpx2 writes simple values correctly, but everything else as Python text."""
    return as_text(value) if isinstance(value, dict | list) else value
