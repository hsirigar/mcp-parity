"""Static demo credentials and the REST authentication dependency.

These tokens are synthetic, public, and only accepted by the local demo.
"""

from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from demo.models import Principal

DEMO_TOKENS = {
    "demo-acme-admin": Principal(subject="ada", tenant_id="acme", role="admin"),
    "demo-acme-support": Principal(subject="sam", tenant_id="acme", role="support"),
    "demo-acme-warehouse": Principal(subject="wes", tenant_id="acme", role="warehouse"),
    "demo-globex-admin": Principal(subject="gil", tenant_id="globex", role="admin"),
}

LOOPBACK = {"127.0.0.1", "::1"}
_bearer = HTTPBearer(auto_error=False)


def principal_for(token: str | None) -> Principal | None:
    return DEMO_TOKENS.get(token or "")


def rest_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    principal = principal_for(credentials.credentials if credentials else None)
    if principal is None:
        raise HTTPException(401, "unauthenticated", headers={"WWW-Authenticate": "Bearer"})
    return principal


def loopback_only(request: Request) -> bool:
    return request.client is not None and request.client.host in LOOPBACK
