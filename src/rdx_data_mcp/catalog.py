"""Static catalog of the RDX Data Network tools.

Single source of truth for endpoints, per-call prices, categories and the
free ``list_rdx_catalog`` directory. ``server.py`` builds its requests from
these entries and ``payment.py`` receives the price from them.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

ROOT_DOMAIN = "rdxdata.xyz"

MARKET = "Market & Trading Alpha"
WEB3 = "Web3 Security & Infrastructure"
UTILITIES = "AI & Web Utilities"
COMMODITIES = "Commodities & Travel"

CATEGORIES = (MARKET, WEB3, UTILITIES, COMMODITIES)


@dataclass(frozen=True)
class RdxTool:
    """One paid RDX endpoint exposed as an MCP tool."""

    name: str
    category: str
    service: str  # sub-domain label, e.g. "pulse" -> pulse.rdxdata.xyz
    path: str
    price_usdc: Decimal
    summary: str
    freshness: str
    inputs: str
    method: str = "GET"
    # (key, human-readable condition, path template) alternative endpoints.
    variants: tuple[tuple[str, str, str], ...] = ()
    kya_free_tier: bool = False

    @property
    def host(self) -> str:
        return f"{self.service}.{ROOT_DOMAIN}"

    @property
    def base_url(self) -> str:
        return f"https://{self.host}"

    @property
    def url(self) -> str:
        return self.base_url + self.path

    def variant_path(self, key: str) -> str:
        for variant_key, _when, path in self.variants:
            if variant_key == key:
                return path
        raise KeyError(f"{self.name} has no endpoint variant {key!r}")

    def price_label(self) -> str:
        return "$" + format(self.price_usdc, "f")

    def to_dict(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "tool": self.name,
            "category": self.category,
            "service": self.host,
            "method": self.method,
            "endpoint": self.url,
            "alternate_endpoints": [
                {"when": when, "endpoint": self.base_url + path}
                for _key, when, path in self.variants
            ],
            "price_usdc": format(self.price_usdc, "f"),
            "summary": self.summary,
            "data_freshness": self.freshness,
            "inputs": self.inputs,
        }
        if self.kya_free_tier:
            entry["free_with_skyfire_kya"] = True
        return entry


_P = Decimal

TOOLS: tuple[RdxTool, ...] = (
    # --- Market & Trading Alpha -------------------------------------------
    RdxTool(
        name="get_crypto_market_pulse",
        category=MARKET,
        service="pulse",
        path="/v1/pulse/market",
        price_usdc=_P("0.001"),
        summary="BTC, ETH and SOL prices, the Fear & Greed Index and BTC/ETH dominance.",
        freshness="Live market snapshot (near real-time); see the timestamp in the response.",
        inputs="none",
        kya_free_tier=True,
    ),
    RdxTool(
        name="get_global_fx_and_macro_rates",
        category=MARKET,
        service="macro-fx",
        path="/v1/macro/fx-rates",
        price_usdc=_P("0.005"),
        summary=(
            "ECB and central-bank fiat exchange rates (USD base: EUR, GBP, JPY, CHF, CNY, CAD, AUD, "
            "VND, SGD, KRW, INR, THB, BRL, MXN) plus World Bank CPI inflation and GDP growth "
            "benchmarks for the USA, Eurozone, Japan and Vietnam."
        ),
        freshness=(
            "Cached feed refreshed about every 30 minutes; ECB reference rates change once per "
            "business day and World Bank indicators are annual. See the timestamp in the response."
        ),
        inputs="none",
    ),
    RdxTool(
        name="convert_fiat_currency_pair",
        category=MARKET,
        service="macro-fx",
        path="/v1/macro/convert",
        price_usdc=_P("0.005"),
        summary="Exact cross-rate conversion of an amount between two fiat currencies (for example USD to VND).",
        freshness="Same cached feed as get_global_fx_and_macro_rates; ECB reference rates update once per business day.",
        inputs="from_currency (ISO 4217 code, default 'USD'), to_currency (default 'VND'), amount (number > 0, default 100.0)",
    ),
    RdxTool(
        name="get_social_sentiment_velocity",
        category=MARKET,
        service="sentiment",
        path="/v1/sentiment/velocity",
        price_usdc=_P("0.03"),
        summary="Narrative velocity across Hacker News, GitHub and crypto social.",
        freshness="Rolling-window snapshot refreshed periodically; see the timestamp in the response.",
        inputs="category (optional): narrative category slug",
        variants=(("category", "when `category` is provided", "/v1/sentiment/narratives/{category}"),),
    ),
    RdxTool(
        name="get_web3_grants_and_airdrop_alpha",
        category=MARKET,
        service="alpha",
        path="/v1/alpha/opportunities",
        price_usdc=_P("0.03"),
        summary="Tokenless high-TVL protocols (airdrop candidates) and open developer bounties.",
        freshness="Periodically refreshed opportunity list; see the timestamp in the response.",
        inputs="opportunity_type (optional): filter such as 'airdrop' or 'bounty'",
    ),
    RdxTool(
        name="get_prediction_market_arbitrage",
        category=MARKET,
        service="predict",
        path="/v1/markets/prediction-trends",
        price_usdc=_P("0.05"),
        summary="Matched Polymarket vs Kalshi events with price spreads.",
        freshness="Cached near-real-time snapshot; pass refresh=true to re-price the matched pairs.",
        inputs="refresh (optional bool), include_pairs (optional bool: every verified match, not only arbitrage)",
    ),
    RdxTool(
        name="get_rwa_premium_analytics",
        category=MARKET,
        service="rwa",
        path="/v1/rwa/analytics",
        price_usdc=_P("0.05"),
        summary="NAV premium/discount and liquidity for tokenized real-world assets (Ondo, PAXG).",
        freshness="Near-real-time snapshot; see the timestamp in the response.",
        inputs="token_id (optional): a single RWA token",
        variants=(("token_id", "when `token_id` is provided", "/v1/rwa/tokens/{token_id}"),),
    ),
    RdxTool(
        name="get_dex_stablecoin_arbitrage",
        category=MARKET,
        service="dex",
        path="/v1/dex/arbitrage",
        price_usdc=_P("0.05"),
        summary="Cross-chain USDC/USDT de-peg detection and DEX routes.",
        freshness="Near-real-time snapshot; see the timestamp in the response.",
        inputs="chain (optional): chain slug",
        variants=(("chain", "when `chain` is provided", "/v1/dex/chain/{chain}"),),
    ),
    RdxTool(
        name="get_funding_rate_arbitrage",
        category=MARKET,
        service="funding",
        path="/v1/funding/arbitrage",
        price_usdc=_P("0.05"),
        summary=(
            "Ranked cross-venue perpetual funding-rate arbitrage for ~120 coins on Binance, Bybit, OKX, Bitget, "
            "Gate, Hyperliquid and dYdX: net of fees and adverse basis, history-checked signal, risk flags, "
            "contract symbol and next funding per leg, plus a weak-signal watchlist."
        ),
        freshness="Refreshed about every 15 minutes; see generated_at in the response.",
        inputs=(
            "all optional: limit (1-50, default 10), coins (CSV tickers), venues (CSV, 2+ of binance, bybit, okx, "
            "bitget, gate, hyperliquid, dydx), min_apr, fee_bps (0-100 per fill, default venue VIP0 taker), "
            "hold_hours (1-720, default 72), watchlist (0-20, default 3), include (markets, data, legs, venues, "
            "units or all)"
        ),
    ),
    RdxTool(
        name="get_expired_domains_alpha",
        category=MARKET,
        service="domains",
        path="/v1/domains/alpha",
        price_usdc=_P("0.02"),
        summary="AI-scored high-value pending-delete (expiring) domains.",
        freshness="Periodically refreshed list; see the timestamp in the response.",
        inputs="none",
    ),
    # --- Web3 Security & Infrastructure -----------------------------------
    RdxTool(
        name="score_web3_wallet_intelligence",
        category=WEB3,
        service="wallet-intel",
        path="/v1/wallet/score",
        price_usdc=_P("0.01"),
        summary="Base/ETH balance, transaction history, Sybil risk and persona trust score for a wallet.",
        freshness="On-chain data as of request time (near real-time).",
        inputs="address: EVM (0x...) or Solana wallet address",
    ),
    RdxTool(
        name="get_cross_chain_gas_and_mev_oracle",
        category=WEB3,
        service="gas",
        path="/v1/gas/oracle",
        price_usdc=_P("0.01"),
        summary="Gas prices and MEV risk for Base, Arbitrum, Optimism, Solana and Ethereum.",
        freshness="Cached near-real-time snapshot; see the timestamp in the response.",
        inputs="chain (optional): chain slug such as 'base', 'arbitrum', 'optimism', 'solana', 'ethereum'",
        variants=(("chain", "when `chain` is provided", "/v1/gas/chain/{chain}"),),
    ),
    RdxTool(
        name="audit_smart_contract_security",
        category=WEB3,
        service="security",
        path="/v1/security/trending-audits",
        price_usdc=_P("0.02"),
        summary=(
            "Honeypot and rug-pull scanner for tokens on Ethereum, BNB Chain, Base, Arbitrum, Solana and other major EVM chains; "
            "without an address it returns the trending audits."
        ),
        freshness="Results from the latest scan cycle; see the timestamp in the response.",
        inputs="contract_address (optional): EVM (0x...) or Solana token address",
        variants=(("contract_address", "when `contract_address` is provided", "/v1/security/token/{contract_address}"),),
    ),
    RdxTool(
        name="get_token_rug_forensics",
        category=WEB3,
        service="signals",
        path="/v1/risk/token-forensics",
        price_usdc=_P("0.02"),
        summary=(
            "Rug-pull risk score of a DEX token on first sight, what was later observed in its pools, liquidity "
            "pattern and holder trend, from a stored dataset."
        ),
        freshness=(
            "Stored dataset, not a live scan: a sample of new tokens is added about once a day (none on BSC), and "
            "tokens first seen after 30 December 2026 have no observed outcome. risk_score is null for tokens too small or "
            "short-lived to judge (still charged). Read data_as_of. For a current scan use audit_smart_contract_security."
        ),
        inputs="network: 'solana', 'bsc', 'base', 'eth' or 'arbitrum'; token: token contract address",
    ),
    RdxTool(
        name="get_wallet_smart_money_score",
        category=WEB3,
        service="signals",
        path="/v1/wallets/smart-money-score",
        price_usdc=_P("0.01"),
        summary="0-100 smart-money score, win rate and profit tier of a tracked trading wallet; monthly PnL history for EVM wallets.",
        freshness="Stored dataset: scores date from 27 December 2026 and are not updated. Read data_as_of.",
        inputs="wallet: EVM (0x...) or Solana wallet address",
    ),
    RdxTool(
        name="get_institutional_crypto_holdings",
        category=WEB3,
        service="signals",
        path="/v1/treasury/institutional-holdings",
        price_usdc=_P("0.02"),
        summary="Crypto that companies and governments disclosed: portfolio weights and buys and sells, by entity or by coin.",
        freshness=(
            "Stored dataset of disclosures, often reported late. Only bitcoin, ethereum and solana holdings are "
            "refreshed, and only while the source allows it. Read data_as_of and the as_of of each row."
        ),
        inputs="entity (optional): entity id such as 'strategy'; coin (optional): coin id such as 'bitcoin'; limit (optional): 1-500, default 100; without entity and coin, 500 lists every entity",
    ),
    RdxTool(
        name="get_depin_gpu_compute_prices",
        category=WEB3,
        service="compute",
        path="/v1/compute/gpu-prices",
        price_usdc=_P("0.02"),
        summary="DePIN GPU compute prices (H100, A100, RTX 4090) across io.net, Akash and Render.",
        freshness="Periodically refreshed marketplace snapshot; see the timestamp in the response.",
        inputs="none",
    ),
    # --- AI & Web Utilities -----------------------------------------------
    RdxTool(
        name="extract_clean_web_markdown",
        category=UTILITIES,
        service="reader",
        path="/v1/reader/extract",
        price_usdc=_P("0.005"),
        summary="Converts any public webpage into clean, LLM-ready Markdown.",
        freshness="Fetched live at request time.",
        inputs="url: http(s) page to convert",
    ),
    RdxTool(
        name="audit_package_dependency",
        category=UTILITIES,
        service="deps",
        path="/v1/deps/audit",
        price_usdc=_P("0.005"),
        summary="Checks a package for known CVEs via Google OSV.dev and reports the latest registry version.",
        freshness="Live lookup against OSV.dev and the package registry at request time.",
        inputs="ecosystem (default 'PyPI'), package (default 'fastapi'), version (optional)",
    ),
    RdxTool(
        name="evaluate_math_or_quant_expression",
        category=UTILITIES,
        service="sandbox",
        path="/v1/sandbox/eval",
        price_usdc=_P("0.002"),
        summary="Deterministic SymPy/NumPy math coprocessor for exact and numeric expressions.",
        freshness="Computed on demand (deterministic, no staleness).",
        inputs="expression, precision (default 12)",
    ),
    RdxTool(
        name="calculate_quant_finance_model",
        category=UTILITIES,
        service="sandbox",
        path="/v1/sandbox/quant",
        price_usdc=_P("0.002"),
        summary=(
            "Quant finance calculators: Kelly Criterion, AMM slippage, compound APY, Black-Scholes and "
            "binomial options, impermanent loss, value at risk and NPV/IRR."
        ),
        freshness="Computed on demand (deterministic, no staleness).",
        inputs=(
            "calc_type and params (object). Required params: kelly_criterion win_prob, win_loss_ratio, "
            "bankroll_usd; amm_slippage amount_in, reserve_in, reserve_out; compound_apy apr_pct, "
            "compounds_per_year; options_black_scholes / options_binomial spot_price, strike_price, "
            "time_to_expiry_years, risk_free_rate, volatility, option_type (call or put); "
            "impermanent_loss price_ratio; value_at_risk portfolio_value_usd and exactly one of "
            "daily_volatility_pct or annual_volatility_pct; npv_irr cash_flows, discount_rate_pct. "
            "_pct inputs are percentages (12 = 12%); option rate and volatility are decimals (0.05 = 5%). "
            "Also (inputs: free GET https://sandbox.rdxdata.xyz/v1/calc-types): options_implied_volatility, perp_liquidation_price, position_sizing, loan_amortization, portfolio_metrics, concentrated_liquidity, stableswap_slippage."
        ),
        method="POST",
    ),
    RdxTool(
        name="verify_citation_or_url",
        category=UTILITIES,
        service="verify",
        path="/v1/verify/source",
        price_usdc=_P("0.01"),
        summary="Anti-hallucination grounding: URL liveness plus Crossref/Wikipedia citation checks.",
        freshness="Checked live at request time.",
        inputs="url, query and/or doi (at least one)",
    ),
    RdxTool(
        name="check_product_price_and_stock",
        category=UTILITIES,
        service="price-watch",
        path="/v1/price/check",
        price_usdc=_P("0.01"),
        summary="Real-time price and stock/inventory from Schema.org and OpenGraph product data.",
        freshness="Fetched live at request time.",
        inputs="url: product page",
    ),
    RdxTool(
        name="get_llm_cost_routing_recommendations",
        category=UTILITIES,
        service="llm-router",
        path="/v1/router/recommendations",
        price_usdc=_P("0.01"),
        summary="The cheapest high-performing LLM for each task type.",
        freshness="Periodically refreshed benchmark and pricing snapshot.",
        inputs="task_type (optional): e.g. 'coding', 'summarization'",
        variants=(("task_type", "when `task_type` is provided", "/v1/router/task/{task_type}"),),
    ),
    RdxTool(
        name="audit_domain_trust_and_ssl",
        category=UTILITIES,
        service="domain-trust",
        path="/v1/domain/trust",
        price_usdc=_P("0.005"),
        summary="Domain trust check: RDAP domain age, TLS/SSL certificate validity, SPF/DMARC records and URLhaus anti-phishing status.",
        freshness="Checked on demand (RDAP, TLS, DNS and URLhaus); see the timestamp in the response.",
        inputs="domain: hostname such as 'example.com' (a full URL is reduced to its hostname)",
    ),
    RdxTool(
        name="parse_remote_pdf_document",
        category=UTILITIES,
        service="doc-parse",
        path="/v1/doc/parse-pdf",
        price_usdc=_P("0.01"),
        summary=(
            "Page-by-page text and metadata (title, author, page count, word count, estimated tokens) "
            "from any public PDF URL (15 MB limit)."
        ),
        freshness="Fetched and parsed on demand; results may be cached for up to 24 hours per URL.",
        inputs="url: public PDF address, max_pages (int, default 30, range 1-100)",
    ),
    # --- Commodities & Travel ---------------------------------------------
    RdxTool(
        name="get_global_coffee_commodities",
        category=COMMODITIES,
        service="coffee",
        path="/v1/coffee/global",
        price_usdc=_P("0.01"),
        summary="Arabica and Robusta prices plus Vietnam farmgate prices (VND/kg).",
        freshness="Periodically refreshed commodity snapshot (not tick-by-tick).",
        inputs="region: 'global' (default) or 'vietnam'",
        variants=(("vietnam", "when `region` is 'vietnam'", "/v1/coffee/vietnam"),),
    ),
    RdxTool(
        name="get_commodity_prices_and_spreads",
        category=COMMODITIES,
        service="commodity",
        path="/v1/commodity/prices",
        price_usdc=_P("0.01"),
        summary=(
            "WTI, Brent, natural gas, gold, silver and copper: live perpetual prices, official EIA spot prices, "
            "Brent-WTI, 3-2-1 crack and gold/silver spreads, US inventories and CFTC fund positioning."
        ),
        freshness=(
            "Live prices are normally under a minute old, around the clock; EIA and CFTC figures are published "
            "days later. Every figure has its own as_of."
        ),
        inputs="symbols (optional): comma-separated from WTI, BRENT, NATGAS, GOLD, SILVER, COPPER; group (optional): 'energy' or 'metals'",
    ),
    RdxTool(
        name="get_travel_flash_deals",
        category=COMMODITIES,
        service="travel",
        path="/v1/travel/flash-deals",
        price_usdc=_P("0.05"),
        summary="Flight error fares and hotel flash discounts.",
        freshness="Periodically refreshed; deals can expire within hours.",
        inputs="region (optional): region slug",
        variants=(("region", "when `region` is provided", "/v1/travel/region/{region}"),),
    ),
)

BY_NAME: dict[str, RdxTool] = {tool.name: tool for tool in TOOLS}


def service_count() -> int:
    return len({tool.service for tool in TOOLS})


def build_catalog() -> dict[str, Any]:
    """Return the free, machine-readable directory used by ``list_rdx_catalog``."""
    prices = [tool.price_usdc for tool in TOOLS]
    return {
        "network": "RDX Data Network",
        "homepage": f"https://{ROOT_DOMAIN}",
        "tool_count": len(TOOLS),
        "service_count": service_count(),
        "currency": "USDC",
        "price_range_usdc_per_call": {
            "min": format(min(prices), "f"),
            "max": format(max(prices), "f"),
        },
        "free_tier": (
            "get_crypto_market_pulse is free with a Skyfire KYA token, and some services "
            "(for example macro-fx, doc-parse and gas) return a free preview to KYA tokens: "
            "set RDX_SKYFIRE_TOKEN_TYPE=kya to request previews. "
            "list_rdx_catalog is always free."
        ),
        "categories": [
            {
                "name": category,
                "tools": [tool.to_dict() for tool in TOOLS if tool.category == category],
            }
            for category in CATEGORIES
        ],
    }
