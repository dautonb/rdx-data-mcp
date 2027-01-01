"""Tool registration, endpoint mapping and input validation (no network)."""

import asyncio
import inspect
import json
import re
from pathlib import Path

import pytest

from rdx_data_mcp import __version__, server
from rdx_data_mcp.catalog import BY_NAME, CATEGORIES, TOOLS, build_catalog, service_count

EVM = "0x" + "ab" * 20
SOLANA = "So11111111111111111111111111111111111111112"


def u(service, path):
    return f"https://{service}.rdxdata.xyz{path}"


# (tool, kwargs, expected URL, expected method, expected query params, expected JSON body)
CASES = [
    ("get_crypto_market_pulse", {}, u("pulse", "/v1/pulse/market"), "GET", None, None),
    (
        "extract_clean_web_markdown",
        {"url": "https://example.com/a?b=1"},
        u("reader", "/v1/reader/extract"),
        "GET",
        {"url": "https://example.com/a?b=1"},
        None,
    ),
    (
        "audit_package_dependency",
        {},
        u("deps", "/v1/deps/audit"),
        "GET",
        {"ecosystem": "PyPI", "package": "fastapi"},
        None,
    ),
    (
        "audit_package_dependency",
        {"ecosystem": "npm", "package": "left-pad", "version": "1.3.0"},
        u("deps", "/v1/deps/audit"),
        "GET",
        {"ecosystem": "npm", "package": "left-pad", "version": "1.3.0"},
        None,
    ),
    (
        "evaluate_math_or_quant_expression",
        {"expression": "2+2"},
        u("sandbox", "/v1/sandbox/eval"),
        "GET",
        {"expr": "2+2"},
        None,
    ),
    (
        "evaluate_math_or_quant_expression",
        {"expression": "pi", "precision": 30},
        u("sandbox", "/v1/sandbox/eval"),
        "GET",
        {"expr": "pi", "precision": 30},
        None,
    ),
    (
        "calculate_quant_finance_model",
        {
            "calc_type": "kelly_criterion",
            "params": {"win_prob": 0.6, "win_loss_ratio": 1, "bankroll_usd": 1000},
        },
        u("sandbox", "/v1/sandbox/quant"),
        "POST",
        None,
        {
            "calc_type": "kelly_criterion",
            "params": {"win_prob": 0.6, "win_loss_ratio": 1, "bankroll_usd": 1000},
        },
    ),
    (
        "verify_citation_or_url",
        {"url": "https://example.com"},
        u("verify", "/v1/verify/source"),
        "GET",
        {"url": "https://example.com"},
        None,
    ),
    (
        "verify_citation_or_url",
        {"doi": "10.1038/nature14539", "query": "deep learning"},
        u("verify", "/v1/verify/source"),
        "GET",
        {"query": "deep learning", "doi": "10.1038/nature14539"},
        None,
    ),
    (
        "check_product_price_and_stock",
        {"url": "https://shop.example/p/1"},
        u("price-watch", "/v1/price/check"),
        "GET",
        {"url": "https://shop.example/p/1"},
        None,
    ),
    (
        "score_web3_wallet_intelligence",
        {"address": EVM},
        u("wallet-intel", "/v1/wallet/score"),
        "GET",
        {"address": EVM},
        None,
    ),
    (
        "score_web3_wallet_intelligence",
        {"address": SOLANA},
        u("wallet-intel", "/v1/wallet/score"),
        "GET",
        {"address": SOLANA},
        None,
    ),
    ("get_cross_chain_gas_and_mev_oracle", {}, u("gas", "/v1/gas/oracle"), "GET", None, None),
    (
        "get_cross_chain_gas_and_mev_oracle",
        {"chain": "Base"},
        u("gas", "/v1/gas/chain/base"),
        "GET",
        None,
        None,
    ),
    (
        "get_llm_cost_routing_recommendations",
        {},
        u("llm-router", "/v1/router/recommendations"),
        "GET",
        None,
        None,
    ),
    (
        "get_llm_cost_routing_recommendations",
        {"task_type": "coding"},
        u("llm-router", "/v1/router/task/coding"),
        "GET",
        None,
        None,
    ),
    ("get_commodity_prices_and_spreads", {}, u("commodity", "/v1/commodity/prices"), "GET", None, None),
    (
        "get_commodity_prices_and_spreads",
        {"symbols": " wti, brent,WTI "},
        u("commodity", "/v1/commodity/prices"),
        "GET",
        {"symbols": "WTI,BRENT"},
        None,
    ),
    (
        "get_commodity_prices_and_spreads",
        {"group": "Metals"},
        u("commodity", "/v1/commodity/prices"),
        "GET",
        {"group": "metals"},
        None,
    ),
    (
        "get_token_rug_forensics",
        {"network": " Base ", "token": EVM},
        u("signals", "/v1/risk/token-forensics"),
        "GET",
        {"network": "base", "token": EVM},
        None,
    ),
    (
        "get_token_rug_forensics",
        {"network": "solana", "token": SOLANA},
        u("signals", "/v1/risk/token-forensics"),
        "GET",
        {"network": "solana", "token": SOLANA},
        None,
    ),
    ("get_wallet_smart_money_score", {"wallet": EVM}, u("signals", "/v1/wallets/smart-money-score"), "GET", {"wallet": EVM}, None),
    ("get_institutional_crypto_holdings", {}, u("signals", "/v1/treasury/institutional-holdings"), "GET", None, None),
    (
        "get_institutional_crypto_holdings",
        {"entity": "Strategy", "coin": "bitcoin", "limit": 20},
        u("signals", "/v1/treasury/institutional-holdings"),
        "GET",
        {"entity": "strategy", "coin": "bitcoin", "limit": 20},
        None,
    ),
    ("get_global_coffee_commodities", {}, u("coffee", "/v1/coffee/global"), "GET", None, None),
    (
        "get_global_coffee_commodities",
        {"region": "Vietnam"},
        u("coffee", "/v1/coffee/vietnam"),
        "GET",
        None,
        None,
    ),
    (
        "audit_smart_contract_security",
        {},
        u("security", "/v1/security/trending-audits"),
        "GET",
        None,
        None,
    ),
    (
        "audit_smart_contract_security",
        {"contract_address": EVM},
        u("security", f"/v1/security/token/{EVM}"),
        "GET",
        None,
        None,
    ),
    (
        "get_depin_gpu_compute_prices",
        {},
        u("compute", "/v1/compute/gpu-prices"),
        "GET",
        None,
        None,
    ),
    ("get_expired_domains_alpha", {}, u("domains", "/v1/domains/alpha"), "GET", None, None),
    (
        "get_social_sentiment_velocity",
        {},
        u("sentiment", "/v1/sentiment/velocity"),
        "GET",
        None,
        None,
    ),
    (
        "get_social_sentiment_velocity",
        {"category": "ai"},
        u("sentiment", "/v1/sentiment/narratives/ai"),
        "GET",
        None,
        None,
    ),
    (
        "get_web3_grants_and_airdrop_alpha",
        {},
        u("alpha", "/v1/alpha/opportunities"),
        "GET",
        None,
        None,
    ),
    (
        "get_web3_grants_and_airdrop_alpha",
        {"opportunity_type": "airdrop"},
        u("alpha", "/v1/alpha/opportunities"),
        "GET",
        {"type": "airdrop"},
        None,
    ),
    (
        "get_prediction_market_arbitrage",
        {},
        u("predict", "/v1/markets/prediction-trends"),
        "GET",
        None,
        None,
    ),
    (
        "get_prediction_market_arbitrage",
        {"refresh": True},
        u("predict", "/v1/markets/prediction-trends"),
        "GET",
        {"refresh": "true"},
        None,
    ),
    (
        "get_prediction_market_arbitrage",
        {"include_pairs": True},
        u("predict", "/v1/markets/prediction-trends"),
        "GET",
        {"include_pairs": "true"},
        None,
    ),
    ("get_rwa_premium_analytics", {}, u("rwa", "/v1/rwa/analytics"), "GET", None, None),
    (
        "get_rwa_premium_analytics",
        {"token_id": "PAXG"},
        u("rwa", "/v1/rwa/tokens/PAXG"),
        "GET",
        None,
        None,
    ),
    ("get_dex_stablecoin_arbitrage", {}, u("dex", "/v1/dex/arbitrage"), "GET", None, None),
    (
        "get_dex_stablecoin_arbitrage",
        {"chain": "base"},
        u("dex", "/v1/dex/chain/base"),
        "GET",
        None,
        None,
    ),
    ("get_travel_flash_deals", {}, u("travel", "/v1/travel/flash-deals"), "GET", None, None),
    (
        "get_travel_flash_deals",
        {"region": "asia"},
        u("travel", "/v1/travel/region/asia"),
        "GET",
        None,
        None,
    ),
    (
        "get_funding_rate_arbitrage",
        {},
        u("funding", "/v1/funding/arbitrage"),
        "GET",
        None,  # service defaults: venue VIP0 fees, 72 h, top 10 (2.5.0: no more fee_bps=0 sent by default)
        None,
    ),
    (
        "get_funding_rate_arbitrage",
        {"fee_bps": 5.5, "hold_hours": 24},
        u("funding", "/v1/funding/arbitrage"),
        "GET",
        {"fee_bps": 5.5, "hold_hours": 24},
        None,
    ),
    (
        "get_funding_rate_arbitrage",
        {"limit": 20, "coins": " btc, eth,btc ", "venues": "Binance,hyperliquid", "min_apr": 10, "watchlist": 0,
         "include": "legs"},
        u("funding", "/v1/funding/arbitrage"),
        "GET",
        {"limit": 20, "coins": "BTC,ETH", "venues": "binance,hyperliquid", "min_apr": 10, "watchlist": 0,
         "include": "legs"},
        None,
    ),
    (
        "get_global_fx_and_macro_rates",
        {},
        u("macro-fx", "/v1/macro/fx-rates"),
        "GET",
        None,
        None,
    ),
    (
        "convert_fiat_currency_pair",
        {},
        u("macro-fx", "/v1/macro/convert"),
        "GET",
        {"from_currency": "USD", "to_currency": "VND", "amount": 100.0},
        None,
    ),
    (
        "convert_fiat_currency_pair",
        {"from_currency": "eur", "to_currency": "jpy", "amount": 2500.5},
        u("macro-fx", "/v1/macro/convert"),
        "GET",
        {"from_currency": "EUR", "to_currency": "JPY", "amount": 2500.5},
        None,
    ),
    (
        "audit_domain_trust_and_ssl",
        {"domain": "Example.COM"},
        u("domain-trust", "/v1/domain/trust"),
        "GET",
        {"domain": "example.com"},
        None,
    ),
    (
        "audit_domain_trust_and_ssl",
        {"domain": "https://www.example.com:8443/path?q=1"},
        u("domain-trust", "/v1/domain/trust"),
        "GET",
        {"domain": "www.example.com"},
        None,
    ),
    (
        "audit_domain_trust_and_ssl",
        {"domain": "bücher.de"},
        u("domain-trust", "/v1/domain/trust"),
        "GET",
        {"domain": "xn--bcher-kva.de"},
        None,
    ),
    (
        "parse_remote_pdf_document",
        {"url": "https://bitcoin.org/bitcoin.pdf"},
        u("doc-parse", "/v1/doc/parse-pdf"),
        "GET",
        {"url": "https://bitcoin.org/bitcoin.pdf", "max_pages": 30},
        None,
    ),
    (
        "parse_remote_pdf_document",
        {"url": "https://example.com/report.pdf", "max_pages": 5},
        u("doc-parse", "/v1/doc/parse-pdf"),
        "GET",
        {"url": "https://example.com/report.pdf", "max_pages": 5},
        None,
    ),
]


