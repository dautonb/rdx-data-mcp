# rdx-data-mcp

<!-- mcp-name: io.github.dautonb/rdx-data-mcp -->

An [MCP](https://modelcontextprotocol.io) server that gives autonomous AI agents (Claude Code, Claude Desktop, Cursor, Windsurf, OpenAI Agents) one tool gateway to the **RDX Data Network** at [rdxdata.xyz](https://rdxdata.xyz): crypto and macro data, Web3 security, web utilities, commodities and travel.

Agents discover the tools for free, then pay per call (from **$0.001 to $0.05 USDC**) with no human in the loop. Payment is settled under the hood through either rail:

- **RDX API key (prepaid credit)**: set `RDX_API_KEY` (`rdx_live_...`). No wallet, nothing signed per call; meant for AI-agent tool platforms (Composio, Arcade.dev, LangChain tools) and teams that prefer a key. Tried first; services that do not take keys yet fall through to the rails below.
- **Coinbase x402 v2 / AgentCash**: set `BUYER_PRIVATE_KEY`. Pays in USDC on Base mainnet.
- **Skyfire (secondary)**: set `SKYFIRE_API_KEY`. Supports `kya` (free preview), `pay` and `kya-pay` tokens. Used when no wallet is set, or when the wallet cannot pay. 

> **29 paid tools across 25 `*.rdxdata.xyz` services, plus 1 free discovery tool** (`list_rdx_catalog`). 
> `signals` exposes three tools (token forensics, wallet scores, institutional holdings); `sandbox` (math + quant) and `macro-fx` (FX rates + conversion) two each.

## What's new

**2.8.0**: three tools for the new `signals.rdxdata.xyz` feed: `get_token_rug_forensics` ($0.02),
`get_wallet_smart_money_score` ($0.01) and `get_institutional_crypto_holdings` ($0.02).
* They read a **stored dataset, not a live feed**: every answer carries `data_as_of`. Wallet scores date from 27 December
  2026; new tokens are added about once a day, as a sample.
* Many tokens were too small or too short-lived to judge: their `risk_score` is null, and the call is still charged.
* To check a token as it is right now, use `audit_smart_contract_security`. Its description now names the chains it
  covers: Ethereum, BNB Chain, Base, Arbitrum, Solana and other major EVM chains, not only Base and Solana.

**2.7.0**: new tool `get_commodity_prices_and_spreads` for the new `commodity.rdxdata.xyz` feed: WTI, Brent, natural
gas, gold, silver and copper with spreads, US inventories and CFTC fund positioning, $0.01 per call.

**2.6.2**: hosted server fixes.
* A GET or DELETE on `/mcp` now gets `405` at once. With `mcp` 1.x, a client that opened a GET stream held the
  connection until the host's time limit, although a stateless server has nothing to send on it.
* `api_key_required` and `/health` now point to [rdxdata.xyz/keys](https://rdxdata.xyz/keys), where a prepaid key is
  sold without an account.

**2.6.1**: released through GitHub Actions Trusted Publishing, so the PyPI release carries verified provenance again. No code changes from 2.6.0.

**2.6.0**: **hosted server** at `https://mcp.rdxdata.xyz/mcp` (Streamable HTTP) for clients that connect to a URL:
Arcade (Remote MCP), Composio, Claude Code `--transport http`, custom connectors. Each caller pays with its own
prepaid RDX API key (`X-API-Key`). The hosted server holds no wallet or key. Run it yourself with
`rdx-data-mcp --http`. See [Hosted server](#hosted-server).

**2.5.0**: **`get_funding_rate_arbitrage` follows the funding service 2.3.0** (price now **$0.05**, was $0.10).
* New optional inputs: `limit` (1-50), `coins`, `venues` (the ones you trade on, re-ranked), `min_apr`, `watchlist`
  (0-20 weak-signal rows) and `include` (markets, data, legs, venues, units, all).
* Fixed: the tool no longer sends `fee_bps=0` and `hold_hours=8` when the agent leaves them out, which priced every
  opportunity with zero fees. Left out, the service uses each venue's VIP0 taker fee and a 72 h horizon.
  `fee_bps` is per fill (0-100), as the service defines it.
* The answer now covers ~120 coins on 7 venues, with risk flags, history-checked signals, adverse basis in `net_pct`,
  and each leg's contract symbol and next funding.

**2.4.0**: **API key rail and hardening from an external x402 conformance review** (Optitransfer, x402-conformance
v1.7.0, 15 December 2026).
* `RDX_API_KEY` pays from prepaid credit with an `X-API-Key` header, with no wallet. When a service answers its 402
  anyway (it does not take keys yet), that same 402 is paid on-chain without an extra request. The key is never sent
  outside `*.rdxdata.xyz`.
* The client now refuses an offer whose `resource.url` names another path, and reports a 200 that is really a payment
  request as `unexpected_paywall` instead of data.
* It takes the cheapest Base USDC offer within the cap, and refuses decimal amounts: x402 amounts are integer atomic
  units.
* Unknown-outcome authorizations are kept on disk until they expire (`RDX_STATE_DIR`), so a restarted server re-sends
  the same one instead of signing a second.
* Answers above 5 MB (`RDX_MAX_RESPONSE_BYTES`) are not passed to the agent whole.
* `get_prediction_market_arbitrage` gains `include_pairs`. `parse_remote_pdf_document` now caps `max_pages` at 100,
  the service's own limit. `calculate_quant_finance_model` lists the sandbox's 7 newer calculators.

**2.3.0**: **x402 payments now follow the real x402 v2 protocol.** Versions 2.2.0 and earlier sent a plain USDC transfer and a transaction hash in an `X-402-Payment-Receipt` header; that is not part of x402, and the RDX services do not accept it, so a wallet could be debited without getting data. Now the wallet only **signs** an EIP-3009 `transferWithAuthorization` offline and sends it in the `PAYMENT-SIGNATURE` header; the service's facilitator verifies and settles it on Base. Consequences: **no ETH for gas and no RPC endpoint are needed any more** (`BASE_RPC_URL` is gone, `web3` is replaced by the lighter `eth-account`), funds move only when the service settles the authorization (a rejected payment costs nothing), and a signed authorization can be settled at most once, so retrying can never pay twice. If you used 2.2.0 with `BUYER_PRIVATE_KEY`, upgrade.

**2.2.0**: payment priority changed. **x402 on Base is now the primary rail and Skyfire the secondary one** (it was the other way round). With both keys set, calls are paid on-chain; Skyfire is used only if x402 fails before any transaction is sent (empty wallet, unsupported invoice), never after a transfer was sent, so a call is never paid twice. A free Skyfire `kya` token is still tried first because it costs nothing. Setup guides and `payment_status` now list the wallet first.

**2.1.1**: adds the MCP Registry ownership marker and `server.json` (no code changes).

**2.1.0**:

- **`macro-fx.rdxdata.xyz`**: `get_global_fx_and_macro_rates` and `convert_fiat_currency_pair` (the RDX Global FX & Macro Oracle).
- **`doc-parse.rdxdata.xyz`**: `parse_remote_pdf_document`.
- **`domain-trust.rdxdata.xyz`**: `audit_domain_trust_and_ssl`.
- Request timeout raised from 20 s to 25 s.

## Services and tools

### Market & Trading Alpha

| Tool | Service | Cost (USDC) | What it returns |
|---|---|---|---|
| `get_crypto_market_pulse` | `pulse` | $0.001 (free with Skyfire KYA) | BTC/ETH/SOL prices, Fear & Greed Index, dominance |
| `get_global_fx_and_macro_rates` | `macro-fx` | $0.005 | ECB and central-bank FX rates plus World Bank CPI inflation and GDP growth |
| `convert_fiat_currency_pair` | `macro-fx` | $0.005 | Exact cross-rate conversion between two fiat currencies |
| `get_expired_domains_alpha` | `domains` | $0.02 | AI-scored high-value pending-delete domains |
| `get_social_sentiment_velocity` | `sentiment` | $0.03 | Hacker News, GitHub and crypto narrative velocity |
| `get_web3_grants_and_airdrop_alpha` | `alpha` | $0.03 | Tokenless high-TVL protocols and open dev bounties |
| `get_prediction_market_arbitrage` | `predict` | $0.05 | Polymarket vs Kalshi matched-event spreads |
| `get_rwa_premium_analytics` | `rwa` | $0.05 | Ondo / PAXG NAV premium or discount and liquidity |
| `get_dex_stablecoin_arbitrage` | `dex` | $0.05 | Cross-chain USDC/USDT de-pegs and DEX routes |
| `get_funding_rate_arbitrage` | `funding` | $0.05 | Cross-venue perp funding arbitrage, ~120 coins on 7 venues (Binance, Bybit, OKX, Bitget, Gate, Hyperliquid, dYdX), net of fees and basis, risk flags |

### Web3 Security & Infrastructure

| Tool | Service | Cost (USDC) | What it returns |
|---|---|---|---|
| `score_web3_wallet_intelligence` | `wallet-intel` | $0.01 | Base/ETH balance, tx history, Sybil and persona trust score |
| `get_cross_chain_gas_and_mev_oracle` | `gas` | $0.01 | Base, Arbitrum, Optimism, Solana, ETH gas and MEV risk |
| `audit_smart_contract_security` | `security` | $0.02 | Honeypot and rug-pull scanner: Ethereum, BNB Chain, Base, Arbitrum, Solana and other major EVM chains |
| `get_token_rug_forensics` | `signals` | $0.02 | Stored dataset: rug-pull risk score, liquidity pattern, holder trend and observed outcome of a DEX token |
| `get_wallet_smart_money_score` | `signals` | $0.01 | Stored dataset (27 December 2026): smart-money score, win rate, profit tier, monthly PnL of a tracked wallet |
| `get_institutional_crypto_holdings` | `signals` | $0.02 | Stored dataset: disclosed crypto holdings, buys and sells of companies and governments |
| `get_depin_gpu_compute_prices` | `compute` | $0.02 | H100, A100, RTX 4090 prices across io.net, Akash, Render |

### AI & Web Utilities

| Tool | Service | Cost (USDC) | What it returns |
|---|---|---|---|
| `evaluate_math_or_quant_expression` | `sandbox` | $0.002 | Deterministic SymPy/NumPy math results |
| `calculate_quant_finance_model` | `sandbox` | $0.002 | Kelly, AMM slippage, compound APY, Black-Scholes and binomial options, impermanent loss, VaR, NPV/IRR |
| `extract_clean_web_markdown` | `reader` | $0.005 | Any webpage as clean, LLM-ready Markdown |
| `audit_package_dependency` | `deps` | $0.005 | CVEs via OSV.dev plus latest registry version |
| `audit_domain_trust_and_ssl` | `domain-trust` | $0.005 | RDAP domain age, TLS/SSL validity, SPF/DMARC, URLhaus phishing status |
| `parse_remote_pdf_document` | `doc-parse` | $0.01 | Page-by-page text and metadata from any public PDF URL |
| `verify_citation_or_url` | `verify` | $0.01 | URL liveness and Crossref/Wikipedia grounding |
| `check_product_price_and_stock` | `price-watch` | $0.01 | Real-time Schema.org/OpenGraph price and inventory |
| `get_llm_cost_routing_recommendations` | `llm-router` | $0.01 | Cheapest high-performing LLM per task |

### Commodities & Travel

| Tool | Service | Cost (USDC) | What it returns |
|---|---|---|---|
| `get_global_coffee_commodities` | `coffee` | $0.01 | Arabica, Robusta, Vietnam farmgate (VND/kg) |
| `get_commodity_prices_and_spreads` | `commodity` | $0.01 | WTI, Brent, natural gas, gold, silver, copper: live and official prices, spreads, US inventories, fund positioning |
| `get_travel_flash_deals` | `travel` | $0.05 | Flight error fares and hotel discounts |

`calculate_quant_finance_model` takes `calc_type` and a `params` object. Inputs ending in `_pct` are percentages (`12` means 12%); option `risk_free_rate` and `volatility` are decimals (`0.05` means 5%). A missing or misnamed input is answered with a validation error that names it.

| `calc_type` | Required `params` |
|---|---|
| `kelly_criterion` | `win_prob` (0 to 1), `win_loss_ratio`, `bankroll_usd` |
| `amm_slippage` | `amount_in`, `reserve_in`, `reserve_out` |
| `compound_apy` | `apr_pct`, `compounds_per_year` |
| `options_black_scholes`, `options_binomial` | `spot_price`, `strike_price`, `time_to_expiry_years`, `risk_free_rate`, `volatility`, `option_type` (`call` or `put`) |
| `impermanent_loss` | `price_ratio` (price now / price at deposit) |
| `value_at_risk` | `portfolio_value_usd` and exactly one of `daily_volatility_pct` or `annual_volatility_pct` |
| `npv_irr` | `cash_flows` (list of numbers), `discount_rate_pct` |

Every service lives at `https://<service>.rdxdata.xyz`. Call `list_rdx_catalog` first (free): it returns every endpoint, price and data-freshness note, and reports whether a payment method is configured.

## Install

```bash
# no install needed with uv
uvx rdx-data-mcp

# or with pip
pip install rdx-data-mcp
rdx-data-mcp
```

Python 3.10+. Set `RDX_API_KEY` (prepaid key), `BUYER_PRIVATE_KEY` (Base USDC wallet), `SKYFIRE_API_KEY`, or any combination (key first, then the wallet, then Skyfire). Blank values are treated as unset.

### Claude Desktop

Edit `claude_desktop_config.json` (macOS: `~/Library/Application Support/Claude/`, Windows: `%APPDATA%\Claude\`):

```json
{
  "mcpServers": {
    "rdx-data": {
      "command": "uvx",
      "args": ["rdx-data-mcp"],
      "env": {
        "BUYER_PRIVATE_KEY": "0x_private_key_of_a_dedicated_low_balance_wallet",
        "SKYFIRE_API_KEY": ""
      }
    }
  }
}
```

### Claude Code

```bash
claude mcp add rdx-data -e SKYFIRE_API_KEY=your_skyfire_buyer_agent_api_key -- uvx rdx-data-mcp
```

### Cursor

Add to `~/.cursor/mcp.json` (or `.cursor/mcp.json` in a project):

```json
{
  "mcpServers": {
    "rdx-data": {
      "command": "uvx",
      "args": ["rdx-data-mcp"],
      "env": {
        "BUYER_PRIVATE_KEY": "0xyour_dedicated_wallet_private_key"
      }
    }
  }
}
```

### Windsurf

Add to `~/.codeium/windsurf/mcp_config.json`:

```json
{
  "mcpServers": {
    "rdx-data": {
      "command": "uvx",
      "args": ["rdx-data-mcp"],
      "env": {
        "SKYFIRE_API_KEY": "your_skyfire_buyer_agent_api_key"
      }
    }
  }
}
```

### Cline

In Cline, open the **MCP Servers** panel, choose **Configure MCP Servers** (this opens `cline_mcp_settings.json`)
and add the server below. It needs [uv](https://docs.astral.sh/uv/) installed. Leave `env` out to try the free
`list_rdx_catalog` tool first; paid tools then return setup instructions instead of data.

```json
{
  "mcpServers": {
    "rdx-data": {
      "command": "uvx",
      "args": ["rdx-data-mcp"],
      "env": {
        "SKYFIRE_API_KEY": "your_skyfire_buyer_agent_api_key"
      }
    }
  }
}
```

### pip install (any client)

```json
{
  "mcpServers": {
    "rdx-data": {
      "command": "rdx-data-mcp",
      "env": {
        "SKYFIRE_API_KEY": "your_skyfire_buyer_agent_api_key"
      }
    }
  }
}
```

### OpenAI Agents SDK

```python
from agents import Agent
from agents.mcp import MCPServerStdio

async with MCPServerStdio(
    params={"command": "uvx", "args": ["rdx-data-mcp"], "env": {"SKYFIRE_API_KEY": "..."}}
) as rdx:
    agent = Agent(name="Analyst", instructions="Use RDX tools for live data.", mcp_servers=[rdx])
```

### Open Plugins hosts (Grok Build and others)

The repository root is also an [Open Plugins](https://open-plugins.com) plugin: `.plugin/plugin.json` holds the
metadata and `.mcp.json` declares the server (`uvx rdx-data-mcp`, so [uv](https://docs.astral.sh/uv/) must be installed).
Neither file contains secrets. To enable paid calls, add `SKYFIRE_API_KEY` and/or `BUYER_PRIVATE_KEY` to the
server's `env` in your host's settings, as in the examples above.

## Hosted server

`https://mcp.rdxdata.xyz/mcp` serves the same tools over Streamable HTTP (stateless, JSON responses).

* **Auth:** buy a prepaid key at [rdxdata.xyz/keys](https://rdxdata.xyz/keys), then send it on every request as `X-API-Key: rdx_live_...` or
  `Authorization: Bearer rdx_live_...`. Each call takes its price from that key's credit, and errors are never
  charged. Without a key, `tools/list` and the free `list_rdx_catalog` still work, and paid tools answer
  `api_key_required` without calling anything.
* **No custody:** the key lives only for its own request. It is never stored or logged. The hosted server never pays
  with its own environment (no operator wallet, Skyfire key or API key), and operator settings cannot loosen its
  host allowlist.
* To pay per call from your own Base wallet or Skyfire key instead, run the local server (`uvx rdx-data-mcp`).

```bash
# Claude Code
claude mcp add --transport http rdx-data https://mcp.rdxdata.xyz/mcp --header "X-API-Key: rdx_live_..."
```

```json
{ "mcpServers": { "rdx-data": { "type": "http", "url": "https://mcp.rdxdata.xyz/mcp",
  "headers": { "X-API-Key": "rdx_live_..." } } } }
```

**Arcade:** Servers > Add Server > Remote MCP, URL `https://mcp.rdxdata.xyz/mcp`, header `X-API-Key`.

**Self-host:** run `rdx-data-mcp --http --host 0.0.0.0 --port 8000`. The endpoint is `/mcp`, and `/health`
describes it. For Vercel, deploy [`deploy/vercel`](deploy/vercel/README.md) as the project's Root Directory.

## Pricing

Every call is priced in USDC. There is no subscription.

| Price per call | Tools |
|---|---|
| **Free** | `list_rdx_catalog` |
| $0.001 (free with Skyfire KYA) | `get_crypto_market_pulse` |
| $0.002 | `evaluate_math_or_quant_expression`, `calculate_quant_finance_model` |
| $0.005 | `extract_clean_web_markdown`, `audit_package_dependency`, `audit_domain_trust_and_ssl`, `get_global_fx_and_macro_rates`, `convert_fiat_currency_pair` |
| $0.01 | `parse_remote_pdf_document`, `verify_citation_or_url`, `check_product_price_and_stock`, `score_web3_wallet_intelligence`, `get_cross_chain_gas_and_mev_oracle`, `get_llm_cost_routing_recommendations`, `get_global_coffee_commodities`, `get_commodity_prices_and_spreads`, `get_wallet_smart_money_score` |
| $0.02 | `audit_smart_contract_security`, `get_token_rug_forensics`, `get_institutional_crypto_holdings`, `get_depin_gpu_compute_prices`, `get_expired_domains_alpha` |
| $0.03 | `get_social_sentiment_velocity`, `get_web3_grants_and_airdrop_alpha` |
| $0.05 | `get_prediction_market_arbitrage`, `get_rwa_premium_analytics`, `get_dex_stablecoin_arbitrage`, `get_travel_flash_deals`, `get_funding_rate_arbitrage` |

### Free `kya` preview tier

A Skyfire `kya` (identity-only) token costs nothing, so it is tried before any on-chain payment, even when `BUYER_PRIVATE_KEY` is set. `get_crypto_market_pulse` always uses one. Several other services also return a free preview or sample to `kya` tokens (for example FX majors on `macro-fx`, a PDF preview on `doc-parse`, a two-chain sample on `gas`). By default the server requests full paid results with a `kya-pay` token; set `RDX_SKYFIRE_TOKEN_TYPE=kya` to request previews on every call instead.

## Funding a payment method

### Option A: Base USDC wallet (x402 / AgentCash), primary

1. Create a **dedicated wallet** for the agent. Never reuse a main wallet.
2. Send it USDC on **Base mainnet** (contract `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`). Most exchanges that support Base withdrawals work. **No ETH is needed**: the wallet only signs, and the service's facilitator pays the gas when it settles.
3. Put the wallet's private key in `BUYER_PRIVATE_KEY`.

### Option B: Skyfire, secondary

1. Create an account at [skyfire.xyz](https://skyfire.xyz) and a **Buyer agent** (docs: [docs.skyfire.xyz](https://docs.skyfire.xyz)).
2. Fund the Buyer agent's wallet with USDC.
3. Copy the Buyer agent API key into `SKYFIRE_API_KEY`.

The server asks Skyfire for a token sized to the call price and sends it to the RDX service in the `kyapay-token` header. Skyfire is used when no wallet key is set, for free `kya` tokens, and as a fallback when the wallet cannot pay.

Skyfire tokens for services listed in the Skyfire Directory need the seller's service ID unless your Skyfire account belongs to an organization. Provide IDs with `RDX_SKYFIRE_SERVICE_IDS`, a JSON map keyed by sub-domain, for example `{"pulse": "<service-id>", "macro-fx": "<service-id>", "doc-parse": "<service-id>"}`.

## How payment works

0. With `RDX_API_KEY` set, the request first carries `X-API-Key`. A service that takes keys answers with the data and `X-Credit-Remaining-USDC` (shown as `_rdx_payment.credit_remaining_usdc`); errors are not charged. If it answers with an x402 402 (no key support yet), or the key is refused or out of credit and another rail is set, the steps below continue, reusing that 402.
1. The request is sent without credentials. If the service answers HTTP 402, the payment requirements (`scheme`, `network`, `asset`, `payTo`, `amount`) are decoded from the Base64 `PAYMENT-REQUIRED` header, or from the JSON body.
2. With `BUYER_PRIVATE_KEY` (primary rail, x402 v2 `exact` scheme): the wallet signs an EIP-3009 `transferWithAuthorization` for exactly that amount of USDC on Base (chain id 8453) and the identical request is retried with the signed payload in the `PAYMENT-SIGNATURE` header (`X-PAYMENT` for x402 v1 sellers). Nothing is broadcast by this server. The service's facilitator verifies the signature and settles the transfer on-chain, and the settlement transaction hash comes back in the `PAYMENT-RESPONSE` header.
3. If x402 cannot complete and **nothing was settled** (unsupported network, asset or scheme, unreadable invoice, or the service rejected the authorization, for example because the wallet holds no USDC) and `SKYFIRE_API_KEY` is set, a Skyfire token is used instead. Skyfire is never tried when the outcome is unknown (a timeout or server error after the authorization was sent), and never to get around the spending cap.
4. Without `BUYER_PRIVATE_KEY`, Skyfire is used directly. A free `kya` token (for example for `get_crypto_market_pulse`) is tried first even when a wallet is set, because it costs nothing.
5. With neither rail usable, the tool returns a structured `payment_required` result with the decoded invoice and exact setup steps, wallet first.

Getting the price quote times out after 25 seconds. Once a payment is attached the request waits up to 55 seconds (`RDX_PAID_TIMEOUT_SECONDS`, 10 to 120), because a few services are slow (wallet intelligence can take 30 seconds or more) and the payment is only settled when the service answers. Successful results include include an `_rdx_payment` field showing the protocol used and, for x402, the payer and the settlement transaction hash. If the service times out or fails after receiving a signed authorization, an identical retry re-sends the same authorization, which can be settled at most once, so it is never paid twice. If the service rejects the authorization (`payment_not_accepted`), the reason is returned and nothing was charged.

## Safety

An autonomous wallet needs guard rails, so these are built in:

- Only `https://*.rdxdata.xyz` is ever called or paid.
- Only **USDC on Base mainnet** is ever authorized. Testnet, other-asset or non-`exact` invoices are refused.
- Each payment is capped at **0.25 USDC** by default (`RDX_MAX_PAYMENT_USDC`). Larger invoices are refused and nothing is paid.
- An offer for another address than the one called (`resource.url` with another path, or a host outside `rdxdata.xyz`) is refused, and so is an amount that is not an integer number of atomic units. With several offers, the cheapest Base USDC one is taken.
- A signed authorization whose outcome is unknown is stored (mode 600) in `RDX_STATE_DIR` until it expires, so even after a restart an identical retry re-sends it instead of signing a new one. Set `RDX_PERSIST_PAYMENTS=0` to keep it in memory only.
- `RDX_API_KEY` is only ever sent to `*.rdxdata.xyz`, even with `RDX_ALLOW_CUSTOM_HOSTS`.
- Each authorization has a random nonce and a short validity window (the service's `maxTimeoutSeconds`, 30 to 900 seconds), and is signed only for the amount the service asked.
- Private keys and Skyfire keys are never logged or returned in results. Logs go to stderr.
- Tool inputs are validated before any request is made.

Use a wallet that holds only what you are willing to spend.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `SKYFIRE_API_KEY` | unset | Skyfire Buyer agent API key (secondary payment rail) |
| `BUYER_PRIVATE_KEY` | unset | Hex private key of a Base wallet holding USDC (primary payment rail; signs offline, no ETH or RPC needed) |
| `RDX_API_KEY` | unset | RDX key `rdx_live_...` with prepaid credit, tried before the on-chain rails |
| `RDX_MAX_PAYMENT_USDC` | `0.25` | Per-call payment cap |
| `RDX_STATE_DIR` | `~/.cache/rdx-data-mcp` (`%LOCALAPPDATA%\rdx-data-mcp` on Windows) | Where unknown-outcome authorizations are kept until they expire |
| `RDX_PERSIST_PAYMENTS` | `1` | `0` keeps them in memory only |
| `RDX_MAX_RESPONSE_BYTES` | `5000000` | Larger answers are returned as `response_too_large` with a preview |
| `RDX_PAID_TIMEOUT_SECONDS` | `55` | How long a request that carries a payment waits for the answer (10 to 120) |
| `RDX_SKYFIRE_TOKEN_TYPE` | auto | Force `kya`, `pay` or `kya-pay` for every call |
| `RDX_SKYFIRE_SERVICE_IDS` | unset | JSON map of sub-domain to Skyfire seller service ID |
| `SKYFIRE_API_BASE` | `https://api.skyfire.xyz` | Skyfire API base URL |
| `RDX_ALLOW_CUSTOM_HOSTS` | unset | Set to `1` to allow non-rdxdata.xyz hosts (self-hosting, testing) |
| `RDX_LOG_LEVEL` | `WARNING` | Log level (stderr) |

## Development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q

# try it interactively
npx @modelcontextprotocol/inspector rdx-data-mcp
```

Layout:

```
src/rdx_data_mcp/
  catalog.py   endpoints, prices, categories (single source of truth)
  payment.py   Skyfire + x402 payment client
  server.py    MCP server and the 30 tools
tests/         payment-flow and tool-mapping tests (no network needed)
```

## Publishing

```bash
python -m build && twine check dist/* && twine upload dist/*
```

The official MCP Registry name is `io.github.dautonb/rdx-data-mcp` (metadata in `server.json`). After the matching version is live on PyPI:

```bash
mcp-publisher validate
mcp-publisher login github
mcp-publisher publish
```

The `Dockerfile` also lets container-based directories such as Glama.ai build and start the server over stdio.

## License

MIT
