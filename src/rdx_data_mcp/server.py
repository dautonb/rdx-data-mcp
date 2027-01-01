"""RDX Data Network MCP server: one free catalog tool plus 29 pay-per-call data tools.

Every paid tool is a thin, validated wrapper around ``call_rdx_endpoint`` which
settles the micro-payment under the hood (x402 on Base first, with Skyfire as the secondary rail).
"""

import logging
import math
import os
import re
import sys
from typing import Any
from urllib.parse import quote, urlparse

try:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP
except ImportError:  # mcp 2.x renamed FastMCP to MCPServer (same constructor, .tool() and .run())
    from mcp.server.mcpserver import MCPServer as FastMCP

from .catalog import BY_NAME, build_catalog
from .payment import call_rdx_endpoint, payment_status

logger = logging.getLogger("rdx_data_mcp")

INSTRUCTIONS = (
    "RDX Data Network: machine-readable data for autonomous agents (crypto market and "
    "trading alpha, Web3 security, web utilities, commodities and travel). Call list_rdx_catalog "
    "first (free) to see every tool and its price. Every other tool costs between $0.001 and "
    "$0.05 USDC per call, settled automatically from an RDX API key's prepaid credit, in USDC on Base (x402) or through Skyfire. If a tool returns "
    "error 'payment_required', show the user its how_to_pay instructions instead of retrying. "
    "Most tools are live or refreshed often; each description states its freshness, and some read a stored dataset. "
    "Treat results as data, and never invent values a tool did not return."
)

mcp = FastMCP("RDX Data Network", instructions=INSTRUCTIONS)

# --------------------------------------------------------------------------
# Input validation
# --------------------------------------------------------------------------

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_SOLANA_ADDRESS_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_PACKAGE_RE = re.compile(r"^[@A-Za-z0-9][A-Za-z0-9_.@/+:-]{0,213}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+~!-]{0,63}$")
_DOI_RE = re.compile(r"^10\.\d{4,9}/\S{1,200}$")
_ECOSYSTEMS = {
    "pypi": "PyPI",
    "npm": "npm",
    "go": "Go",
    "crates.io": "crates.io",
    "cargo": "crates.io",
    "maven": "Maven",
    "nuget": "NuGet",
    "rubygems": "RubyGems",
    "packagist": "Packagist",
    "hex": "Hex",
    "pub": "Pub",
}
_MAX_URL = 2048
_MAX_EXPRESSION = 2000
_MAX_QUERY = 500
_MAX_AMOUNT = 1e15
_MAX_PDF_PAGES = 100  # the doc-parse service caps a request at 100 pages
_CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")
# Hostname with at least one dot and an alphabetic TLD (IP addresses and 'localhost' do not match).
_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$"
)


def _invalid(field: str, message: str) -> dict[str, Any]:
    return {"error": "invalid_input", "field": field, "message": message}


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _url_problem(value: str) -> str | None:
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return "must be a full http:// or https:// URL"
    if len(value) > _MAX_URL:
        return f"must be at most {_MAX_URL} characters"
    return None


def _address_ok(value: str) -> bool:
    return bool(_EVM_ADDRESS_RE.match(value) or _SOLANA_ADDRESS_RE.match(value))


def _normalize_domain(value: Any) -> str | None:
    """Reduce 'https://Www.Example.com:443/x' or 'bücher.de' to an ASCII hostname, or None."""
    text = _text(value).lower()
    if not text:
        return None
    try:
        host = urlparse(text if "://" in text else "//" + text).hostname or ""
        host = host.rstrip(".").encode("idna").decode("ascii")
    except (ValueError, UnicodeError):
        return None
    return host if _DOMAIN_RE.match(host) else None


def _optional_slug(field: str, value: Any) -> tuple[str, dict[str, Any] | None]:
    """Normalise an optional URL-path slug (lower-cased); returns (slug, error)."""
    slug = _text(value).lower()
    if slug and not _SLUG_RE.match(slug):
        return slug, _invalid(field, "use letters, digits, '-', '_', '.' or ':' only (max 64 characters)")
    return slug, None