@pytest.fixture
def calls(monkeypatch):
    recorded = []

    async def fake_call(url, method="GET", params=None, json_body=None, **kwargs):
        recorded.append(
            {"url": url, "method": method, "params": params, "json_body": json_body, **kwargs}
        )
        return {"ok": True}

    monkeypatch.setattr(server, "call_rdx_endpoint", fake_call)
    return recorded


def registered_tool_names():
    result = server.mcp.list_tools()
    if inspect.isawaitable(result):
        result = asyncio.run(result)
    return {tool.name for tool in getattr(result, "tools", result)}


def test_registers_catalog_tool_plus_every_paid_tool():
    names = registered_tool_names()
    assert names == {tool.name for tool in TOOLS} | {"list_rdx_catalog"}
    assert len(names) == 30


def test_cases_cover_every_paid_tool():
    assert {case[0] for case in CASES} == {tool.name for tool in TOOLS}


@pytest.mark.parametrize("name,kwargs,url,method,params,body", CASES)
def test_tool_builds_the_expected_request(calls, name, kwargs, url, method, params, body):
    result = asyncio.run(getattr(server, name)(**kwargs))

    assert result == {"ok": True}
    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == url
    assert call["method"] == method
    assert call["params"] == params
    assert call["json_body"] == body
    assert call["price_usdc"] == BY_NAME[name].price_usdc
    assert call["skyfire_token_type"] == ("kya" if name == "get_crypto_market_pulse" else None)


