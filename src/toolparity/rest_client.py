"""Real REST requests over HTTP."""

import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx2

from toolparity.config import RestEndpoint, parse_yaml
from toolparity.errors import TargetError
from toolparity.redact import safe_url, same_origin


@dataclass(frozen=True)
class RestReply:
    status: int | None
    text: str = ""
    error: str | None = None


class RestClient:
    def __init__(self, base_url: str, timeout: float) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    async def call(
        self,
        endpoint: RestEndpoint,
        args: dict[str, Any],
        headers: dict[str, str],
        body_required: bool = False,
    ) -> RestReply:
        path, query, body = build_request(endpoint, args, body_required)
        try:
            async with httpx2.AsyncClient(timeout=self._timeout) as client:
                response = await client.request(
                    endpoint.method,
                    self._base_url + path,
                    params=query or None,
                    json=body,
                    headers=headers,
                )
        except httpx2.TimeoutException:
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
            async with httpx2.AsyncClient(timeout=self._timeout) as client:
                response = await client.get(url, headers={} if elsewhere else headers)
        except httpx2.TimeoutException:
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
    path = endpoint.path
    query: dict[str, Any] = {}
    fields: dict[str, Any] = {}
    body: Any = None
    for arg, value in args.items():
        name = endpoint.arg_names.get(arg, arg)
        if name in endpoint.path_params:
            path = path.replace("{" + name + "}", quote(_as_text(value), safe=""))
        elif arg == endpoint.body_arg:
            body = value
        elif endpoint.has_body and arg not in endpoint.query_args:
            fields[name] = value
        elif isinstance(value, list):
            query[name] = [_query_value(item) for item in value]  # One parameter per item.
        elif value is not None:
            query[name] = _query_value(value)
    if not endpoint.body_arg and (fields or (endpoint.has_body and body_required)):
        # A required body whose fields are all optional still has to be an object. An optional one
        # must stay away: an empty object can lack fields that are required once there is a body.
        body = fields
    return path, query, body


def _query_value(value: Any) -> Any:
    """httpx2 writes simple values correctly, but everything else as Python text."""
    return _as_text(value) if isinstance(value, dict | list) else value


def _as_text(value: Any) -> str:
    """Write a value for the address: text as it is, and anything else as JSON."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
