# Hosted RDX MCP server on Vercel

Deploys `rdx-data-mcp --http` as https://mcp.rdxdata.xyz/mcp (Streamable HTTP, stateless, JSON responses).

1. Publish `rdx-data-mcp` 2.6.0 to PyPI first (this folder installs it from PyPI).
2. Vercel > Add New Project > import `dautonb/rdx-data-mcp` > **Root Directory: `deploy/vercel`**. Framework: Other.
3. No environment variables are needed. Optional: `RDX_LOG_LEVEL=INFO` while testing.
   Never set BUYER_PRIVATE_KEY, SKYFIRE_API_KEY or RDX_API_KEY here: callers pay with their own key, and hosted mode
   ignores the server's environment for payments.
4. Domains > add `mcp.rdxdata.xyz`, then the CNAME your DNS provider needs.
5. Check:

   ```bash
   curl -s https://mcp.rdxdata.xyz/health
   curl -s https://mcp.rdxdata.xyz/mcp -H 'content-type: application/json' \
     -H 'accept: application/json, text/event-stream' \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | head -c 300
   ```

To ship a new version: bump `rdx-data-mcp==` in `requirements.txt` after publishing it, then redeploy.