INVALID = [
    ("get_cross_chain_gas_and_mev_oracle", {"chain": "../admin"}),
    ("get_cross_chain_gas_and_mev_oracle", {"chain": "base/../../x"}),
    ("get_dex_stablecoin_arbitrage", {"chain": "a b"}),
    ("get_travel_flash_deals", {"region": "a?b=c"}),
    ("get_social_sentiment_velocity", {"category": "x" * 100}),
    ("get_llm_cost_routing_recommendations", {"task_type": "../../etc"}),
    ("get_rwa_premium_analytics", {"token_id": "PAXG/../x"}),
    ("score_web3_wallet_intelligence", {"address": "not-an-address"}),
    ("score_web3_wallet_intelligence", {"address": "0x123"}),
    ("audit_smart_contract_security", {"contract_address": "0xZZ"}),
    ("extract_clean_web_markdown", {"url": "javascript:alert(1)"}),
    ("extract_clean_web_markdown", {"url": "example.com"}),
    ("check_product_price_and_stock", {"url": ""}),
    ("verify_citation_or_url", {}),
    ("verify_citation_or_url", {"doi": "not-a-doi"}),
    ("verify_citation_or_url", {"url": "ftp://x.example/file"}),
    ("get_funding_rate_arbitrage", {"fee_bps": -1}),
    ("get_funding_rate_arbitrage", {"hold_hours": 0}),
    ("get_funding_rate_arbitrage", {"fee_bps": 101}),
    ("get_funding_rate_arbitrage", {"limit": 0}),
    ("get_funding_rate_arbitrage", {"limit": 51}),
    ("get_funding_rate_arbitrage", {"venues": "binance"}),
    ("get_funding_rate_arbitrage", {"venues": "binance,ftx"}),
    ("get_funding_rate_arbitrage", {"coins": "BTC,ETH-PERP"}),
    ("get_funding_rate_arbitrage", {"watchlist": 21}),
    ("get_funding_rate_arbitrage", {"include": "everything"}),
    ("get_global_coffee_commodities", {"region": "brazil"}),
    ("get_commodity_prices_and_spreads", {"symbols": "WTI,PLUTONIUM"}),
    ("get_commodity_prices_and_spreads", {"group": "grains"}),
    ("get_commodity_prices_and_spreads", {"symbols": "WTI", "group": "energy"}),
    ("get_token_rug_forensics", {"network": "tron", "token": EVM}),
    ("get_token_rug_forensics", {"network": "solana", "token": EVM}),
    ("get_token_rug_forensics", {"network": "base", "token": SOLANA}),
    ("get_wallet_smart_money_score", {"wallet": "0x123"}),
    ("get_institutional_crypto_holdings", {"entity": "a b"}),
    ("get_institutional_crypto_holdings", {"limit": 0}),
    ("get_institutional_crypto_holdings", {"limit": 501}),
    ("audit_package_dependency", {"ecosystem": "nope"}),
    ("audit_package_dependency", {"package": "bad name; rm -rf"}),
    ("evaluate_math_or_quant_expression", {"expression": ""}),
    ("evaluate_math_or_quant_expression", {"expression": "1+1", "precision": 0}),
    ("calculate_quant_finance_model", {"calc_type": "kelly", "params": {}}),
    ("calculate_quant_finance_model", {"calc_type": "../x", "params": {"a": 1}}),
    ("audit_domain_trust_and_ssl", {"domain": ""}),
    ("audit_domain_trust_and_ssl", {"domain": "not a domain"}),
    ("audit_domain_trust_and_ssl", {"domain": "192.168.0.1"}),
    ("audit_domain_trust_and_ssl", {"domain": "localhost"}),
    ("audit_domain_trust_and_ssl", {"domain": "exa_mple.com"}),
    ("convert_fiat_currency_pair", {"from_currency": "US"}),
    ("convert_fiat_currency_pair", {"to_currency": "VND1"}),
    ("convert_fiat_currency_pair", {"amount": 0}),
    ("convert_fiat_currency_pair", {"amount": -5}),
    ("convert_fiat_currency_pair", {"amount": float("nan")}),
    ("convert_fiat_currency_pair", {"amount": float("inf")}),
    ("parse_remote_pdf_document", {"url": ""}),
    ("parse_remote_pdf_document", {"url": "ftp://x.example/a.pdf"}),
    ("parse_remote_pdf_document", {"url": "https://x.example/a.pdf", "max_pages": 0}),
    ("parse_remote_pdf_document", {"url": "https://x.example/a.pdf", "max_pages": 101}),
]


