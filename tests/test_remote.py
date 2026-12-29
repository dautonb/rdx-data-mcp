"""Hosted (Streamable HTTP) mode: per-request keys, no operator credentials, stateless JSON responses."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

pytest.importorskip("mcp.server.streamable_http_manager")
httpx = pytest.importorskip("httpx")
if not hasattr(httpx, "ASGITransport"):  # the offline httpx stub
    pytest.skip("needs the real httpx", allow_module_level=True)

from rdx_data_mcp import payment, remote  # noqa: E402

HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
KEY = "rdx_live_testkey0001abcdef"


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any, Any, Any]]:
    """Replace the network call; record which credentials the payment layer could see."""
    calls: list[tuple[str, Any, Any, Any]] = []
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "11" * 32)  # operator secrets that must never be used
    monkeypatch.setenv("SKYFIRE_API_KEY", "operator-skyfire")
    monkeypatch.setenv("RDX_API_KEY", "rdx_live_OPERATOR_KEY_never_used")

    async def fake_route(client: Any, request: Any, price: Any, token_type: Any) -> dict[str, Any]:
        calls.append(
            (request.url, payment._env("RDX_API_KEY"), payment._env("BUYER_PRIVATE_KEY"), payment._env("SKYFIRE_API_KEY"))
        )
        await asyncio.sleep(0.02)  # let concurrent requests interleave
        return {"status": "success", "key_seen": payment._env("RDX_API_KEY")}

    monkeypatch.setattr(payment, "_route_payment", fake_route)
    return calls


def run(coro: Any) -> Any:
    return asyncio.run(coro)


async def _post(client: Any, method: str, params: dict | None = None, key: str | None = None, id_: int = 1) -> Any:
    headers = dict(HEADERS)
    if key is not None:
        headers["x-api-key"] = key
    body = {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}
    return await client.post("/mcp", headers=headers, json=body)


def _client() -> Any:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=remote.app), base_url="https://mcp.rdxdata.xyz")


def _tool_text(response: Any) -> str:
    return response.json()["result"]["content"][0]["text"]


def _tool_json(response: Any) -> dict:
    """Tool output as a dict: SDK versions differ in how they lay out the JSON text (indent or compact)."""
    return json.loads(_tool_text(response))


def test_health_and_tool_list_need_no_key(seen: list) -> None:
    async def go() -> None:
        async with _client() as c:
            health = await c.get("/health")
            assert health.status_code == 200 and health.json()["endpoint"] == "https://mcp.rdxdata.xyz/mcp"
            init = await _post(
                c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
            )
            assert init.status_code == 200 and init.json()["result"]["serverInfo"]
            listed = await _post(c, "tools/list")
            assert len(listed.json()["result"]["tools"]) == health.json()["tools"]
            catalog = await _post(c, "tools/call", {"name": "list_rdx_catalog", "arguments": {}})
            assert _tool_json(catalog)["payment_configured"]["api_key_configured"] is False

    run(go())
    assert seen == []


def test_paid_tool_without_key_is_refused_before_any_call(seen: list) -> None:
    async def go() -> str:
        async with _client() as c:
            return _tool_text(await _post(c, "tools/call", {"name": "get_crypto_market_pulse", "arguments": {}}))

    assert json.loads(run(go()))["error"] == "api_key_required"
    assert seen == []  # the operator's own key and wallet were not used


def test_missing_key_answer_points_to_the_key_page(seen: list) -> None:
    async def go() -> tuple[dict, dict]:
        async with _client() as c:
            refused = _tool_json(await _post(c, "tools/call", {"name": "get_crypto_market_pulse", "arguments": {}}))
            return refused, (await c.get("/health")).json()

    refused, health = run(go())
    assert "https://rdxdata.xyz/keys" in refused["how_to_get"]
    assert "https://rdxdata.xyz/keys" in health["auth"]["get_a_key"]


@pytest.mark.parametrize("method", ["GET", "HEAD", "DELETE", "PUT"])
def test_only_post_reaches_the_mcp_session(seen: list, method: str) -> None:
    """A GET stream must not stay open: this server is stateless and has nothing to send on it."""

    async def go() -> Any:
        async with _client() as c:
            return await asyncio.wait_for(
                c.request(method, "/mcp", headers={"accept": "text/event-stream", "x-api-key": KEY}), timeout=5
            )

    response = run(go())
    assert response.status_code == 405
    assert "POST" in response.headers["allow"]


def test_malformed_key_gets_401(seen: list) -> None:
    async def go() -> Any:
        async with _client() as c:
            bad = await c.post("/mcp", headers={**HEADERS, "x-api-key": "sk-something"}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            oauth = await c.post("/mcp", headers={**HEADERS, "authorization": "Basic abc"}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            return bad, oauth

    bad, oauth = run(go())
    assert bad.status_code == oauth.status_code == 401
    assert bad.headers["www-authenticate"].startswith("Bearer")


def test_each_request_pays_with_its_own_key_only(seen: list) -> None:
    keys = [f"rdx_live_user{i:04d}abcdefgh" for i in range(8)]

    async def go() -> list:
        async with _client() as c:
            return await asyncio.gather(
                *[_post(c, "tools/call", {"name": "get_crypto_market_pulse", "arguments": {}}, key=k, id_=i) for i, k in enumerate(keys)]
            )

    responses = run(go())
    for key, response in zip(keys, responses):
        assert _tool_json(response)["key_seen"] == key
    assert {s[1] for s in seen} == set(keys)
    assert all(s[2] is None and s[3] is None for s in seen)  # never the operator's wallet or Skyfire key
    assert payment._REQUEST_CREDENTIALS.get() is None  # nothing leaks out of the request


def test_bearer_header_works(seen: list) -> None:
    async def go() -> str:
        async with _client() as c:
            r = await c.post(
                "/mcp",
                headers={**HEADERS, "authorization": f"Bearer {KEY}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_crypto_market_pulse", "arguments": {}}},
            )
            return _tool_text(r)

    assert json.loads(run(go()))["key_seen"] == KEY


def test_cors_preflight_and_unknown_path() -> None:
    async def go() -> Any:
        async with _client() as c:
            return await c.options("/mcp"), await c.get("/nope")

    pre, missing = run(go())
    assert pre.status_code == 204 and "x-api-key" in pre.headers["access-control-allow-headers"]
    assert missing.status_code == 404


def test_operator_settings_cannot_loosen_hosted_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RDX_ALLOW_CUSTOM_HOSTS", "1")
    token = payment.use_request_credentials({"RDX_API_KEY": KEY, "BUYER_PRIVATE_KEY": "0xabc"})
    try:
        assert payment._env("RDX_ALLOW_CUSTOM_HOSTS") is None
        assert payment._env("BUYER_PRIVATE_KEY") is None
        assert payment._env("RDX_API_KEY") == KEY
        out = run(payment.call_rdx_endpoint("https://evil.example.com/x"))
        assert out["error"] == "host_not_allowed"
    finally:
        payment.reset_request_credentials(token)
