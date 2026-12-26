#!/usr/bin/env python3
"""
Pinax MCP Server - Auto-generated from the Pinax API OpenAPI specification
"""

import asyncio
import logging
import os
import sys
from importlib.metadata import PackageNotFoundError, version

import httpx
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.server.openapi import HTTPRoute, OpenAPITool
from key_value.aio.stores.memory import MemoryStore
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from src.utils import patch_openapi_spec_for_keywords

try:
    __version__ = version("mcp-token-api-rest")
except PackageNotFoundError:
    __version__ = "unknown"

# Configuration
ACTIVE_SESSION_TTL = int(os.getenv("ACTIVE_SESSION_TTL", "600"))
MCP_ENDPOINT_PATH = os.getenv("MCP_ENDPOINT_PATH", "/")
MCP_HOST = os.getenv("MCP_HOST", "0.0.0.0")
MCP_PORT = int(os.getenv("MCP_PORT", "8080"))
# In stateful mode the MCP SDK keeps every session until the client sends DELETE, so clients that
# never do (e.g. pollers) leak memory until the process is OOM-killed. Stateless keeps no sessions.
MCP_STATELESS_HTTP = os.getenv("MCP_STATELESS_HTTP", "true").lower() == "true"
MCP_TRANSPORT = "streamable-http"
MCP_VERSION = __version__
MCP_USER_AGENT = os.getenv("MCP_USER_AGENT", f"mcp-token-api-rest/{MCP_VERSION}")
TOKEN_API_BASE_URL = os.getenv("TOKEN_API_BASE_URL", "http://localhost:8000")
OPENAPI_SPEC_URL = os.getenv("OPENAPI_SPEC_URL", f"{TOKEN_API_BASE_URL}/openapi")
VERSION_CHECK_INTERVAL = int(os.getenv("VERSION_CHECK_INTERVAL", "600"))
VERSION_URL = f"{TOKEN_API_BASE_URL}/v1/version"


# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)8s] %(message)s (%(filename)s:%(lineno)s)",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

# Global state
CURRENT_VERSION = None
OPENAPI_SPEC = None
MCP_INSTANCE = None
HTTP_CLIENT = None
ACTIVE_SESSIONS = MemoryStore()  # Track active client sessions to notify for OpenAPI updates


class SessionTrackingMiddleware(Middleware):
    async def on_message(self, context: MiddlewareContext, call_next):
        try:
            request = get_http_request()
            headers = request.headers.mutablecopy()
            original_user_agent = headers.get("user-agent")
            headers.update({"user-agent": f"{MCP_USER_AGENT} {original_user_agent}"})
            # FastMCP forwards the client's headers to the API. The HTTP client must negotiate its own compression,
            # because it can't decode everything the MCP client may accept (e.g. br and zstd).
            if "accept-encoding" in headers:
                del headers["accept-encoding"]
            request._headers = headers
        except Exception as e:
            logger.error(f"Could not update headers for client request: {e}")
            pass

        return await call_next(context)

    async def on_request(self, context: MiddlewareContext, call_next):
        # Stateless requests get a throwaway session, so there is nothing to track or notify later
        if context.fastmcp_context and not MCP_STATELESS_HTTP:
            try:
                session_id = context.fastmcp_context.session_id
                session = context.fastmcp_context.session

                value = await ACTIVE_SESSIONS.get(session_id)
                if value and not value.get("notified"):
                    await session.send_tool_list_changed()
                    logger.info("✅ Sent an update notification to an active client")

                await ACTIVE_SESSIONS.put(session_id, {"notified": 1}, ttl=ACTIVE_SESSION_TTL)
                logger.info(f"Tracking session (total: {len(await ACTIVE_SESSIONS.keys())})")
            except Exception as e:
                logger.error(f"Exception while tracking session: {e}")
                pass

        return await call_next(context)


def fetch_openapi_spec():
    """Fetch OpenAPI spec from the Pinax API"""
    logger.info(f"Fetching OpenAPI spec from {OPENAPI_SPEC_URL}")
    try:
        response = httpx.get(OPENAPI_SPEC_URL, timeout=10.0, headers={"user-agent": MCP_USER_AGENT})
        response.raise_for_status()
        spec = response.json()

        # Validate that we got an OpenAPI spec
        if "openapi" not in spec or "paths" not in spec:
            logger.error(f"Invalid OpenAPI spec received. Response: {spec}")
            return None

        logger.info(f"Successfully loaded OpenAPI spec with {len(spec.get('paths', {}))} endpoints")

        # Patch the spec in memory to handle Python keywords before passing it to FastMCP.
        logger.info("Patching OpenAPI spec to handle conflicting keywords...")
        patched_spec = patch_openapi_spec_for_keywords(spec)

        return patched_spec
    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error fetching OpenAPI spec: {e.response.status_code} - {e.response.text}")
        return None
    except httpx.RequestError as e:
        logger.error(f"Network error fetching OpenAPI spec: {e}")
        return None
    except Exception as e:
        logger.error(f"Unexpected error fetching OpenAPI spec: {e}")
        return None


def fetch_api_version() -> str | None:
    """Fetch current API version"""
    try:
        response = httpx.get(VERSION_URL, timeout=5.0, headers={"user-agent": MCP_USER_AGENT})
        response.raise_for_status()
        version_info = response.json()
        return version_info.get("version")
    except Exception as e:
        logger.warning(f"Failed to fetch API version: {e}")
        return None