@pytest.mark.parametrize("name,kwargs", INVALID)
def test_invalid_input_is_rejected_before_any_request(calls, name, kwargs):
    result = asyncio.run(getattr(server, name)(**kwargs))

    assert result["error"] == "invalid_input"
    assert calls == []


def test_path_arguments_are_url_quoted(calls):
    asyncio.run(server.get_rwa_premium_analytics(token_id="ONDO.X:1"))
    assert calls[0]["url"] == u("rwa", "/v1/rwa/tokens/ONDO.X%3A1")


def test_catalog_tool_is_free_and_complete(monkeypatch):
    monkeypatch.delenv("SKYFIRE_API_KEY", raising=False)
    monkeypatch.delenv("BUYER_PRIVATE_KEY", raising=False)
    catalog = asyncio.run(server.list_rdx_catalog())

    assert catalog["tool_count"] == 29
    assert catalog["service_count"] == 25
    assert [group["name"] for group in catalog["categories"]] == list(CATEGORIES)
    assert sum(len(group["tools"]) for group in catalog["categories"]) == 29
    assert all(group["tools"] for group in catalog["categories"])
    assert catalog["payment_configured"]["skyfire_configured"] is False
    assert catalog["payment_configured"]["x402_base_usdc_configured"] is False
    assert catalog["price_range_usdc_per_call"] == {"min": "0.001", "max": "0.05"}