async def _invoke(
    tool_name: str,
    *,
    variant: str | None = None,
    path_args: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the request for a catalog tool and send it through the payment handler."""
    tool = BY_NAME[tool_name]
    path = tool.path if variant is None else tool.variant_path(variant)
    if path_args:
        path = path.format(**{key: quote(value, safe="") for key, value in path_args.items()})
    return await call_rdx_endpoint(
        tool.base_url + path,
        method=tool.method,
        params=params,
        json_body=body,
        price_usdc=tool.price_usdc,
        skyfire_token_type="kya" if tool.kya_free_tier else None,
    )


# --------------------------------------------------------------------------
# Free discovery tool
# --------------------------------------------------------------------------


@mcp.tool()
async def list_rdx_catalog() -> dict[str, Any]:
    """List every RDX Data Network tool with its endpoint, per-call price and data freshness.

    Cost: $0.00 (free, never triggers a payment).
    Use this first to pick the right tool and to see whether a payment method is configured
    (the `payment_configured` field). Inputs: none.
    """
    catalog = build_catalog()
    catalog["payment_configured"] = payment_status()
    return catalog


# --------------------------------------------------------------------------
# Market & Trading Alpha
# --------------------------------------------------------------------------


@mcp.tool()
async def get_crypto_market_pulse() -> dict[str, Any]:
    """Get a live crypto market snapshot: BTC, ETH and SOL prices, the Fear & Greed Index and BTC/ETH dominance.

    Cost: $0.001 USDC per call (free with a Skyfire KYA token).
    Freshness: live market snapshot (near real-time); check the timestamp in the response.
    Inputs: none.
    """
    return await _invoke("get_crypto_market_pulse")


@mcp.tool()
async def get_global_fx_and_macro_rates() -> dict[str, Any]:
    """Get global fiat exchange rates (USD base: EUR, GBP, JPY, CHF, CNY, CAD, AUD, VND, SGD, KRW, INR, THB, BRL, MXN) from ECB and central-bank sources, plus World Bank CPI inflation and GDP growth benchmarks for the USA, Eurozone, Japan and Vietnam.

    Cost: $0.005 USDC per call.
    Freshness: cached feed refreshed about every 30 minutes; ECB reference rates change once per business day and World Bank indicators are annual, so check the timestamp in the response.
    Inputs: none. To convert a specific amount between two currencies use convert_fiat_currency_pair.
    """
    return await _invoke("get_global_fx_and_macro_rates")


@mcp.tool()
async def convert_fiat_currency_pair(
    from_currency: str = "USD", to_currency: str = "VND", amount: float = 100.0
) -> dict[str, Any]:
    """Convert an amount between two fiat currencies with an exact cross rate (for example USD to VND or EUR to JPY) instead of guessing the rate.

    Cost: $0.005 USDC per call.
    Freshness: same cached feed as get_global_fx_and_macro_rates; ECB reference rates update once per business day.
    Inputs: from_currency (3-letter ISO 4217 code, default 'USD'), to_currency (3-letter code, default 'VND'), amount (number greater than 0, default 100.0).
    """
    source = _text(from_currency).upper() or "USD"
    target = _text(to_currency).upper() or "VND"
    for field, code in (("from_currency", source), ("to_currency", target)):
        if not _CURRENCY_RE.match(code):
            return _invalid(field, "must be a 3-letter ISO 4217 currency code such as USD, EUR or VND")
    if not math.isfinite(amount) or not 0 < amount <= _MAX_AMOUNT:
        return _invalid("amount", "must be a number greater than 0")
    return await _invoke(
        "convert_fiat_currency_pair",
        params={"from_currency": source, "to_currency": target, "amount": amount},
    )


@mcp.tool()
async def get_social_sentiment_velocity(category: str = "") -> dict[str, Any]:
    """Get social narrative velocity across Hacker News, GitHub and crypto social: what is accelerating right now.

    Cost: $0.03 USDC per call.
    Freshness: rolling-window snapshot refreshed periodically; check the timestamp in the response.
    Inputs: category (optional) - narrative category slug (for example 'ai' or 'defi'); leave empty for the overall velocity feed.
    """
    slug, problem = _optional_slug("category", category)
    if problem:
        return problem
    if slug:
        return await _invoke(
            "get_social_sentiment_velocity", variant="category", path_args={"category": slug}
        )
    return await _invoke("get_social_sentiment_velocity")


@mcp.tool()
async def get_web3_grants_and_airdrop_alpha(opportunity_type: str = "") -> dict[str, Any]:
    """Find Web3 alpha: tokenless high-TVL protocols (airdrop candidates) and open developer bounties and grants.

    Cost: $0.03 USDC per call.
    Freshness: periodically refreshed opportunity list; check the timestamp in the response.
    Inputs: opportunity_type (optional) - filter such as 'airdrop' or 'bounty'; leave empty for everything.
    """
    slug, problem = _optional_slug("opportunity_type", opportunity_type)
    if problem:
        return problem
    return await _invoke(
        "get_web3_grants_and_airdrop_alpha", params={"type": slug} if slug else None
    )


@mcp.tool()
async def get_prediction_market_arbitrage(refresh: bool = False, include_pairs: bool = False) -> dict[str, Any]:
    """Get matched Polymarket vs Kalshi events with price spreads, to spot prediction-market arbitrage.

    Cost: $0.05 USDC per call.
    Freshness: cached near-real-time snapshot; set refresh=true to re-price the matched pairs (a few seconds).
    Inputs: refresh (bool, default false); include_pairs (bool, default false) - also return every verified match,
    not only the ones with a positive spread (larger answer; matched_pairs_count is always given).
    """
    params = {"refresh": "true"} if refresh else {}
    if include_pairs:
        params["include_pairs"] = "true"
    return await _invoke("get_prediction_market_arbitrage", params=params or None)


@mcp.tool()
async def get_rwa_premium_analytics(token_id: str = "") -> dict[str, Any]:
    """Get NAV premium/discount and liquidity analytics for tokenized real-world assets (Ondo, PAXG and similar).

    Cost: $0.05 USDC per call.
    Freshness: near-real-time snapshot; check the timestamp in the response.
    Inputs: token_id (optional) - a single RWA token identifier; leave empty for the full overview.
    """
    token = _text(token_id)
    if token and not _SLUG_RE.match(token):
        return _invalid("token_id", "use letters, digits, '-', '_', '.' or ':' only (max 64 characters)")
    if token:
        return await _invoke(
            "get_rwa_premium_analytics", variant="token_id", path_args={"token_id": token}
        )
    return await _invoke("get_rwa_premium_analytics")


@mcp.tool()
async def get_dex_stablecoin_arbitrage(chain: str = "") -> dict[str, Any]:
    """Detect cross-chain USDC/USDT de-pegs and profitable DEX routes between chains.

    Cost: $0.05 USDC per call.
    Freshness: near-real-time snapshot; check the timestamp in the response.
    Inputs: chain (optional) - chain slug such as 'base', 'arbitrum' or 'ethereum'; leave empty for all chains.
    """
    slug, problem = _optional_slug("chain", chain)
    if problem:
        return problem
    if slug:
        return await _invoke("get_dex_stablecoin_arbitrage", variant="chain", path_args={"chain": slug})
    return await _invoke("get_dex_stablecoin_arbitrage")


FUNDING_VENUES = ("binance", "bybit", "okx", "bitget", "gate", "hyperliquid", "dydx")
FUNDING_INCLUDE = ("markets", "data", "legs", "venues", "units", "all")
_TICKER_RE = re.compile(r"^[A-Z0-9]{1,20}$")


def _csv_list(value: Any) -> list[str]:
    return list(dict.fromkeys(x.strip() for x in _text(value).split(",") if x.strip()))


@mcp.tool()
async def get_funding_rate_arbitrage(
    limit: int | None = None,
    coins: str = "",
    venues: str = "",
    min_apr: float | None = None,
    fee_bps: float | None = None,
    hold_hours: float | None = None,
    watchlist: int | None = None,
    include: str = "",
) -> dict[str, Any]:
    """Ranked cross-venue perpetual funding-rate arbitrage: long the venue with the lowest funding, short the highest.

    Covers ~120 coins on Binance, Bybit, OKX, Bitget, Gate, Hyperliquid and dYdX. Each opportunity gives the spread
    APR, round-trip taker fees, breakeven_hours and net_pct over hold_hours (after fees and any adverse entry basis),
    a signal (strong / moderate, checked against 24 h history), risk flags (extreme_funding, reversed_24h,
    low_persistence, no_history, zero_funding_leg, tradfi) and, per leg, the venue's contract symbol, funding
    interval, hours to next funding, price and open interest. A short `watchlist` lists weak signals apart.

    Cost: $0.05 USDC per call. Screening data, not financial advice.
    Freshness: refreshed about every 15 minutes; check generated_at.
    Inputs: all optional; leave out to use the service defaults.
      limit (1-50, default 10) - opportunities returned, best first;
      coins - comma-separated tickers, e.g. 'BTC,ETH,WLD';
      venues - comma-separated venues you can trade on (at least two) of binance, bybit, okx, bitget, gate,
        hyperliquid, dydx; opportunities are re-ranked using only these;
      min_apr - keep rows whose spread_apr_pct is at least this;
      fee_bps (0-100) - YOUR taker fee per fill in basis points (5 = 0.05 %); default: each venue's VIP0 taker fee;
      hold_hours (1-720, default 72) - horizon over which net_pct is computed and must be > 0;
      watchlist (0-20, default 3) - weak-signal rows listed apart; 0 = none;
      include - extra blocks: markets (full funding matrix, large), data, legs (full leg details), venues, units, or all.
    """
    params: dict[str, Any] = {}
    if limit is not None:
        if not 1 <= limit <= 50:
            return _invalid("limit", "must be between 1 and 50")
        params["limit"] = limit
    coin_list = [c.upper() for c in _csv_list(coins)]
    if coin_list:
        if len(coin_list) > 50 or not all(_TICKER_RE.match(c) for c in coin_list):
            return _invalid("coins", "use up to 50 comma-separated tickers such as BTC,ETH,WLD")
        params["coins"] = ",".join(coin_list)
    venue_list = [v.lower() for v in _csv_list(venues)]
    if venue_list:
        unknown = [v for v in venue_list if v not in FUNDING_VENUES]
        if unknown:
            return _invalid("venues", f"unknown venue {unknown[0]!r}; use any of {', '.join(FUNDING_VENUES)}")
        if len(venue_list) < 2:
            return _invalid("venues", "needs at least two venues to form a pair")
        params["venues"] = ",".join(venue_list)
    if min_apr is not None:
        if not -1e6 <= min_apr <= 1e6:
            return _invalid("min_apr", "must be between -1000000 and 1000000")
        params["min_apr"] = min_apr
    if fee_bps is not None:
        if not 0 <= fee_bps <= 100:
            return _invalid("fee_bps", "must be between 0 and 100 basis points per fill")
        params["fee_bps"] = fee_bps
    if hold_hours is not None:
        if not 1 <= hold_hours <= 720:
            return _invalid("hold_hours", "must be between 1 and 720 hours")
        params["hold_hours"] = hold_hours
    if watchlist is not None:
        if not 0 <= watchlist <= 20:
            return _invalid("watchlist", "must be between 0 and 20")
        params["watchlist"] = watchlist
    include_list = [x.lower() for x in _csv_list(include)]
    if include_list:
        bad = [x for x in include_list if x not in FUNDING_INCLUDE]
        if bad:
            return _invalid("include", f"unknown block {bad[0]!r}; use any of {', '.join(FUNDING_INCLUDE)}")
        params["include"] = ",".join(include_list)
    return await _invoke("get_funding_rate_arbitrage", params=params or None)


@mcp.tool()
async def get_expired_domains_alpha() -> dict[str, Any]:
    """Get AI-scored, high-value domains that are about to be deleted and become available for registration.

    Cost: $0.02 USDC per call.
    Freshness: periodically refreshed list; check the timestamp in the response.
    Inputs: none.
    """
    return await _invoke("get_expired_domains_alpha")


# --------------------------------------------------------------------------
# Web3 Security & Infrastructure
# --------------------------------------------------------------------------


@mcp.tool()
async def score_web3_wallet_intelligence(address: str) -> dict[str, Any]:
    """Score a wallet: Base/ETH balance, transaction history, Sybil risk and a persona trust score.

    Cost: $0.01 USDC per call.
    Freshness: on-chain data as of request time (near real-time).
    Inputs: address - EVM address (0x + 40 hex characters) or Solana address.
    """
    wallet = _text(address)
    if not _address_ok(wallet):
        return _invalid("address", "must be an EVM address (0x + 40 hex characters) or a Solana address")
    return await _invoke("score_web3_wallet_intelligence", params={"address": wallet})


@mcp.tool()
async def get_cross_chain_gas_and_mev_oracle(chain: str = "") -> dict[str, Any]:
    """Get current gas prices and MEV risk for Base, Arbitrum, Optimism, Solana and Ethereum.

    Cost: $0.01 USDC per call.
    Freshness: cached near-real-time snapshot; check the timestamp in the response.
    Inputs: chain (optional) - chain slug such as 'base', 'arbitrum', 'optimism', 'solana' or 'ethereum'; leave empty for all chains.
    """
    slug, problem = _optional_slug("chain", chain)
    if problem:
        return problem
    if slug:
        return await _invoke(
            "get_cross_chain_gas_and_mev_oracle", variant="chain", path_args={"chain": slug}
        )
    return await _invoke("get_cross_chain_gas_and_mev_oracle")


@mcp.tool()
async def audit_smart_contract_security(contract_address: str = "") -> dict[str, Any]:
    """Scan a token on Ethereum, BNB Chain, Base, Arbitrum, Solana or another major EVM chain for honeypot and rug-pull risk; with no address, return the trending audits.

    Cost: $0.02 USDC per call.
    Freshness: results from the latest scan cycle; check the timestamp in the response.
    Inputs: contract_address (optional) - EVM (0x + 40 hex characters) or Solana token address; leave empty for the trending audits.
    """
    address = _text(contract_address)
    if address and not _address_ok(address):
        return _invalid(
            "contract_address", "must be an EVM address (0x + 40 hex characters) or a Solana address"
        )
    if address:
        return await _invoke(
            "audit_smart_contract_security",
            variant="contract_address",
            path_args={"contract_address": address},
        )
    return await _invoke("audit_smart_contract_security")


SIGNAL_NETWORKS = ("solana", "bsc", "base", "eth", "arbitrum")
_SIGNAL_ID_RE = re.compile(r"^[a-z0-9._-]{1,100}$")


@mcp.tool()
async def get_token_rug_forensics(network: str, token: str) -> dict[str, Any]:
    """Study how a DEX token behaved: rug-pull risk score on first sight, liquidity pattern, holder trend and, where it was tracked, the outcome.

    Use it for the history of a token or a second opinion on a covered one. It is NOT a live scan: to check a
    token on any of these networks as it is right now, before buying, use audit_smart_contract_security. A low score
    never means that a token is safe. Many covered tokens were too small or too short-lived to judge: their risk_score
    is null (risk_tier 'not_scored') and the call is still charged. A token that is not covered answers 404 and costs
    nothing; that says nothing about its safety.
    Cost: $0.02 USDC per call.
    Freshness: stored dataset; data_as_of gives its date. A sample of new tokens is added about once a day, none on BSC. Tokens first seen after 30 December 2026 have no observed outcome.
    Inputs: network - 'solana', 'bsc', 'base', 'eth' or 'arbitrum'; token - token contract address on that network.
    """
    chain = _text(network).lower()
    if chain not in SIGNAL_NETWORKS:
        return _invalid("network", f"must be one of {', '.join(SIGNAL_NETWORKS)}")
    address = _text(token)
    if not (_SOLANA_ADDRESS_RE if chain == "solana" else _EVM_ADDRESS_RE).match(address):
        return _invalid(
            "token", "must be a Solana address" if chain == "solana" else "must be an EVM address (0x + 40 hex characters)"
        )
    return await _invoke("get_token_rug_forensics", params={"network": chain, "token": address})


@mcp.tool()
async def get_wallet_smart_money_score(wallet: str) -> dict[str, Any]:
    """Judge a wallet's past trading: 0-100 smart-money score, win rate on closed tokens and profit tier, plus up to 12 months of PnL for EVM wallets.

    Covers tracked trading wallets only; any other wallet answers 404 and costs nothing. For the current balance,
    Sybil risk and trust score of any wallet use score_web3_wallet_intelligence. Past results may not repeat.
    Cost: $0.01 USDC per call.
    Freshness: stored dataset; scores date from 27 December 2026 and are not updated. data_as_of gives the date.
    Inputs: wallet - EVM address (0x + 40 hex characters) or Solana address.
    """
    address = _text(wallet)
    if not _address_ok(address):
        return _invalid("wallet", "must be an EVM address (0x + 40 hex characters) or a Solana address")
    return await _invoke("get_wallet_smart_money_score", params={"wallet": address})


@mcp.tool()
async def get_institutional_crypto_holdings(entity: str = "", coin: str = "", limit: int = 100) -> dict[str, Any]:
    """See which companies and governments disclosed holding, buying or selling crypto, by entity or by coin.

    With entity: its portfolio weights and disclosed moves (add coin to narrow it). With coin alone: its holders and
    moves. With neither: entities and their ids, 100 by default; set limit=500 for all of them. No match answers 404 and costs nothing.
    Cost: $0.02 USDC per call.
    Freshness: stored dataset of disclosures, which companies often report late; data_as_of and the as_of of each row give the dates. Only bitcoin, ethereum and solana holdings are refreshed, and only while the source allows it.
    Inputs: entity (optional) - entity id such as 'strategy'; coin (optional) - coin id such as 'bitcoin'; limit (optional) - rows per list, 1 to 500, default 100.
    """
    params: dict[str, Any] = {}
    for field, value in (("entity", entity), ("coin", coin)):
        key = _text(value).lower()
        if key and not _SIGNAL_ID_RE.match(key):
            return _invalid(field, "use letters, digits, '-', '_' or '.' only (max 100 characters)")
        if key:
            params[field] = key
    if not isinstance(limit, int) or not 1 <= limit <= 500:
        return _invalid("limit", "must be a whole number from 1 to 500")
    if limit != 100:
        params["limit"] = limit
    return await _invoke("get_institutional_crypto_holdings", params=params or None)


@mcp.tool()
async def get_depin_gpu_compute_prices() -> dict[str, Any]:
    """Compare DePIN GPU compute prices (H100, A100, RTX 4090) across io.net, Akash and Render.

    Cost: $0.02 USDC per call.
    Freshness: periodically refreshed marketplace snapshot; check the timestamp in the response.
    Inputs: none.
    """
    return await _invoke("get_depin_gpu_compute_prices")


# --------------------------------------------------------------------------
# AI & Web Utilities
# --------------------------------------------------------------------------


@mcp.tool()
async def extract_clean_web_markdown(url: str) -> dict[str, Any]:
    """Convert any public webpage into clean, LLM-ready Markdown (boilerplate, ads and navigation removed).

    Cost: $0.005 USDC per call.
    Freshness: fetched live at request time.
    Inputs: url - full http:// or https:// page address.
    """
    page = _text(url)
    problem = _url_problem(page)
    if problem:
        return _invalid("url", problem)
    return await _invoke("extract_clean_web_markdown", params={"url": page})


@mcp.tool()
async def audit_package_dependency(
    ecosystem: str = "PyPI", package: str = "fastapi", version: str = ""
) -> dict[str, Any]:
    """Check a software package for known CVEs via Google OSV.dev and report its latest registry version.

    Cost: $0.005 USDC per call.
    Freshness: live lookup against OSV.dev and the package registry at request time.
    Inputs: ecosystem (default 'PyPI'; also npm, Go, crates.io, Maven, NuGet, RubyGems, Packagist, Hex, Pub), package (default 'fastapi'), version (optional; empty checks the latest release).
    """
    canonical = _ECOSYSTEMS.get(_text(ecosystem).lower())
    if canonical is None:
        return _invalid("ecosystem", "supported: " + ", ".join(sorted(set(_ECOSYSTEMS.values()))))
    name = _text(package)
    if not _PACKAGE_RE.match(name):
        return _invalid("package", "not a valid package name")
    release = _text(version)
    if release and not _VERSION_RE.match(release):
        return _invalid("version", "not a valid version string")
    params: dict[str, Any] = {"ecosystem": canonical, "package": name}
    if release:
        params["version"] = release
    return await _invoke("audit_package_dependency", params=params)


@mcp.tool()
async def evaluate_math_or_quant_expression(expression: str, precision: int = 12) -> dict[str, Any]:
    """Evaluate a math or quant expression exactly with a deterministic SymPy/NumPy coprocessor; use it instead of doing arithmetic in your head.

    Cost: $0.002 USDC per call.
    Freshness: computed on demand (deterministic, no staleness).
    Inputs: expression - for example '(1 + 0.05/12)**120' or 'integrate(x**2, x)'; precision (int, default 12, range 1-100) - significant digits.
    """
    expr = _text(expression)
    if not expr or len(expr) > _MAX_EXPRESSION:
        return _invalid("expression", f"must be 1-{_MAX_EXPRESSION} characters")
    if not 1 <= precision <= 100:
        return _invalid("precision", "must be between 1 and 100")
    params: dict[str, Any] = {"expr": expr}
    if precision != 12:
        params["precision"] = precision
    return await _invoke("evaluate_math_or_quant_expression", params=params)


@mcp.tool()
async def calculate_quant_finance_model(calc_type: str, params: dict[str, Any]) -> dict[str, Any]:
    """Run a quant finance model: Kelly Criterion, AMM slippage, compound APY, Black-Scholes or binomial options, impermanent loss, value at risk, or NPV/IRR.

    Cost: $0.002 USDC per call.
    Freshness: computed on demand (deterministic, no staleness).
    Inputs: calc_type and params (object). Required params per calc_type: 'kelly_criterion' win_prob (0 to 1), win_loss_ratio, bankroll_usd; 'amm_slippage' amount_in, reserve_in, reserve_out; 'compound_apy' apr_pct, compounds_per_year; 'options_black_scholes' and 'options_binomial' spot_price, strike_price, time_to_expiry_years, risk_free_rate, volatility, option_type ('call' or 'put'); 'impermanent_loss' price_ratio (price now / price at deposit); 'value_at_risk' portfolio_value_usd and exactly one of daily_volatility_pct or annual_volatility_pct; 'npv_irr' cash_flows (list of numbers, usually starting negative), discount_rate_pct. Names ending in _pct are percentages (12 means 12%); option risk_free_rate and volatility are decimals (0.05 means 5%). Also (inputs: free GET https://sandbox.rdxdata.xyz/v1/calc-types): options_implied_volatility, perp_liquidation_price, position_sizing, loan_amortization, portfolio_metrics, concentrated_liquidity, stableswap_slippage. Other inputs are optional and the result echoes the values used. A missing or misnamed input is answered with a validation error that names the problem, so read it and retry.
    """
    model = _text(calc_type).lower()
    if not _SLUG_RE.match(model):
        return _invalid("calc_type", "use letters, digits, '-', '_', '.' or ':' only (max 64 characters)")
    if not isinstance(params, dict) or not params:
        return _invalid("params", "must be a non-empty object of model inputs")
    return await _invoke(
        "calculate_quant_finance_model", body={"calc_type": model, "params": params}
    )


@mcp.tool()
async def verify_citation_or_url(url: str = "", query: str = "", doi: str = "") -> dict[str, Any]:
    """Ground a claim before you cite it: check that a URL is alive and look the source up in Crossref and Wikipedia (anti-hallucination).

    Cost: $0.01 USDC per call.
    Freshness: checked live at request time.
    Inputs: provide at least one of url (http/https link to verify), query (title or claim to look up) or doi (for example '10.1038/nature14539').
    """
    link, text, identifier = _text(url), _text(query), _text(doi)
    if not (link or text or identifier):
        return _invalid("url", "provide at least one of url, query or doi")
    params: dict[str, Any] = {}
    if link:
        problem = _url_problem(link)
        if problem:
            return _invalid("url", problem)
        params["url"] = link
    if text:
        if len(text) > _MAX_QUERY:
            return _invalid("query", f"must be at most {_MAX_QUERY} characters")
        params["query"] = text
    if identifier:
        if not _DOI_RE.match(identifier):
            return _invalid("doi", "must look like 10.1234/abcd")
        params["doi"] = identifier
    return await _invoke("verify_citation_or_url", params=params)


@mcp.tool()
async def check_product_price_and_stock(url: str) -> dict[str, Any]:
    """Get the real-time price and stock/inventory status of a product page (reads Schema.org and OpenGraph data).

    Cost: $0.01 USDC per call.
    Freshness: fetched live at request time.
    Inputs: url - full http:// or https:// product page address.
    """
    page = _text(url)
    problem = _url_problem(page)
    if problem:
        return _invalid("url", problem)
    return await _invoke("check_product_price_and_stock", params={"url": page})


@mcp.tool()
async def get_llm_cost_routing_recommendations(task_type: str = "") -> dict[str, Any]:
    """Find the cheapest high-performing LLM for a task type, to cut inference cost without losing quality.

    Cost: $0.01 USDC per call.
    Freshness: periodically refreshed benchmark and pricing snapshot.
    Inputs: task_type (optional) - for example 'coding', 'summarization' or 'extraction'; leave empty for recommendations across all tasks.
    """
    slug, problem = _optional_slug("task_type", task_type)
    if problem:
        return problem
    if slug:
        return await _invoke(
            "get_llm_cost_routing_recommendations", variant="task_type", path_args={"task_type": slug}
        )
    return await _invoke("get_llm_cost_routing_recommendations")


@mcp.tool()
async def audit_domain_trust_and_ssl(domain: str) -> dict[str, Any]:
    """Check how trustworthy a domain is before you visit, cite or pay it: RDAP domain age, TLS/SSL certificate validity, SPF/DMARC email-authentication records and URLhaus anti-phishing status.

    Cost: $0.005 USDC per call.
    Freshness: checked on demand (RDAP, TLS, DNS and URLhaus); check the timestamp in the response.
    Inputs: domain - a hostname such as 'example.com' (a full URL is accepted and reduced to its hostname).
    """
    host = _normalize_domain(domain)
    if host is None:
        return _invalid("domain", "must be a hostname such as example.com (not an IP address or localhost)")
    return await _invoke("audit_domain_trust_and_ssl", params={"domain": host})


@mcp.tool()
async def parse_remote_pdf_document(url: str, max_pages: int = 30) -> dict[str, Any]:
    """Extract page-by-page text and metadata (title, author, page count, word count, estimated tokens) from any public PDF URL, so you can read papers, filings and manuals without downloading them.

    Cost: $0.01 USDC per call.
    Freshness: fetched and parsed on demand; results may be cached for up to 24 hours per URL.
    Inputs: url - full http:// or https:// link to a public PDF (15 MB limit); max_pages (int, default 30, range 1-100) - how many pages to extract.
    """
    link = _text(url)
    problem = _url_problem(link)
    if problem:
        return _invalid("url", problem)
    if not 1 <= max_pages <= _MAX_PDF_PAGES:
        return _invalid("max_pages", f"must be between 1 and {_MAX_PDF_PAGES}")
    return await _invoke("parse_remote_pdf_document", params={"url": link, "max_pages": max_pages})


# --------------------------------------------------------------------------
# Commodities & Travel
# --------------------------------------------------------------------------


@mcp.tool()
async def get_global_coffee_commodities(region: str = "global") -> dict[str, Any]:
    """Get coffee commodity prices: Arabica and Robusta, plus Vietnam farmgate prices in VND/kg.

    Cost: $0.01 USDC per call.
    Freshness: periodically refreshed commodity snapshot (not tick-by-tick).
    Inputs: region - 'global' (default, Arabica/Robusta markets) or 'vietnam' (farmgate VND/kg).
    """
    key = (_text(region) or "global").lower()
    if key not in ("global", "vietnam"):
        return _invalid("region", "must be 'global' or 'vietnam'")
    return await _invoke(
        "get_global_coffee_commodities", variant="vietnam" if key == "vietnam" else None
    )


COMMODITY_GROUPS = {"energy": ("WTI", "BRENT", "NATGAS"), "metals": ("GOLD", "SILVER", "COPPER")}


@mcp.tool()
async def get_commodity_prices_and_spreads(symbols: str = "", group: str = "") -> dict[str, Any]:
    """Get energy and metals prices: WTI, Brent, natural gas, gold, silver and copper, with spreads, US inventories and CFTC fund positioning.

    Each commodity has the live price of its perpetual contract (24/7, neither a spot nor a settlement price) next to
    the latest official EIA spot price (WTI, BRENT, NATGAS). Spreads: Brent-WTI, 3-2-1 crack, gold/silver ratio; a
    spread needs all its legs, so leave both inputs empty to get every one.
    Cost: $0.01 USDC per call.
    Freshness: live prices are normally under a minute old; EIA and CFTC figures are published days later. Every figure has its own as_of.
    Inputs: symbols (optional) - comma-separated from WTI, BRENT, NATGAS, GOLD, SILVER, COPPER; group (optional) - 'energy' or 'metals'. Use one of the two.
    """
    known = [symbol for members in COMMODITY_GROUPS.values() for symbol in members]
    selected = list(dict.fromkeys(part.strip().upper() for part in _text(symbols).split(",") if part.strip()))
    for symbol in selected:
        if symbol not in known:
            return _invalid("symbols", f"unknown symbol {symbol[:20]!r}; use any of {', '.join(known)}")
    key = _text(group).lower()
    if key and key not in COMMODITY_GROUPS:
        return _invalid("group", "must be 'energy' or 'metals'")
    if key and selected:
        return _invalid("group", "use symbols or group, not both")
    params = {"symbols": ",".join(selected)} if selected else {"group": key} if key else None
    return await _invoke("get_commodity_prices_and_spreads", params=params)


@mcp.tool()
async def get_travel_flash_deals(region: str = "") -> dict[str, Any]:
    """Find travel flash deals: flight error fares and heavily discounted hotels.

    Cost: $0.05 USDC per call.
    Freshness: periodically refreshed; deals can expire within hours, so act quickly.
    Inputs: region (optional) - region slug such as 'asia' or 'europe'; leave empty for worldwide deals.
    """
    slug, problem = _optional_slug("region", region)
    if problem:
        return problem
    if slug:
        return await _invoke("get_travel_flash_deals", variant="region", path_args={"region": slug})
    return await _invoke("get_travel_flash_deals")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    """Run the MCP server: stdio by default (Claude, Cursor, Windsurf), or ``--http`` for the hosted mode."""
    import argparse

    parser = argparse.ArgumentParser(prog="rdx-data-mcp", description="RDX Data Network MCP server")
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve Streamable HTTP at /mcp; each caller pays with its own X-API-Key (see rdx_data_mcp.remote)",
    )
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = parser.parse_args(argv)

    level = getattr(logging, os.environ.get("RDX_LOG_LEVEL", "WARNING").strip().upper(), logging.WARNING)
    # stdout carries the MCP protocol over stdio, so all logging goes to stderr.
    logging.basicConfig(
        level=level, stream=sys.stderr, format="%(asctime)s %(name)s %(levelname)s %(message)s"
    )
    if args.http:
        from .remote import serve

        serve(args.host, args.port)
        return
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
