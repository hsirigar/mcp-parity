"""Real REST requests over HTTP."""

from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx2

from toolparity.config import RestEndpoint
from toolparity.errors import TargetError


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
        self, endpoint: RestEndpoint, args: dict[str, Any], headers: dict[str, str]
    ) -> RestReply:
        path, query, body = build_request(endpoint, args)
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
        except (httpx2.HTTPError, httpx2.InvalidURL) as exc:
            return RestReply(None, error=f"{type(exc).__name__}: {exc}")
        return RestReply(response.status_code, response.text)

    async def fetch_openapi(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        try:
            async with httpx2.AsyncClient(timeout=self._timeout) as client:
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                document = response.json()
        except (httpx2.HTTPError, ValueError) as exc:
            raise TargetError(f"cannot read the OpenAPI document: {exc}") from exc
        if not isinstance(document, dict) or "paths" not in document:
            raise TargetError("the OpenAPI document has no 'paths'")
        return document


def build_request(endpoint: RestEndpoint, args: dict[str, Any]) -> tuple[str, dict[str, Any], Any]:
    """Split one set of arguments into a path, a query string, and a JSON body."""
    path = endpoint.path
    query: dict[str, Any] = {}
    fields: dict[str, Any] = {}
    body: Any = None
    for arg, value in args.items():
        name = endpoint.arg_names.get(arg, arg)
        if name in endpoint.path_params:
            path = path.replace("{" + name + "}", quote(str(value), safe=""))
        elif arg == endpoint.body_arg:
            body = value
        elif endpoint.has_body and arg not in endpoint.query_args:
            fields[name] = value
        elif value is not None:
            query[name] = value
    if not endpoint.body_arg and endpoint.has_body:
        # Even without fields: an endpoint whose fields are all optional still needs an object.
        body = fields
    return path, query, body