def test_catalog_is_internally_consistent():
    assert len(TOOLS) == len(BY_NAME) == 29
    assert service_count() == 25
    assert build_catalog()["tool_count"] == 29
    for tool in TOOLS:
        assert tool.category in CATEGORIES
        assert tool.url.startswith("https://") and tool.host.endswith(".rdxdata.xyz")
        assert 0.001 <= float(tool.price_usdc) <= 0.05


def test_every_docstring_states_cost_freshness_and_inputs():
    for tool in TOOLS:
        doc = inspect.getdoc(getattr(server, tool.name))
        assert f"Cost: {tool.price_label()} USDC per call" in doc, tool.name
        assert "Freshness:" in doc, tool.name
        assert "Inputs:" in doc, tool.name
    assert "$0.00" in inspect.getdoc(server.list_rdx_catalog)


def test_package_version_matches_pyproject():
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    match = re.search(r'^version = "([^"]+)"', pyproject.read_text(), re.MULTILINE)
    assert match and match.group(1) == __version__ == "2.8.0"


def test_registry_metadata_matches_the_package():
    root = Path(__file__).resolve().parents[1]
    meta = json.loads((root / "server.json").read_text())
    readme = (root / "README.md").read_text()
    package = meta["packages"][0]

    assert meta["name"] == "io.github.dautonb/rdx-data-mcp"
    assert f"mcp-name: {meta['name']}" in readme  # the Registry checks this marker on PyPI
    assert len(meta["description"]) <= 100  # Registry limit
    assert (package["registryType"], package["identifier"]) == ("pypi", "rdx-data-mcp")
    assert package["transport"] == {"type": "stdio"}
    assert meta["version"] == package["version"] == __version__
    assert {var["name"] for var in package["environmentVariables"]} == {
        "RDX_API_KEY",
        "SKYFIRE_API_KEY",
        "BUYER_PRIVATE_KEY",
    }
    assert all(var["isRequired"] is False for var in package["environmentVariables"])
    remote = meta["remotes"][0]
    assert remote == {
        "type": "streamable-http",
        "url": "https://mcp.rdxdata.xyz/mcp",
        "headers": [{**remote["headers"][0], "name": "X-API-Key", "isRequired": False, "isSecret": True}],
    }


