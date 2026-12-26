"""
Offline tests of what the server sends to the API on behalf of an MCP client, what it returns, and how it names itself.
They go through the HTTP app, since client headers are only forwarded for HTTP requests.
"""

import json

import httpx
import pytest

from src.server import create_mcp_from_openapi

pytestmark = pytest.mark.asyncio

SPEC = {
    "openapi": "3.1.0",
    "info": {"title": "Test API", "version": "1.0.0"},
    "paths": {
        "/v1/networks": {
            "get": {"operationId": "getV1Networks", "responses": {"200": {"description": "Successful Response"}}}
        },
        "/llms.txt": {
            "get": {
                "operationId": "getLlmsText",
                "responses": {
                    "200": {
                        "description": "Successful Response",
                        "content": {"text/plain": {"schema": {"type": "string"}}},
                    }
                },
            }
        },
    },
}
# First bytes of a zstd frame, which httpx can't decode unless the optional zstandard package is installed
ZSTD_BODY = bytes.fromhex("28b52ffd")


async def mcp_request(method: str, params: dict, headers: dict) -> tuple[dict, list[httpx.Request]]:
    """Send one JSON-RPC request over HTTP and return its result with the requests that reached the API"""
    api_requests = []

    def api(request: httpx.Request) -> httpx.Response:
        api_requests.append(request)
        if "zstd" in request.headers.get("accept-encoding", ""):
            return httpx.Response(200, content=ZSTD_BODY, headers={"content-encoding": "zstd"})
        if request.url.path == "/llms.txt":
            return httpx.Response(200, text="# Pinax API")
        return httpx.Response(200, json={"networks": []})

    async with httpx.AsyncClient(base_url="http://api.test", transport=httpx.MockTransport(api)) as api_client:
        app = create_mcp_from_openapi(SPEC, api_client).http_app(path="/", stateless_http=True)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(base_url="http://mcp.test", transport=httpx.ASGITransport(app=app)) as client,
        ):
            response = await client.post(
                "/",
                headers={"accept": "application/json, text/event-stream", **headers},
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )

    data = next(line for line in response.text.splitlines() if line.startswith("data: "))
    return json.loads(data.removeprefix("data: "))["result"], api_requests


async def test_client_accept_encoding_is_not_forwarded():
    result, api_requests = await mcp_request(
        "tools/call",
        {"name": "getV1Networks", "arguments": {}},
        {"accept-encoding": "gzip, deflate, br, zstd", "authorization": "Bearer test", "user-agent": "test-client"},
    )

    assert not result["isError"], result["content"]
    assert json.loads(result["content"][0]["text"]) == {"networks": []}

    headers = api_requests[0].headers
    assert "zstd" not in headers["accept-encoding"]
    assert "br" not in headers["accept-encoding"]
    # The other client headers must still reach the API
    assert headers["authorization"] == "Bearer test"
    assert headers["user-agent"].endswith("test-client")


async def test_text_response_is_returned():
    result, _ = await mcp_request("tools/call", {"name": "getLlmsText", "arguments": {}}, {})

    assert not result["isError"], result["content"]
    assert result["content"][0]["text"] == "# Pinax API"


async def test_server_name():
    result, _ = await mcp_request(
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
        {},
    )

    assert result["serverInfo"]["name"] == "Pinax MCP Server"
