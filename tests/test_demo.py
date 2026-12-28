"""The demo apps behave as documented, using plain clients instead of the toolkit."""

import httpx2
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

pytestmark = pytest.mark.anyio
TOOLS = {"get_order", "list_customer_orders", "check_inventory", "get_order_status"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def client(url, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return Client(StreamableHttpTransport(f"{url}/mcp", headers=headers))


async def test_native_mcp_supports_discovery_and_invocation(fixed_url):
    async with client(fixed_url, "demo-acme-admin") as mcp:
        assert {tool.name for tool in await mcp.list_tools()} == TOOLS
        result = await mcp.call_tool("get_order", {"order_id": 1002})
        assert result.structured_content["total_cents"] == 13500


async def test_fixed_app_never_exposes_the_principal(fixed_url):
    async with client(fixed_url, "demo-acme-admin") as mcp:
        for tool in await mcp.list_tools():
            assert "principal" not in tool.input_schema["properties"]


async def test_fixed_mcp_endpoint_answers_401_without_a_token(fixed_url):
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {"Accept": "application/json, text/event-stream"}
    async with httpx2.AsyncClient() as http:
        response = await http.post(f"{fixed_url}/mcp", json=request, headers=headers)
    assert response.status_code == 401


async def test_broken_app_lets_clients_forge_the_principal(broken_url):
    async with client(broken_url) as mcp:
        forged = {"subject": "x", "tenant_id": "globex", "role": "admin"}
        result = await mcp.call_tool("get_order_status", {"order_id": 2001, "principal": forged})
        assert result.structured_content == {"order_id": 2001, "status": "processing"}
