"""Hosted RDX MCP server over Streamable HTTP (e.g. https://mcp.rdxdata.xyz/mcp).

Same tools as the stdio server, for clients that connect to a URL (Arcade "Remote MCP", Composio, Claude Code
``--transport http``, custom connectors). Security model:

* Each caller pays with its OWN prepaid RDX API key, sent as ``X-API-Key: rdx_live_...`` or
  ``Authorization: Bearer rdx_live_...``. The key lives only for that request (a context variable); it is never
  stored or logged, and the server's own environment is never used to pay (see payment.hosted_mode).
* Without a key, the tool list and the free ``list_rdx_catalog`` still work; paid tools answer ``api_key_required``
  and nothing is called.
* Stateless: every POST builds a fresh session manager, so it runs on serverless hosts (Vercel) with no lifespan,
  sticky sessions or shared memory.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from . import __version__
from .catalog import TOOLS, build_catalog
from .payment import reset_request_credentials, use_request_credentials
from .server import mcp

logger = logging.getLogger("rdx_data_mcp.remote")
# The MCP SDK logs every request at INFO; keep hosted logs to warnings unless RDX_LOG_LEVEL asks for more.
for _name in ("mcp", "mcp.server", "mcp.server.streamable_http", "mcp.server.streamable_http_manager"):
    logging.getLogger(_name).setLevel(
        getattr(logging, os.environ.get("RDX_LOG_LEVEL", "WARNING").strip().upper(), logging.WARNING)
    )

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]

MCP_PATH = "/mcp"
KEY_PATTERN = re.compile(r"^rdx_live_[A-Za-z0-9_\-]{8,200}$")
CORS_HEADERS = [
    (b"access-control-allow-origin", b"*"),
    (b"access-control-allow-methods", b"GET, POST, DELETE, OPTIONS"),
    (
        b"access-control-allow-headers",
        b"authorization, x-api-key, content-type, accept, mcp-session-id, mcp-protocol-version, last-event-id",
    ),
    (b"access-control-expose-headers", b"mcp-session-id, mcp-protocol-version"),
    (b"access-control-max-age", b"86400"),
]


def _low_level_server() -> Any:
    server = getattr(mcp, "_mcp_server", None) or getattr(mcp, "_lowlevel_server", None)
    if server is None:  # pragma: no cover - guards a future SDK rename
        raise RuntimeError("cannot find the low-level MCP server inside rdx_data_mcp.server.mcp")
    return server


def _public_url() -> str:
    return (os.environ.get("RDX_PUBLIC_MCP_URL") or "https://mcp.rdxdata.xyz/mcp").strip()


def info() -> dict[str, Any]:
    """GET / and /health: what this endpoint is and how to connect."""
    url = _public_url()
    return {
        "name": "rdx-data-mcp (hosted)",
        "version": __version__,
        "transport": "streamable-http",
        "endpoint": url,
        "auth": {
            "header": "X-API-Key: rdx_live_...",
            "alt_header": "Authorization: Bearer rdx_live_...",
            "notes": "Your prepaid RDX API key pays each call. Without it only tools/list and list_rdx_catalog work.",
            "get_a_key": "https://rdxdata.xyz/keys (pay with USDC on Base; the key appears right away)",
        },
        "tools": 1 + len(TOOLS),
        "price_range_usdc": build_catalog()["price_range_usdc_per_call"],
        "connect": {
            "claude_code": f'claude mcp add --transport http rdx-data {url} --header "X-API-Key: rdx_live_..."',
            "json": {"mcpServers": {"rdx-data": {"type": "http", "url": url, "headers": {"X-API-Key": "rdx_live_..."}}}},
        },
        "local_alternative": "uvx rdx-data-mcp (pays from your own Base wallet, Skyfire key or RDX_API_KEY)",
        "docs": "https://github.com/dautonb/rdx-data-mcp#hosted-server",
    }


async def _json(send: Send, status: int, body: dict[str, Any], extra: list[tuple[bytes, bytes]] | None = None) -> None:
    payload = json.dumps(body, separators=(",", ":")).encode()
    headers = [(b"content-type", b"application/json"), (b"cache-control", b"no-store"), *CORS_HEADERS, *(extra or [])]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": payload})


def _headers(scope: Scope) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_key, raw_value in scope.get("headers") or []:
        out[raw_key.decode("latin-1").lower()] = raw_value.decode("latin-1").strip()
    return out


def presented_key(headers: dict[str, str]) -> str | None:
    """The caller's key from X-API-Key or a Bearer token; '' when a header is present but empty or malformed."""
    if "x-api-key" in headers:
        return headers["x-api-key"]
    auth = headers.get("authorization", "")
    if auth:
        scheme, _, token = auth.partition(" ")
        return token.strip() if scheme.lower() == "bearer" else ""
    return None


def _with_cors(send: Send) -> Send:
    async def wrapped(message: Message) -> None:
        if message.get("type") == "http.response.start":
            message = dict(message)
            message["headers"] = [*list(message.get("headers") or []), *CORS_HEADERS]
        await send(message)

    return wrapped


async def _lifespan(receive: Receive, send: Send) -> None:
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            await send({"type": "lifespan.startup.complete"})
        elif message["type"] == "lifespan.shutdown":
            await send({"type": "lifespan.shutdown.complete"})
            return


async def app(scope: Scope, receive: Receive, send: Send) -> None:
    """ASGI application: ``/mcp`` speaks MCP, ``/`` and ``/health`` describe the endpoint."""
    if scope["type"] == "lifespan":
        await _lifespan(receive, send)
        return
    if scope["type"] != "http":  # websockets are not offered
        return

    path = (scope.get("path") or "/").rstrip("/") or "/"
    method = scope.get("method", "GET").upper()

    if method == "OPTIONS":
        await send({"type": "http.response.start", "status": 204, "headers": list(CORS_HEADERS)})
        await send({"type": "http.response.body", "body": b""})
        return
    if path in {"/", "/health"} and method in {"GET", "HEAD"}:
        await _json(send, 200, info())
        return
    if path != MCP_PATH:
        await _json(send, 404, {"error": "not_found", "message": f"The MCP endpoint is {MCP_PATH}."})
        return
    if method != "POST":
        # Stateless server: there is no session to stream to or delete. With mcp 1.x a GET that accepts
        # text/event-stream would otherwise stay open, sending nothing, until the host's time limit.
        # The MCP spec lets a server without a GET stream answer 405.
        await _json(
            send, 405, {"error": "use_post", "message": "Send MCP messages with POST."}, [(b"allow", b"POST, OPTIONS")]
        )
        return

    key = presented_key(_headers(scope))
    if key is not None and not KEY_PATTERN.match(key):
        await _json(
            send,
            401,
            {
                "error": "invalid_api_key",
                "message": "Send your RDX API key as 'X-API-Key: rdx_live_...' or 'Authorization: Bearer rdx_live_...'.",
            },
            [(b"www-authenticate", b'Bearer realm="rdxdata"')],
        )
        return

    token = use_request_credentials({"RDX_API_KEY": key} if key else {})
    try:
        manager = StreamableHTTPSessionManager(app=_low_level_server(), json_response=True, stateless=True)
        async with manager.run():
            await manager.handle_request(scope, receive, _with_cors(send))
    finally:
        reset_request_credentials(token)


def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Run the hosted server locally (``rdx-data-mcp --http``)."""
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level=os.environ.get("RDX_LOG_LEVEL", "warning").lower())
