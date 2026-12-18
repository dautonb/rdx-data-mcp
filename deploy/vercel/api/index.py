"""Vercel entry point for the hosted RDX MCP server (https://mcp.rdxdata.xyz/mcp).

Every caller pays with its own X-API-Key; this deployment needs NO payment secrets. Do not set BUYER_PRIVATE_KEY,
SKYFIRE_API_KEY or RDX_API_KEY on this Vercel project: hosted mode ignores them anyway.
"""

from rdx_data_mcp.remote import app  # noqa: F401  (Vercel serves the ASGI callable named `app`)