def test_open_plugin_files_match_the_package():
    root = Path(__file__).resolve().parents[1]
    mcp_config = json.loads((root / ".mcp.json").read_text())
    manifest = json.loads((root / ".plugin" / "plugin.json").read_text())
    pyproject = (root / "pyproject.toml").read_text()

    # .mcp.json: top-level mcpServers, launching the published PyPI package, and no secrets
    assert list(mcp_config) == ["mcpServers"]
    server = mcp_config["mcpServers"]["rdx-data"]
    assert (server["command"], server["args"]) == ("uvx", ["rdx-data-mcp"])
    assert "env" not in server  # a literal "${VAR}" would be read as a real key by hosts that do not expand it

    # .plugin/plugin.json: Open Plugins spec name rules and metadata that mirrors the package
    assert re.fullmatch(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?", manifest["name"])
    assert "--" not in manifest["name"] and ".." not in manifest["name"]
    assert 1 <= len(manifest["name"]) <= 64
    assert manifest["name"] == "rdx-data-mcp"
    assert manifest["version"] == __version__
    assert manifest["repository"] == "https://github.com/dautonb/rdx-data-mcp"
    assert manifest["license"] == "MIT"
    assert f'name = "{manifest["name"]}"' in pyproject


def test_new_services_have_the_expected_endpoints_and_prices():
    expected = {
        "get_global_fx_and_macro_rates": ("macro-fx", "/v1/macro/fx-rates", "0.005"),
        "convert_fiat_currency_pair": ("macro-fx", "/v1/macro/convert", "0.005"),
        "audit_domain_trust_and_ssl": ("domain-trust", "/v1/domain/trust", "0.005"),
        "parse_remote_pdf_document": ("doc-parse", "/v1/doc/parse-pdf", "0.01"),
        "get_commodity_prices_and_spreads": ("commodity", "/v1/commodity/prices", "0.01"),
        "get_token_rug_forensics": ("signals", "/v1/risk/token-forensics", "0.02"),
        "get_wallet_smart_money_score": ("signals", "/v1/wallets/smart-money-score", "0.01"),
        "get_institutional_crypto_holdings": ("signals", "/v1/treasury/institutional-holdings", "0.02"),
    }
    for name, (service, path, price) in expected.items():
        tool = BY_NAME[name]
        assert (tool.service, tool.path, format(tool.price_usdc, "f")) == (service, path, price)
        assert tool.method == "GET"


def test_every_catalog_endpoint_is_unique():
    endpoints = [(tool.method, tool.url) for tool in TOOLS]
    assert len(endpoints) == len(set(endpoints))


def test_readme_lists_every_tool_and_service():
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
    for tool in TOOLS:
        assert f"`{tool.name}`" in readme, tool.name
        assert f"`{tool.service}`" in readme, tool.service


def test_signals_tools_say_that_their_data_is_stored():
    for name in (tool.name for tool in TOOLS if tool.service == "signals"):
        doc = inspect.getdoc(getattr(server, name))
        assert "stored dataset" in doc and "data_as_of" in doc and "stored dataset" in BY_NAME[name].freshness.lower(), name
    forensics = inspect.getdoc(server.get_token_rug_forensics)
    assert "audit_smart_contract_security" in forensics
    assert "not_scored" in forensics and "still charged" in forensics  # a paid answer may hold no score
    assert "limit=500" in inspect.getdoc(server.get_institutional_crypto_holdings)  # the default lists 100 entities


def test_the_live_scanner_covers_every_network_of_the_stored_dataset():
    for text in (inspect.getdoc(server.audit_smart_contract_security), BY_NAME["audit_smart_contract_security"].summary):
        for chain in ("Ethereum", "BNB Chain", "Base", "Arbitrum", "Solana"):
            assert chain in text