def customize_tool(route: HTTPRoute, component) -> None:
    """Adjust the tools that FastMCP generates from the OpenAPI spec"""
    if not isinstance(component, OpenAPITool):
        return

    # Annotate GET endpoints as read-only so clients (e.g. incident.io) don't treat them as writes
    if route.method == "GET":
        component.annotations = ToolAnnotations(readOnlyHint=True, openWorldHint=True)

    # FastMCP returns non-JSON responses (e.g. llms.txt) as plain text, which fails validation if the tool has an
    # output schema
    success = [response for status, response in route.responses.items() if status.startswith("2")]
    content_types = [content_type for response in success for content_type in response.content_schema]
    if content_types and not any("json" in content_type for content_type in content_types):
        component.output_schema = None


def create_mcp_from_openapi(spec, client):
    """Create MCP server from OpenAPI specification using existing HTTP client"""
    try:
        mcp = FastMCP.from_openapi(
            client=client,
            openapi_spec=spec,
            name="Pinax MCP Server",
            version=MCP_VERSION,
            mcp_component_fn=customize_tool,
        )

        @mcp.custom_route("/health", methods=["GET"])
        async def _(_: Request) -> PlainTextResponse:
            return PlainTextResponse("OK")

        # Add session tracking middleware
        mcp.add_middleware(SessionTrackingMiddleware())

        return mcp
    except Exception as e:
        logger.error(f"Failed to create MCP server from OpenAPI spec: {e}")
        return None


async def reload_mcp_server(new_version: str):
    """Reload the MCP server with updated OpenAPI spec"""
    global OPENAPI_SPEC, MCP_INSTANCE, CURRENT_VERSION
    logger.info("Reloading MCP server with updated OpenAPI spec...")

    # Fetch new spec
    new_spec = fetch_openapi_spec()
    if not new_spec:
        logger.error("Failed to fetch new OpenAPI spec, keeping current instance")
        return False

    if MCP_INSTANCE:
        # Create new MCP instance using the existing HTTP client
        new_mcp = create_mcp_from_openapi(new_spec, HTTP_CLIENT)
        if not new_mcp:
            logger.error("Failed to create new MCP instance, keeping current instance")
            return False

        # Mark all active sessions to be notified of changes
        sessions = await ACTIVE_SESSIONS.keys()
        await ACTIVE_SESSIONS.put_many(sessions, [{"notified": 0}] * len(sessions))

        # Update globals
        MCP_INSTANCE = new_mcp
        OPENAPI_SPEC = new_spec
        CURRENT_VERSION = new_version

        logger.info(f"✅ MCP server reloaded successfully! New version: {CURRENT_VERSION}")
        logger.info(f"Loaded {len(OPENAPI_SPEC.get('paths', {}))} endpoints")

    return True


async def check_version_and_reload():
    """Background task to check for API version changes and reload"""
    global CURRENT_VERSION

    while True:
        await asyncio.sleep(VERSION_CHECK_INTERVAL)

        try:
            new_version = fetch_api_version()

            if new_version and new_version != CURRENT_VERSION:
                logger.info(f"🔄 Pinax API version changed: {CURRENT_VERSION} → {new_version}")

                success = await reload_mcp_server(new_version)

                if success:
                    logger.info("MCP server hot-reloaded successfully")
                else:
                    logger.error("Failed to reload MCP server, continuing with old version")
            else:
                logger.debug(f"Version check: API version unchanged ({CURRENT_VERSION})")

        except Exception as e:
            logger.error(f"Error during version check: {e}")


async def main():
    global OPENAPI_SPEC, MCP_INSTANCE, HTTP_CLIENT, CURRENT_VERSION

    # Initial fetch
    logger.info("Initializing Pinax MCP Server...")
    OPENAPI_SPEC = fetch_openapi_spec()
    if not OPENAPI_SPEC:
        logger.error(f"Failed to load OpenAPI spec. Make sure the Pinax API is running at {TOKEN_API_BASE_URL}")
        sys.exit(1)

    CURRENT_VERSION = fetch_api_version()
    logger.info(f"Pinax API version: {CURRENT_VERSION}")

    # Create persistent HTTP client
    HTTP_CLIENT = httpx.AsyncClient(base_url=TOKEN_API_BASE_URL, timeout=30.0, headers={"user-agent": MCP_USER_AGENT})
    logger.info(f"Created persistent HTTP client with User-Agent: {MCP_USER_AGENT}")

    # Create initial MCP instance
    MCP_INSTANCE = create_mcp_from_openapi(OPENAPI_SPEC, HTTP_CLIENT)
    if not MCP_INSTANCE:
        logger.error("Failed to create initial MCP instance")
        await HTTP_CLIENT.aclose()
        sys.exit(1)

    logger.info(f"Starting Pinax MCP Server on {MCP_HOST}:{MCP_PORT}")
    logger.info(f"Version check interval: {VERSION_CHECK_INTERVAL} seconds")
    logger.info("Hot-reload enabled: Server will auto-update when API changes")
    logger.info(f"Stateless HTTP: {MCP_STATELESS_HTTP}")

    # Start background version checker
    version_check_task = asyncio.create_task(check_version_and_reload())

    try:
        await MCP_INSTANCE.run_async(
            transport=MCP_TRANSPORT,
            host=MCP_HOST,
            port=MCP_PORT,
            path=MCP_ENDPOINT_PATH,
            stateless_http=MCP_STATELESS_HTTP,
        )
    finally:
        version_check_task.cancel()
        if HTTP_CLIENT:
            await HTTP_CLIENT.aclose()
            logger.info("HTTP client closed")


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
