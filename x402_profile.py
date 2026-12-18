#!/usr/bin/env python3
"""Profile every RDX Data Network endpoint over x402 and write a JSON file for optimizing them.

Run it inside the rdx-data-mcp venv (rdx-data-mcp 2.3.0 or newer):

    python x402_profile.py --quotes-only   # FREE: price quotes (HTTP 402) only, nothing is signed
    python x402_profile.py --dry-run       # show the paid plan and its cost, pay nothing
    python x402_profile.py                 # 1 paid call per tool: 25 tools on 23 services, 0.52 USDC
    python x402_profile.py --variants      # also the 7 filtered URL variants (+0.18 USDC)
    python x402_profile.py --only get_crypto_market_pulse,get_travel_flash_deals

The paid run needs BUYER_PRIVATE_KEY (a dedicated, low-balance wallet). The wallet only SIGNS
x402 v2 authorizations; each service's facilitator settles them on Base. No ETH is needed.

What is measured for every call, at the HTTP level:
  * the price quote (HTTP 402): server time, invoice fields (price, payTo, maxTimeoutSeconds,
    description, mimeType, outputSchema), plus a few extra FREE quotes on a warm connection;
  * the paid request: connect/TLS time, server time (payment check + handler + settlement),
    download time, payload size, compression, cache headers, Vercel regions, settlement receipt;
  * the response body: size, depth, arrays, null fields, data timestamps and their age.
Each endpoint then gets rule-based optimization hints (severity high / medium / low).

Output: ~/rdx_endpoint_profile.json (change with --out). Each call record carries
"response_data": the complete data the API returned (use --sample-only for a short sample).
The file also holds the public wallet address, amounts, tx hashes and response headers; never
the private key and never the signed payment header.

Safety:
  * SKYFIRE_API_KEY is ignored (removed from this process only): every call uses x402.
  * RDX_MAX_PAYMENT_USDC is forced to 0.10 (the dearest tool) for this process only.
  * The extra quotes are sent without any payment header: a 402 answer costs nothing.
  * Re-running the paid mode pays again. After a failure use --only for the failed tools.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import os
import platform
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# In-process only: force the x402 rail and size the per-call cap for the dearest tool.
os.environ.pop("SKYFIRE_API_KEY", None)
os.environ.pop("RDX_SKYFIRE_TOKEN_TYPE", None)
os.environ["RDX_MAX_PAYMENT_USDC"] = "0.10"

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles
    except Exception:
        pass

BASE_CHAIN_ID = 8453
BASE_USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
DEAD_ADDRESS = "0x000000000000000000000000000000000000dEaD"
DEFAULT_OUT = Path.home() / "rdx_endpoint_profile.json"
PUBLIC_BASE_RPCS = ("https://mainnet.base.org",)
USDC_MARGIN = Decimal("0.01")
TOLERANCE = Decimal("0.0000005")
SCHEMA = "rdx-endpoint-profile/1"

STOP_CODES = frozenset(
    {
        "payment_required",
        "invalid_private_key",
        "eth_account_not_installed",
        "signing_failed",
        "payment_not_accepted",
    }
)
ATTEMPTS = 2  # retries (timeout, network error, 5xx after signing) re-send the SAME authorization
RETRY_WAIT_SECONDS = 5
PAUSE_BETWEEN_CALLS_SECONDS = 1.0
PAUSE_BETWEEN_QUOTES_SECONDS = 0.2

@dataclass
class Case:
    name: str
    kwargs: dict[str, Any] = field(default_factory=dict)
    label: str = ""


# One call per paid tool, with stable, harmless sample inputs. "{WALLET}" becomes the
# test wallet's own public address.
DEFAULT_CASES: tuple[Case, ...] = (
    Case("get_crypto_market_pulse"),
    Case("get_global_fx_and_macro_rates"),
    Case("convert_fiat_currency_pair", {"from_currency": "USD", "to_currency": "VND", "amount": 100}),
    Case("get_social_sentiment_velocity"),
    Case("get_web3_grants_and_airdrop_alpha"),
    Case("get_prediction_market_arbitrage"),
    Case("get_rwa_premium_analytics"),
    Case("get_dex_stablecoin_arbitrage"),
    Case("get_funding_rate_arbitrage", {"fee_bps": 10, "hold_hours": 8}),
    Case("get_expired_domains_alpha"),
    Case("score_web3_wallet_intelligence", {"address": "{WALLET}"}),
    Case("get_cross_chain_gas_and_mev_oracle"),
    Case("audit_smart_contract_security"),
    Case("get_depin_gpu_compute_prices"),
    Case("extract_clean_web_markdown", {"url": "https://example.com"}),
    Case("audit_package_dependency"),
    Case("evaluate_math_or_quant_expression", {"expression": "(1 + 0.05/12)**120"}),
    Case(
        "calculate_quant_finance_model",
        {
            "calc_type": "options_black_scholes",
            "params": {
                "spot_price": 100,
                "strike_price": 105,
                "time_to_expiry_years": 1,
                "risk_free_rate": 0.05,
                "volatility": 0.2,
                "option_type": "call",
            },  # any further missing input is discovered from the 422 replies
        },
    ),
    Case("verify_citation_or_url", {"doi": "10.1038/nature14539"}),
    Case(
        "check_product_price_and_stock",
        {"url": "https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html"},
    ),
    Case("get_llm_cost_routing_recommendations"),
    Case("audit_domain_trust_and_ssl", {"domain": "example.com"}),
    Case(
        "parse_remote_pdf_document",
        {"url": "https://bitcoin.org/bitcoin.pdf", "max_pages": 2},
    ),
    Case("get_global_coffee_commodities"),
    Case("get_travel_flash_deals"),
)

# Optional (--variants): the filtered endpoints that use a different URL path.
VARIANT_CASES: tuple[Case, ...] = (
    Case("get_social_sentiment_velocity", {"category": "ai"}, "variant: category"),
    Case("get_dex_stablecoin_arbitrage", {"chain": "base"}, "variant: chain"),
    Case("get_cross_chain_gas_and_mev_oracle", {"chain": "base"}, "variant: chain"),
    Case("audit_smart_contract_security", {"contract_address": BASE_USDC}, "variant: contract"),
    Case("get_llm_cost_routing_recommendations", {"task_type": "coding"}, "variant: task_type"),
    Case("get_global_coffee_commodities", {"region": "vietnam"}, "variant: vietnam"),
    Case("get_travel_flash_deals", {"region": "asia"}, "variant: region"),
)


# The quant tool answers a missing input with HTTP 422 "Missing required parameter 'x'", and a 422
# is never charged. The test adds each named input from this table and asks again, so the working
# inputs of every model are discovered without guessing them all up front.
QUANT_TOOL = "calculate_quant_finance_model"
MAX_DISCOVERY_ROUNDS = 12
# Two reply shapes name the input at fault: "Missing required parameter 'x'" and, for a value
# that is absent or not accepted, "Parameter 'x' must be ...".
_MISSING_PARAM = re.compile(
    r"(?:missing required parameters?[:\s]*|parameter\s+|exactly one of\s+)['\"`]?([A-Za-z_][A-Za-z0-9_]*)",
    re.I,
)
QUANT_SAMPLE_VALUES: dict[str, Any] = {
    "spot_price": 100, "spot": 100, "strike_price": 105, "strike": 105,
    "risk_free_rate": 0.05, "rate": 0.05, "volatility": 0.2, "sigma": 0.2,
    "time_to_expiry": 1, "time_to_expiry_years": 1, "time_to_maturity": 1, "years": 1,
    "days_to_expiry": 365, "option_type": "call", "steps": 50, "n_steps": 50,
    "dividend_yield": 0.0, "exercise_style": "european",
    "win_probability": 0.55, "win_prob": 0.55, "win_loss_ratio": 2, "odds": 2, "payoff_ratio": 2,
    "reserve_in": 1000000, "reserve_out": 1000000, "reserve_x": 1000000, "reserve_y": 1000000,
    "amount_in": 10000, "trade_size": 10000, "fee": 0.003, "fee_bps": 30,
    "principal": 1000, "apr": 0.12, "rate_apr": 0.12, "compounds_per_year": 12,
    "periods_per_year": 12, "compounding_periods": 12,
    "price_ratio": 2, "price_change": 2, "initial_price": 100, "final_price": 200,
    "portfolio_value": 100000, "confidence_level": 0.95, "confidence": 0.95,
    "holding_period_days": 10, "horizon_days": 10, "time_horizon_days": 10,
    "daily_volatility": 0.02, "mean_return": 0.0,
    "cash_flows": [-1000, 300, 400, 500], "discount_rate": 0.1, "initial_investment": 1000,
    # names the backend reported so far carry their unit as a suffix
    "bankroll_usd": 10000, "apr_pct": 12, "portfolio_value_usd": 100000, "discount_rate_pct": 10,
    "principal_usd": 1000, "confidence_pct": 95, "volatility_pct": 20, "daily_volatility_pct": 2,
    "mean_return_pct": 0,
}
# Other names ending in a unit suffix get a harmless sample of that unit.
_SUFFIX_SAMPLES = (
    ("_pct", 10), ("_usd", 1000), ("_bps", 30), ("_days", 10), ("_years", 1), ("_ratio", 2),
    ("_prob", 0.55),
)


def _sample_for(name: str) -> Any:
    """A harmless sample value for an input name, or None when the name is not recognised."""
    if name in QUANT_SAMPLE_VALUES:
        return copy.deepcopy(QUANT_SAMPLE_VALUES[name])
    for suffix, value in _SUFFIX_SAMPLES:
        if name.endswith(suffix):
            return value
    return None
QUANT_SEEDS: dict[str, dict[str, Any]] = {
    "kelly_criterion": {"win_prob": 0.55, "win_loss_ratio": 2, "bankroll_usd": 10000},
    "amm_slippage": {"amount_in": 10000, "reserve_in": 1000000, "reserve_out": 1000000},
    "compound_apy": {"apr_pct": 12},
    "options_black_scholes": {
        "spot_price": 100, "strike_price": 105, "time_to_expiry_years": 1,
        "risk_free_rate": 0.05, "volatility": 0.2, "option_type": "call",
    },
    "options_binomial": {
        "spot_price": 100, "strike_price": 105, "time_to_expiry_years": 1,
        "risk_free_rate": 0.05, "volatility": 0.2, "option_type": "call",
    },
    "impermanent_loss": {"price_ratio": 2},
    "value_at_risk": {"portfolio_value_usd": 100000, "daily_volatility_pct": 2},
    "npv_irr": {"cash_flows": [-1000, 300, 400, 500], "discount_rate_pct": 10},
}
QUANT_PROBE_CASES: tuple[Case, ...] = tuple(
    Case(QUANT_TOOL, {"calc_type": name, "params": dict(seed)}, f"model: {name}")
    for name, seed in QUANT_SEEDS.items()
)



def _missing_parameter(result: dict[str, Any]) -> str | None:
    """Name of the input a 422 reply says is missing, when the table above has a sample for it."""
    if result.get("error") != "http_error" or result.get("status_code") != 422:
        return None
    text = json.dumps([result.get("detail"), result.get("message")], default=str)
    found = _MISSING_PARAM.search(text)
    return found.group(1) if found and _sample_for(found.group(1)) is not None else None



# --------------------------------------------------------------------------
# HTTP instrumentation: every request rdx-data-mcp sends goes through payment._send
# --------------------------------------------------------------------------

# Response headers whose values are kept (truncated). Every header NAME is kept as well.
KEEP_HEADERS = (
    "content-type", "content-encoding", "content-length", "transfer-encoding",
    "cache-control", "age", "etag", "last-modified", "expires", "vary",
    "server", "via", "x-powered-by", "x-vercel-cache", "x-vercel-id", "cf-cache-status",
    "x-cache", "x-request-id", "x-response-time", "server-timing", "retry-after",
    "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset",
    "ratelimit-limit", "ratelimit-remaining", "ratelimit-reset",
    "access-control-allow-origin", "access-control-expose-headers", "x-payment-gateway",
)
SETTLEMENT_HEADER_NAMES = ("payment-response", "x-payment-response")


def _ms(seconds: float | None) -> float | None:
    return None if seconds is None else round(seconds * 1000.0, 1)


class Recorder:
    """Collects one record per HTTP exchange of the call that is running."""

    def __init__(self) -> None:
        self.exchanges: list[dict[str, Any]] | None = None
        self.sampling = False
        self.first_quote_request: Any = None
        self.trace_enabled = True
        self.sample_chars = 1200
        self.full_body = True  # keep the complete response data (--sample-only keeps a short sample)
        self._marks: dict[int, dict[str, Any]] = {}
        self._paid_fingerprints: set[str] = set()

    # ---- case boundaries -------------------------------------------------
    def start_case(self) -> None:
        self.exchanges = []
        self.first_quote_request = None
        self._paid_fingerprints = set()

    def stop_case(self) -> list[dict[str, Any]]:
        records = self.exchanges or []
        self.exchanges = None
        self._marks.clear()
        return records

    # ---- httpx hooks -----------------------------------------------------
    def instrument_client(self, client: Any) -> Any:
        state = {"requests": 0}

        async def on_request(request: Any) -> None:
            state["requests"] += 1
            marks: dict[str, Any] = {"start": time.perf_counter(), "nth_on_client": state["requests"]}
            self._marks[id(request)] = marks
            if self.trace_enabled:
                async def trace(name: str, info: dict[str, Any]) -> None:
                    marks[name] = time.perf_counter()

                request.extensions["trace"] = trace

        async def on_response(response: Any) -> None:
            marks = self._marks.get(id(response.request))
            if marks is not None:
                marks["headers_received"] = time.perf_counter()

        hooks = client.event_hooks
        client.event_hooks = {
            "request": [*hooks.get("request", []), on_request],
            "response": [*hooks.get("response", []), on_response],
        }
        return client

    # ---- one exchange ----------------------------------------------------
    def phase_for(self, request: Any, headers: dict[str, str] | None) -> str:
        if self.sampling:
            return "quote_sample"
        if not headers:
            return "quote"
        fingerprint = request.fingerprint()
        if fingerprint in self._paid_fingerprints:
            return "paid_resent"
        self._paid_fingerprints.add(fingerprint)
        return "paid"

    def record(
        self,
        phase: str,
        request: Any,
        started: float,
        response: Any = None,
        error: BaseException | None = None,
    ) -> dict[str, Any] | None:
        if self.exchanges is None:
            return None
        ended = time.perf_counter()
        parsed = urlparse(request.url)
        entry: dict[str, Any] = {
            "phase": phase,
            "method": request.method,
            "host": parsed.hostname,
            "path": parsed.path,
            "query": request.params,
            "has_json_body": request.json_body is not None,
        }
        marks = self._marks.pop(id(response.request), None) if response is not None else None
        if marks is None and response is None:
            # the request failed: find its marks by start time (the newest unanswered one)
            marks = max(self._marks.values(), key=lambda m: m["start"], default=None)
            self._marks = {k: v for k, v in self._marks.items() if v is not marks}
        entry["timing_ms"] = _timings(marks, started, ended)
        entry["connection"] = _connection_kind(marks)

        if error is not None:
            entry["status"] = None
            entry["error"] = f"{type(error).__name__}: {str(error)[:160]}"
            self.exchanges.append(entry)
            return entry

        entry["status"] = response.status_code
        entry["http_version"] = getattr(response, "http_version", None)
        content = response.content
        wire = getattr(response, "num_bytes_downloaded", None)
        entry["bytes"] = {"decoded": len(content), "on_wire": wire}
        headers = response.headers
        entry["header_names"] = sorted({name.lower() for name in headers.keys()})
        entry["headers"] = {
            name: headers.get(name)[:200] for name in KEEP_HEADERS if headers.get(name) is not None
        }
        regions = _vercel_regions(headers.get("x-vercel-id"))
        if regions:
            entry["vercel_regions"] = regions

        if response.status_code == 402:
            entry["invoice"] = summarize_invoice(response)
            if phase == "quote" and self.first_quote_request is None:
                self.first_quote_request = request
        elif 200 <= response.status_code < 300:
            if phase.startswith("paid"):
                entry["settlement"] = summarize_settlement(response)
            data = _json_or_none(response)
            if data is not None:
                entry["body_shape"] = body_shape(data)
                entry["body"] = data if self.full_body else _sample(data, self.sample_chars)
            else:
                entry["body_shape"] = {"type": "non-json", "content_type": headers.get("content-type")}
                entry["body"] = response.text if self.full_body else response.text[: self.sample_chars]
        else:
            data = _json_or_none(response)
            entry["error_body"] = _sample(data, 400) if data is not None else response.text[:400]
        self.exchanges.append(entry)
        return entry


RECORDER = Recorder()


def install_instrumentation(payment: Any) -> None:
    """Wrap payment._make_client and payment._send so every exchange is recorded."""
    if getattr(payment, "_rdx_profile_installed", False):
        return
    original_make_client = payment._make_client
    original_send = payment._send

    def make_client() -> Any:
        return RECORDER.instrument_client(original_make_client())

    async def send(client: Any, request: Any, headers: dict[str, str] | None = None) -> Any:
        phase = RECORDER.phase_for(request, headers)
        started = time.perf_counter()
        try:
            response = await original_send(client, request, headers)
        except Exception as exc:
            RECORDER.record(phase, request, started, error=exc)
            raise
        RECORDER.record(phase, request, started, response=response)
        return response

    payment._make_client = make_client
    payment._send = send
    payment._rdx_profile_original_send = original_send
    payment._rdx_profile_installed = True


def _timings(marks: dict[str, Any] | None, started: float, ended: float) -> dict[str, Any]:
    out: dict[str, Any] = {"total": _ms(ended - started)}
    if not marks:
        return out
    begin = marks.get("start", started)
    headers_at = marks.get("headers_received")
    if headers_at is not None:
        out["ttfb"] = _ms(headers_at - begin)
        out["download"] = _ms(ended - headers_at)

    def span(prefix: str) -> float | None:
        a, b = marks.get(prefix + ".started"), marks.get(prefix + ".complete")
        return _ms(b - a) if a is not None and b is not None and b >= a else None

    out["connect"] = span("connection.connect_tcp")
    out["tls"] = span("connection.start_tls")
    sent = None
    received = None
    for version in ("http11", "http2"):
        sent = sent or marks.get(f"{version}.send_request_body.complete") or marks.get(
            f"{version}.send_request_headers.complete"
        )
        received = received or marks.get(f"{version}.receive_response_headers.complete")
    if sent is not None and received is not None and received >= sent:
        out["server_wait"] = _ms(received - sent)  # time the server spent before answering
    return {key: value for key, value in out.items() if value is not None}


def _connection_kind(marks: dict[str, Any] | None) -> str | None:
    if not marks:
        return None
    if "connection.connect_tcp.started" in marks:
        return "new"
    if any(key.startswith(("http11.", "http2.")) for key in marks):
        return "reused"
    return "new" if marks.get("nth_on_client") == 1 else "reused"


def _vercel_regions(value: str | None) -> list[str] | None:
    if not value:
        return None
    parts = [part for part in value.split("::") if part]
    regions = [part for part in parts[:-1] if re.fullmatch(r"[a-z]{3}\d", part)]
    return regions or None


def _json_or_none(response: Any) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _sample(data: Any, limit: int) -> str:
    text = json.dumps(data, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "..."


def _decode_blob(value: str | None) -> Any:
    if not value:
        return None
    from rdx_data_mcp import payment

    return payment._decode_json_blob(value)


def summarize_invoice(response: Any) -> dict[str, Any]:
    """What the 402 price quote tells a buyer, and what a discovery index would see."""
    from rdx_data_mcp import payment

    header = response.headers.get("payment-required")
    header_doc = _decode_blob(header)
    body_doc = _json_or_none(response)
    header_req = payment._pick_requirement(header_doc) if isinstance(header_doc, dict) else None
    body_req = payment._pick_requirement(body_doc) if isinstance(body_doc, dict) else None
    header_ok = isinstance(header_req, dict) and bool(header_req.get("payTo") or header_req.get("pay_to"))
    body_ok = isinstance(body_req, dict) and bool(body_req.get("payTo") or body_req.get("pay_to"))
    doc = header_doc if header_ok else (body_doc if body_ok else None)
    out: dict[str, Any] = {
        "source": "header+body" if header_ok and body_ok else "header" if header_ok
        else "body" if body_ok else None,
        "header_bytes": len(header or ""),
    }
    if not isinstance(doc, dict):
        out["readable"] = False
        return out
    requirement = header_req if header_ok else body_req
    invoice = payment._invoice_from_requirement(requirement, doc)
    accepts = doc.get("accepts") or doc.get("paymentRequirements") or []
    if isinstance(accepts, dict):
        accepts = [accepts]
    if not isinstance(accepts, list):
        accepts = []
    resource = doc.get("resource") if isinstance(doc.get("resource"), dict) else {}
    extensions = doc.get("extensions") if isinstance(doc.get("extensions"), dict) else {}
    bazaar = extensions.get("bazaar") if isinstance(extensions.get("bazaar"), dict) else {}
    output_schema = requirement.get("outputSchema") or bazaar.get("schema") or bazaar.get("info")
    description = requirement.get("description") or resource.get("description")
    mime_type = requirement.get("mimeType") or resource.get("mimeType")
    out.update(
        {
            "readable": invoice is not None,
            "x402_version": doc.get("x402Version"),
            "accepts_count": len(accepts),
            "networks_offered": sorted(
                {str(entry.get("network")) for entry in accepts if isinstance(entry, dict)}
            ),
            "scheme": requirement.get("scheme"),
            "network": requirement.get("network"),
            "amount_raw": requirement.get("amount") or requirement.get("maxAmountRequired"),
            "amount_usdc": str(invoice.amount_usdc) if invoice else None,
            "asset": requirement.get("asset"),
            "pay_to": requirement.get("payTo") or requirement.get("pay_to"),
            "max_timeout_seconds": requirement.get("maxTimeoutSeconds"),
            "extra": requirement.get("extra"),
            "resource_url": resource.get("url") or requirement.get("resource"),
            "discovery_bazaar": bool(bazaar),
            "description": (str(description)[:200] if description else None),
            "mime_type": mime_type,
            "output_schema": _schema_summary(output_schema),
            "extensions": sorted(extensions.keys()),
            "error": doc.get("error"),
        }
    )
    return out


def _schema_summary(schema: Any) -> dict[str, Any] | None:
    if not schema:
        return None
    if isinstance(schema, dict):
        return {"present": True, "top_keys": sorted(schema.keys())[:12]}
    return {"present": True}


def summarize_settlement(response: Any) -> dict[str, Any]:
    for name in SETTLEMENT_HEADER_NAMES:
        value = response.headers.get(name)
        if value:
            data = _decode_blob(value)
            if isinstance(data, dict):
                return {
                    "header": name,
                    "success": data.get("success"),
                    "transaction": data.get("transaction") or data.get("txHash") or data.get("transactionHash"),
                    "network": data.get("network"),
                    "payer": data.get("payer"),
                    "error_reason": data.get("errorReason"),
                }
            return {"header": name, "raw": value[:120]}
    gateway = response.headers.get("x-payment-gateway")
    return {"header": None, "x_payment_gateway": gateway[:120] if gateway else None}


# --------------------------------------------------------------------------
# Response body shape
# --------------------------------------------------------------------------

_TS_KEYS = re.compile(
    r"(updated|timestamp|as_of|asof|generated|fetched|computed|refreshed|retrieved|last_refresh|"
    r"snapshot_at|snapshot_time|data_time|server_time|^ts$|^time$|^date$|^datetime$)",
    re.IGNORECASE,
)
_TS_CONTAINERS = {"meta", "metadata", "_meta", "data", "result", "info", "summary", "source"}
MAX_NODES = 200_000


def _parse_timestamp(value: Any) -> tuple[float, bool] | None:
    """(unix seconds, date_only) for epoch numbers and ISO strings."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if 1.4e9 < value < 2.5e9:
            return float(value), False
        if 1.4e12 < value < 2.5e12:
            return float(value) / 1000.0, False
        return None
    if isinstance(value, str) and 8 <= len(value) <= 40:
        text = value.strip().replace("Z", "+00:00").replace("z", "+00:00")
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp(), len(text) <= 10
    return None


def body_shape(data: Any) -> dict[str, Any]:
    now = time.time()
    shape: dict[str, Any] = {"type": type(data).__name__}
    if isinstance(data, dict):
        shape["top_keys"] = list(data.keys())[:40]
        shape["top_key_count"] = len(data)
    elif isinstance(data, list):
        shape["length"] = len(data)

    leaves = nulls = empty = nodes = 0
    max_depth = 0
    arrays: list[tuple[int, str]] = []
    longest: tuple[int, str] | None = None
    stack: list[tuple[Any, str, int]] = [(data, "$", 0)]
    while stack and nodes < MAX_NODES:
        node, path, depth = stack.pop()
        nodes += 1
        max_depth = max(max_depth, depth)
        if isinstance(node, dict):
            if not node:
                empty += 1
            for key, value in node.items():
                stack.append((value, f"{path}.{key}", depth + 1))
        elif isinstance(node, list):
            if not node:
                empty += 1
            arrays.append((len(node), path))
            for index, value in enumerate(node[:2000]):
                stack.append((value, f"{path}[{index}]" if index < 1 else f"{path}[]", depth + 1))
        else:
            leaves += 1
            if node is None:
                nulls += 1
            elif isinstance(node, str) and (longest is None or len(node) > longest[0]):
                longest = (len(node), path)
    arrays.sort(reverse=True)
    seen_paths: set[str] = set()
    top_arrays = []
    for length, path in arrays:
        generic = re.sub(r"\[\d+\]", "[]", path)
        if generic in seen_paths:
            continue
        seen_paths.add(generic)
        top_arrays.append({"path": generic, "length": length})
        if len(top_arrays) == 5:
            break
    shape.update(
        {
            "max_depth": max_depth,
            "leaf_values": leaves,
            "null_values": nulls,
            "empty_containers": empty,
            "largest_arrays": top_arrays,
            "longest_string": {"path": longest[1], "chars": longest[0]} if longest else None,
            "truncated_walk": nodes >= MAX_NODES,
        }
    )

    stamps = []
    candidates: list[tuple[str, Any]] = []
    if isinstance(data, dict):
        for key, value in data.items():
            candidates.append((key, value))
            if isinstance(value, dict) and key.lower() in _TS_CONTAINERS:
                candidates.extend((f"{key}.{sub}", subvalue) for sub, subvalue in value.items())
    for path, value in candidates:
        leaf = path.rsplit(".", 1)[-1]
        if not _TS_KEYS.search(leaf):
            continue
        parsed = _parse_timestamp(value)
        if parsed is None:
            continue
        moment, date_only = parsed
        stamps.append(
            {"path": path, "value": value, "age_seconds": round(now - moment, 1), "date_only": date_only}
        )
    shape["timestamps"] = stamps[:8]

    meta = data.get("meta") if isinstance(data, dict) and isinstance(data.get("meta"), dict) else None
    if meta:
        shape["meta"] = {
            key: meta[key] for key in list(meta.keys())[:15]
            if isinstance(meta[key], (str, int, float, bool)) or meta[key] is None
        }

    empty_result = False
    if isinstance(data, list):
        empty_result = not data
    elif isinstance(data, dict):
        if not data:
            empty_result = True
        else:
            lists = [value for value in data.values() if isinstance(value, list)]
            for key in ("data", "results", "items"):
                inner = data.get(key)
                if isinstance(inner, dict):
                    lists.extend(value for value in inner.values() if isinstance(value, list))
            empty_result = bool(lists) and all(not value for value in lists) and not any(
                isinstance(value, (int, float)) and not isinstance(value, bool) and key not in ("count", "total")
                for key, value in data.items()
            )
    shape["empty_result"] = empty_result

    error_flag = None
    if isinstance(data, dict):
        if data.get("error") or data.get("errors"):
            error_flag = str(data.get("error") or data.get("errors"))[:200]
        elif str(data.get("status", "")).lower() in {"error", "failed", "fail"}:
            error_flag = f"status={data.get('status')}"
        elif data.get("success") is False:
            error_flag = "success=false"
    shape["error_in_body"] = error_flag
    return shape


# --------------------------------------------------------------------------
# Metrics and optimization hints
# --------------------------------------------------------------------------

THRESHOLDS: dict[str, Any] = {
    "paid_server_ms": {"low": 3000, "medium": 5000, "high": 10000},
    "quote_server_ms": {"low": 700, "medium": 1500},
    "client_paid_timeout_seconds": 55,
    "near_timeout_fraction": 0.7,
    "payload_bytes": {"low": 50_000, "medium": 100_000, "high": 512_000},
    "compress_min_bytes": {"low": 2_048, "medium": 20_000},
    "connection_setup_ms": 1500,
    "null_ratio": 0.3,
    "stale_hours": {"realtime": 1, "periodic": 48},
    "min_max_timeout_seconds": 60,
}
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}
_ON_DEMAND_WORDS = (
    "computed on demand", "fetched live", "checked live", "live lookup", "checked on demand",
    "at request time", "parsed on demand", "as of request time",
)


def _median(values: list[float]) -> float | None:
    values = [value for value in values if value is not None]
    return round(statistics.median(values), 1) if values else None


def _server_ms(exchange: dict[str, Any]) -> float | None:
    timing = exchange.get("timing_ms") or {}
    return timing.get("server_wait", timing.get("ttfb", timing.get("total")))


def call_metrics(exchanges: list[dict[str, Any]]) -> dict[str, Any]:
    quotes = [e for e in exchanges if e["phase"] in ("quote", "quote_sample") and e.get("status") == 402]
    warm = [_server_ms(e) for e in quotes if e.get("connection") == "reused"]
    paid = [e for e in exchanges if e["phase"].startswith("paid")]
    final = paid[-1] if paid else None
    first = exchanges[0] if exchanges else None
    served = final if final is not None and final.get("status") and 200 <= final["status"] < 300 else None
    if served is None:  # quotes-only mode, or a service that serves without payment
        served = next(
            (e for e in exchanges if e["phase"] == "quote" and e.get("status") and 200 <= e["status"] < 300),
            None,
        )
    metrics: dict[str, Any] = {
        "quotes_measured": len(quotes),
        "quote_server_ms_median": _median([_server_ms(e) for e in quotes]),
        "quote_server_ms_warm_median": _median(warm),
        "quote_total_ms_first": (first or {}).get("timing_ms", {}).get("total") if first and first["phase"] == "quote" else None,
        "connect_ms": (first or {}).get("timing_ms", {}).get("connect"),
        "tls_ms": (first or {}).get("timing_ms", {}).get("tls"),
        "paid_requests": len(paid),
    }
    if final is not None:
        metrics.update(
            {
                "paid_status": final.get("status"),
                "paid_server_ms": _server_ms(final),
                "paid_total_ms": final.get("timing_ms", {}).get("total"),
                "paid_download_ms": final.get("timing_ms", {}).get("download"),
            }
        )
        if metrics["paid_server_ms"] is not None and metrics["quote_server_ms_median"] is not None:
            metrics["paid_minus_quote_ms"] = round(
                metrics["paid_server_ms"] - metrics["quote_server_ms_median"], 1
            )
    if served is not None:
        metrics.update(
            {
                "payload_bytes": served.get("bytes", {}).get("decoded"),
                "payload_wire_bytes": served.get("bytes", {}).get("on_wire"),
                "content_encoding": served.get("headers", {}).get("content-encoding"),
                "approx_tokens": round((served.get("bytes", {}).get("decoded") or 0) / 4),
            }
        )
    regions = next((e.get("vercel_regions") for e in exchanges if e.get("vercel_regions")), None)
    if regions:
        metrics["vercel_regions"] = regions
    return metrics


def _freshness_class(text: str) -> str:
    lowered = (text or "").lower()
    if any(word in lowered for word in _ON_DEMAND_WORDS):
        return "on_demand"
    if "real-time" in lowered or "realtime" in lowered or "live" in lowered:
        return "realtime"
    return "periodic"


def _level(value: float | None, levels: dict[str, float]) -> str | None:
    if value is None:
        return None
    for severity in ("high", "medium", "low"):
        if severity in levels and value >= levels[severity]:
            return severity
    return None


def build_hints(call: dict[str, Any], quotes_only: bool) -> list[dict[str, Any]]:
    hints: list[dict[str, Any]] = []

    def add(severity: str, code: str, message: str, **evidence: Any) -> None:
        hints.append({"severity": severity, "code": code, "message": message, "evidence": evidence})

    exchanges = call["exchanges"]
    metrics = call["metrics"]
    catalog_price = Decimal(str(call["catalog"]["price_usdc"]))
    first_quote = next((e for e in exchanges if e["phase"] == "quote"), None)
    invoice = next((e["invoice"] for e in exchanges if e.get("invoice")), None)
    paid = [e for e in exchanges if e["phase"].startswith("paid")]
    final = paid[-1] if paid else None
    served = None
    if final is not None and final.get("status") and 200 <= final["status"] < 300:
        served = final

    # ---- payment enforcement and failures ---------------------------------------------
    if first_quote is not None and first_quote.get("status") and 200 <= first_quote["status"] < 300:
        add(
            "high", "payment_not_enforced",
            "The endpoint answered an unpaid request with data instead of HTTP 402: the paywall is "
            "not applied to this route (revenue leak).",
            status=first_quote["status"], path=first_quote.get("path"),
        )
        served = served or first_quote
    if first_quote is not None and first_quote.get("error"):
        local = any(word in first_quote["error"] for word in ("getaddrinfo", "Name or service", "nodename"))
        if local and call.get("status") in GOOD_STATUSES:
            add("low", "client_dns_error",
                "The first attempt failed in this computer's DNS lookup and the retry worked: a "
                "local network blip, not a service problem.", error=first_quote["error"])
        else:
            add("high", "quote_failed", "The unpaid request (price quote) failed.", error=first_quote["error"])
    elif first_quote is not None and first_quote.get("status") not in (None, 402) and not (
        200 <= first_quote["status"] < 300
    ):
        add(
            "high", "quote_failed",
            f"The unpaid request returned HTTP {first_quote['status']} instead of 402.",
            body=first_quote.get("error_body"),
        )
    if final is not None and final.get("error"):
        add(
            "high", "paid_request_failed",
            "The paid request got no answer (timeout or network error). The settlement outcome is "
            "uncertain; the handler must answer well inside the client timeout.",
            error=final["error"], total_ms=final.get("timing_ms", {}).get("total"),
        )
    elif final is not None and final.get("status") and final["status"] >= 300:
        add(
            "high", "paid_request_http_error",
            f"The paid request returned HTTP {final['status']}. Check that the service does not "
            "settle a payment when it then fails, and validate inputs before asking for payment.",
            body=final.get("error_body"),
        )
    if call.get("attempts", 1) > 1:
        add("medium", "needed_retry", "The call needed a retry (timeout, network error or 5xx).",
            attempts=call.get("attempts"))

    # ---- the 402 invoice --------------------------------------------------------------
    if first_quote is not None and first_quote.get("status") == 402:
        if not invoice or not invoice.get("readable"):
            add("high", "invoice_unreadable", "The 402 answer has no readable x402 invoice.")
        else:
            amount = invoice.get("amount_usdc")
            if amount is not None and abs(Decimal(amount) - catalog_price) > TOLERANCE:
                add(
                    "medium", "price_mismatch",
                    f"The invoice asks {amount} USDC but the rdx-data-mcp catalog says "
                    f"{catalog_price} USDC. Align the service price and the catalog/README.",
                    invoice_usdc=amount, catalog_usdc=str(catalog_price),
                )
            version = invoice.get("x402_version")
            if version not in (2, "2"):
                add("medium", "x402_v1_invoice",
                    "The invoice is not x402 v2. v2 clients expect a PAYMENT-REQUIRED header and "
                    "a PAYMENT-SIGNATURE request header.", x402_version=version)
            elif invoice.get("source") == "body":
                add("low", "invoice_header_missing",
                    "The x402 v2 invoice is only in the JSON body; v2 clients read the Base64 "
                    "PAYMENT-REQUIRED header.")
            missing = [
                name for name, value in (
                    ("description", invoice.get("description")),
                    ("mimeType", invoice.get("mime_type")),
                    ("outputSchema", invoice.get("output_schema")),
                ) if not value
            ]
            if missing:
                add("low", "invoice_metadata_missing",
                    "The invoice lacks " + ", ".join(missing) + ". Agents and x402 discovery "
                    "indexes (Bazaar) use these to decide whether a call is worth paying for.",
                    missing=missing)
            timeout = invoice.get("max_timeout_seconds")
            try:
                timeout_value = int(timeout) if timeout is not None else None
            except (TypeError, ValueError):
                timeout_value = None
            paid_total = metrics.get("paid_total_ms")
            if timeout_value is not None and paid_total is not None and paid_total / 1000 > timeout_value * 0.5:
                add("medium", "authorization_window_tight",
                    f"The paid request took {paid_total / 1000:.1f}s, more than half of "
                    f"maxTimeoutSeconds={timeout_value}. A slow answer can outlive the signed "
                    "authorization; raise maxTimeoutSeconds or speed up the handler.",
                    max_timeout_seconds=timeout_value)
            elif timeout_value is not None and timeout_value < THRESHOLDS["min_max_timeout_seconds"]:
                add("low", "short_authorization_window",
                    f"maxTimeoutSeconds={timeout_value} is short; 60-300 s leaves room for retries.",
                    max_timeout_seconds=timeout_value)

    # ---- latency ----------------------------------------------------------------------
    quote_level = _level(metrics.get("quote_server_ms_median"), THRESHOLDS["quote_server_ms"])
    if quote_level:
        add(quote_level, "slow_price_quote",
            f"The 402 price quote takes {metrics['quote_server_ms_median']:.0f} ms on the server. "
            "It should return before any upstream, database or cache work: check payment first, "
            "and keep the paywall middleware ahead of slow initialisation.",
            quote_server_ms_median=metrics.get("quote_server_ms_median"),
            warm_median=metrics.get("quote_server_ms_warm_median"))
    paid_level = _level(metrics.get("paid_server_ms"), THRESHOLDS["paid_server_ms"])
    if served is not None and paid_level:
        add(paid_level, "slow_paid_response",
            f"The paid request spends {metrics['paid_server_ms'] / 1000:.1f}s on the server "
            f"({(metrics.get('paid_minus_quote_ms') or 0) / 1000:.1f}s more than the quote): handler "
            "work plus payment verification and on-chain settlement. Cache or precompute upstream "
            "data (cron + KV), run independent upstream calls in parallel, and set short upstream "
            "timeouts.",
            paid_server_ms=metrics.get("paid_server_ms"),
            paid_minus_quote_ms=metrics.get("paid_minus_quote_ms"))
    paid_total = metrics.get("paid_total_ms")
    limit_ms = THRESHOLDS["client_paid_timeout_seconds"] * 1000
    if paid_total is not None and paid_total >= limit_ms * THRESHOLDS["near_timeout_fraction"]:
        add("high", "near_client_timeout",
            f"The paid request took {paid_total / 1000:.1f}s; rdx-data-mcp waits {limit_ms / 1000:.0f}s "
            "and many MCP clients give up near 60s.", paid_total_ms=paid_total)
    setup = (metrics.get("connect_ms") or 0) + (metrics.get("tls_ms") or 0)
    if setup >= THRESHOLDS["connection_setup_ms"]:
        add("low", "slow_connection_setup",
            f"Opening the connection (TCP + TLS) took {setup:.0f} ms.", connect_ms=metrics.get("connect_ms"),
            tls_ms=metrics.get("tls_ms"))

    # ---- settlement receipt and caching -------------------------------------------------
    if served is not None and served is final:
        settlement = served.get("settlement") or {}
        if not settlement.get("header"):
            add("medium", "no_settlement_receipt",
                "The paid answer has no PAYMENT-RESPONSE header, so buyers cannot see the "
                "settlement transaction. Return the facilitator's settle result (Base64 JSON with "
                "success, transaction, network, payer).",
                headers_seen=[n for n in served.get("header_names", []) if "pay" in n])
        elif settlement.get("success") is False:
            add("high", "settlement_failed", "The settlement receipt reports success=false.",
                error_reason=settlement.get("error_reason"))
        headers = served.get("headers", {})
        if settlement.get("header") and headers.get("access-control-allow-origin"):
            exposed = (headers.get("access-control-expose-headers") or "").lower()
            if settlement["header"] not in exposed and "*" not in exposed:
                add("low", "receipt_not_exposed_to_browsers",
                    f"Browser clients cannot read {settlement['header']}: add it to "
                    "Access-Control-Expose-Headers.")
    if served is not None:
        headers = served.get("headers", {})
        cache_control = (headers.get("cache-control") or "").lower()
        ages = [int(n) for n in re.findall(r"(?:s-maxage|max-age)\s*=\s*(\d+)", cache_control)]
        shared_ttl = int(m.group(1)) if (m := re.search(r"s-maxage\s*=\s*(\d+)", cache_control)) else None
        # "public, max-age=0, must-revalidate" is Vercel's default and is never served from cache.
        if not ("private" in cache_control or "no-store" in cache_control) and (
            (shared_ttl or 0) > 0 or ("public" in cache_control and any(age > 0 for age in ages))
        ):
            add("high", "paid_response_shared_cacheable",
                "The paid answer is cacheable by shared caches (Cache-Control: "
                f"{headers.get('cache-control')}). A CDN could hand it to unpaid callers. Send "
                "'private, no-store' on paid answers and cache upstream data inside the service.",
                cache_control=headers.get("cache-control"))
        cdn = (headers.get("x-vercel-cache") or headers.get("cf-cache-status") or "").upper()
        if cdn in ("HIT", "STALE", "PRERENDER"):
            add("high", "paid_response_from_cdn_cache",
                f"The paid answer came from the CDN cache ({cdn}): the payment middleware may not "
                "have run.", cdn_cache=cdn)

    # ---- payload ------------------------------------------------------------------------
    if served is not None:
        size = served.get("bytes", {}).get("decoded") or 0
        size_level = _level(size, THRESHOLDS["payload_bytes"])
        if size_level:
            add(size_level, "large_payload",
                f"The answer is {size / 1024:.0f} KB (about {size // 4:,} tokens for an agent). "
                "Offer limit/fields parameters, trim long text, or paginate.",
                bytes=size, largest_arrays=(served.get("body_shape") or {}).get("largest_arrays"))
        encoding = served.get("headers", {}).get("content-encoding")
        compress_level = _level(size, THRESHOLDS["compress_min_bytes"])
        if compress_level and not encoding:
            add(compress_level, "no_compression",
                f"A {size / 1024:.1f} KB answer is sent uncompressed; enable gzip or brotli.",
                bytes=size)
        shape = served.get("body_shape") or {}
        if shape.get("type") == "non-json":
            add("low", "non_json_response", "The answer is not JSON.",
                content_type=shape.get("content_type"))
        if shape.get("error_in_body"):
            add("high", "error_in_success_body",
                "The answer is HTTP 2xx but its body reports an error; the buyer paid for a failure. "
                "Return a 4xx/5xx (not settled) instead.", error=shape.get("error_in_body"))
        if shape.get("empty_result"):
            add("medium", "empty_paid_result",
                "The answer contains no data rows. Decide before charging (404/204 without "
                "settlement) or document why an empty result is worth paying for.")
        leaves = shape.get("leaf_values") or 0
        if leaves >= 10 and (shape.get("null_values") or 0) / leaves > THRESHOLDS["null_ratio"]:
            add("low", "many_null_fields",
                f"{shape['null_values']} of {leaves} values are null; drop empty fields to save tokens.",
                null_values=shape.get("null_values"), leaf_values=leaves)

        # ---- freshness --------------------------------------------------------------------
        freshness = call["catalog"].get("freshness") or ""
        kind = _freshness_class(freshness)
        stamps = shape.get("timestamps") or []
        if stamps:
            ages = [
                stamp["age_seconds"] - (86400 if stamp.get("date_only") else 0) for stamp in stamps
            ]
            newest = min(ages)
            if newest < -300:
                add("low", "future_timestamp",
                    "A data timestamp lies in the future (clock skew or a wrong time zone).",
                    timestamps=stamps)
            elif kind != "on_demand":
                limit_hours = THRESHOLDS["stale_hours"]["realtime" if kind == "realtime" else "periodic"]
                if newest > limit_hours * 3600:
                    add("medium", "stale_data",
                        f"The newest data timestamp is {newest / 3600:.1f} h old, but the catalog "
                        f"promises: '{freshness}'. Check the refresh job (cron) and cache TTL.",
                        timestamps=stamps)
        elif "timestamp" in freshness.lower():
            add("low", "missing_timestamp",
                "The catalog tells agents to read a timestamp in the response, but none was found "
                "at the top level or in meta.")
    elif quotes_only:
        pass
    hints.sort(key=lambda hint: SEVERITY_ORDER[hint["severity"]])
    return hints


# --------------------------------------------------------------------------
# Plan, wallet and balance
# --------------------------------------------------------------------------


def wallet_address() -> str:
    """Public address of BUYER_PRIVATE_KEY (never the key itself)."""
    key = os.environ.get("BUYER_PRIVATE_KEY", "").strip()
    if not key:
        return DEAD_ADDRESS
    try:
        from eth_account import Account

        return Account.from_key(key if key.startswith("0x") else "0x" + key).address
    except Exception:
        return DEAD_ADDRESS


def tool_info(name: str) -> Any:
    from rdx_data_mcp.catalog import BY_NAME

    return BY_NAME[name]


def price_of(name: str) -> Decimal:
    return tool_info(name).price_usdc


def build_plan(
    only: list[str] | None, variants: bool, address: str, quant_probe: bool = False
) -> list[Case]:
    from rdx_data_mcp.catalog import BY_NAME

    if only:
        unknown = [name for name in only if name not in BY_NAME]
        if unknown:
            raise SystemExit("Unknown tool name(s): " + ", ".join(unknown))
    if quant_probe:
        cases = list(QUANT_PROBE_CASES)
        only = None
    else:
        cases = list(DEFAULT_CASES) + (list(VARIANT_CASES) if variants else [])
    plan: list[Case] = []
    for case in cases:
        if only and case.name not in only:
            continue
        kwargs = {
            key: (address if value == "{WALLET}" else copy.deepcopy(value))
            for key, value in case.kwargs.items()
        }
        plan.append(Case(case.name, kwargs, case.label))
    return plan


def plan_total(plan: list[Case]) -> Decimal:
    return sum((price_of(case.name) for case in plan), Decimal("0"))


def print_plan(plan: list[Case], total: Decimal, address: str, quotes_only: bool, samples: int) -> None:
    services = sorted({tool_info(case.name).service for case in plan})
    if quotes_only:
        print("Mode: FREE price quotes only (HTTP 402). Nothing is signed or paid.")
    else:
        print(f"Wallet: {address}")
        print("Network: Base mainnet (chain 8453), x402 v2 signed authorizations (no ETH needed)")
    print(f"Extra free quotes per endpoint: {samples}\n")
    for index, case in enumerate(plan, start=1):
        label = f"  [{case.label}]" if case.label else ""
        info = tool_info(case.name)
        price = "free quote" if quotes_only else f"{info.price_usdc} USDC"
        print(f"  {index:>2}  {info.service + '.rdxdata.xyz':<28} {case.name:<40} {price:>11}{label}")
    cost = "0 USDC (quotes only)" if quotes_only else f"{total} USDC"
    print(f"\n  {len(plan)} call(s) on {len(services)} service(s), total {cost}")


def _rpc_urls() -> list[str]:
    urls = []
    custom = os.environ.get("BASE_RPC_URL", "").strip()
    if custom:
        urls.append(custom)
    urls.extend(url for url in PUBLIC_BASE_RPCS if url not in urls)
    return urls


def read_usdc_balance(address: str) -> Decimal | None:
    """USDC held by the wallet on Base via a plain JSON-RPC eth_call (no web3 needed)."""
    if address == DEAD_ADDRESS:
        return None
    import httpx

    data = "0x70a08231" + address.lower().removeprefix("0x").rjust(64, "0")
    for url in _rpc_urls():
        try:
            with httpx.Client(timeout=15) as client:
                chain = client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []})
                if int(chain.json()["result"], 16) != BASE_CHAIN_ID:
                    continue
                reply = client.post(
                    url,
                    json={
                        "jsonrpc": "2.0", "id": 2, "method": "eth_call",
                        "params": [{"to": BASE_USDC, "data": data}, "latest"],
                    },
                )
                raw = int(reply.json()["result"], 16)
                return Decimal(raw) / Decimal(10**6)
        except Exception:
            continue
    return None


# --------------------------------------------------------------------------
# Classifying results
# --------------------------------------------------------------------------


def _decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def classify(result: dict[str, Any], price: Decimal) -> dict[str, Any]:
    """Turn one paid tool result into a status, tx hash and amount paid."""
    meta = result.get("_rdx_payment") or {}
    error = result.get("error")
    tx_hash = meta.get("tx_hash")
    paid = _decimal(meta.get("amount_usdc")) if meta.get("protocol") == "x402" else None

    if not error:
        protocol = meta.get("protocol")
        if protocol == "x402" and paid is not None:
            if abs(paid - price) > TOLERANCE:
                status = "OK_PRICE_DIFF"
            elif not tx_hash:
                status = "OK_NO_TX_HASH"
            else:
                status = "OK"
        elif protocol == "none":
            status = "NO_PAYMENT_ASKED"
        else:
            status = "OK_UNKNOWN_RAIL"
        return {"status": status, "tx_hash": tx_hash, "paid_usdc": paid, "error": None}

    if error == "http_error" and meta.get("protocol") == "x402":
        status = f"HTTP_{result.get('status_code')}_AFTER_SIGNING"
        paid = None
    elif error == "http_error":
        status = f"HTTP_{result.get('status_code')}"
    elif error == "payment_not_accepted":
        status = "REJECTED"
        paid = None
    elif error == "payment_outcome_unknown":
        status = "UNKNOWN_OUTCOME"
        paid = None
    else:
        status = f"ERROR:{error}"
    return {"status": status, "tx_hash": tx_hash, "paid_usdc": paid, "error": error}


def classify_quote(result: dict[str, Any]) -> dict[str, Any]:
    """Quotes-only mode: a 402 setup guide is the expected answer."""
    error = result.get("error")
    meta = result.get("_rdx_payment") or {}
    if error == "payment_required":
        status = "QUOTED"
    elif not error and meta.get("protocol") == "none":
        status = "SERVED_FREE"
    elif error == "http_error":
        status = f"HTTP_{result.get('status_code')}"
    else:
        status = f"ERROR:{error}" if error else "UNEXPECTED"
    return {"status": status, "tx_hash": None, "paid_usdc": None, "error": error}


GOOD_STATUSES = frozenset({"OK", "OK_NO_TX_HASH", "QUOTED"})


def _retryable(result: dict[str, Any]) -> bool:
    error = result.get("error")
    if error in ("timeout", "network_error"):
        return True
    meta = result.get("_rdx_payment") or {}
    return (
        error == "http_error"
        and meta.get("protocol") == "x402"
        and int(result.get("status_code") or 0) >= 500
    )


async def run_case(server: Any, case: Case, sleep: Any = asyncio.sleep) -> tuple[dict[str, Any], int]:
    """Call one tool; a retry re-sends the saved authorization, so it can never pay twice."""
    attempts = 0
    rounds = 0
    while True:
        attempts += 1
        result = await getattr(server, case.name)(**case.kwargs)
        if case.name == QUANT_TOOL and rounds < MAX_DISCOVERY_ROUNDS:
            missing = _missing_parameter(result)
            params = case.kwargs.get("params")
            if missing and isinstance(params, dict) and missing not in params:
                rounds += 1
                attempts -= 1  # a 422 is not charged and is not a retry
                params[missing] = _sample_for(missing)
                print(f"      422: adding the missing input {missing!r} and asking again", flush=True)
                continue
        if _retryable(result) and attempts < ATTEMPTS:
            print(f"      {result.get('error')}; retrying once with the same authorization", flush=True)
            await sleep(RETRY_WAIT_SECONDS)
            continue
        return result, attempts


async def take_quote_samples(request: Any, count: int, sleep: Any = asyncio.sleep) -> None:
    """Extra unpaid requests on one connection: free 402 answers that time the paywall itself."""
    from rdx_data_mcp import payment

    RECORDER.sampling = True
    try:
        async with payment._make_client() as client:
            for _ in range(count):
                try:
                    await payment._send(client, request)
                except Exception:
                    pass  # recorded with its error
                await sleep(PAUSE_BETWEEN_QUOTES_SECONDS)
    finally:
        RECORDER.sampling = False


# --------------------------------------------------------------------------
# Running everything
# --------------------------------------------------------------------------


async def preflight_trace(sleep: Any = asyncio.sleep) -> str:
    """One free unpaid request with connection tracing on; turn tracing off if it misbehaves."""
    from rdx_data_mcp import payment

    request = payment._Request("GET", "https://pulse.rdxdata.xyz/v1/pulse/market", None, None)
    try:
        async with payment._make_client() as client:
            await payment._rdx_profile_original_send(client, request)
        return "on"
    except TypeError:
        RECORDER.trace_enabled = False
        return "off (this httpx/httpcore does not accept the trace hook)"
    except Exception as exc:
        return f"unchecked ({type(exc).__name__})"


async def run_all(
    server: Any,
    plan: list[Case],
    *,
    quotes_only: bool,
    samples: int,
    sleep: Any = asyncio.sleep,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    halted: str | None = None
    for index, case in enumerate(plan, start=1):
        info = tool_info(case.name)
        price = info.price_usdc
        base = {
            "tool": case.name,
            "label": case.label,
            "service": info.service,
            "host": f"{info.service}.rdxdata.xyz",
            "method": info.method,
            "path": info.path,
            "inputs": case.kwargs,
            "catalog": {"price_usdc": str(price), "freshness": info.freshness},
        }
        if halted:
            call = {**base, "status": "SKIPPED", "note": halted, "exchanges": [], "metrics": {}, "hints": [],
                    "response_data": None}
            calls.append(call)
            _print_call(index, len(plan), call)
            continue

        RECORDER.start_case()
        started = time.monotonic()
        try:
            result, attempts = await run_case(server, case, sleep)
            seconds = time.monotonic() - started
            if samples and RECORDER.first_quote_request is not None:
                await take_quote_samples(RECORDER.first_quote_request, samples, sleep)
        finally:
            exchanges = RECORDER.stop_case()

        outcome = classify_quote(result) if quotes_only else classify(result, price)
        served_paid = any(
            e["phase"].startswith("paid") and e.get("status") and 200 <= e["status"] < 300
            for e in exchanges
        )
        if not quotes_only and served_paid and not outcome["status"].startswith("OK"):
            # HTTP 2xx after payment, but the body carries an "error" key: paid for a failure.
            meta = result.get("_rdx_payment") or {}
            outcome = {
                "status": "PAID_BODY_ERROR",
                "tx_hash": meta.get("tx_hash"),
                "paid_usdc": _decimal(meta.get("amount_usdc")),
                "error": outcome["error"],
            }
        call = {
            **base,
            "inputs": case.kwargs,  # the quant probe may have added inputs
            "status": outcome["status"],
            "tx_hash": outcome["tx_hash"],
            "paid_usdc": str(outcome["paid_usdc"]) if outcome["paid_usdc"] is not None else None,
            "error": outcome["error"],
            "attempts": attempts,
            "seconds": round(seconds, 2),
            "exchanges": exchanges,
        }
        call["metrics"] = call_metrics(exchanges)
        call["hints"] = build_hints(call, quotes_only)
        call["response_data"] = _take_response_data(exchanges)
        if outcome["error"] and outcome["status"] not in GOOD_STATUSES:
            call["error_detail"] = _sample({k: v for k, v in result.items() if k != "_rdx_payment"}, 600)
        calls.append(call)
        _print_call(index, len(plan), call)

        if not quotes_only and outcome["error"] in STOP_CODES:
            halted = f"stopped after {case.name}: {outcome['error']}"
            print(f"      STOPPING: {halted}. The remaining calls are skipped.", flush=True)
        else:
            await sleep(PAUSE_BETWEEN_CALLS_SECONDS)
    return calls


def _take_response_data(exchanges: list[dict[str, Any]]) -> Any:
    """The data the API returned for this call (the last 2xx answer), moved out of the exchanges
    so it appears once, at the top of the call record."""
    for exchange in reversed(exchanges):
        if "body" in exchange and exchange.get("status") and 200 <= exchange["status"] < 300:
            body = exchange.pop("body")
            exchange["body_moved_to"] = "response_data"
            return body
    return None


def _fmt_ms(value: float | None) -> str:
    return "-" if value is None else f"{value:,.0f} ms"


def _print_call(index: int, total: int, call: dict[str, Any]) -> None:
    metrics = call.get("metrics") or {}
    tx = call.get("tx_hash")
    tx_text = f" tx {tx[:10]}...{tx[-6:]}" if tx else ""
    size = metrics.get("payload_bytes")
    size_text = f"  {size / 1024:.1f} KB" if size is not None else ""
    counts = {"high": 0, "medium": 0, "low": 0}
    for hint in call.get("hints", []):
        counts[hint["severity"]] += 1
    hint_text = "  hints " + "/".join(f"{counts[k]}{k[0].upper()}" for k in ("high", "medium", "low"))
    label = f" [{call['label']}]" if call.get("label") else ""
    print(
        f"[{index:>2}/{total}] {call['status']:<24} {call['tool']}{label}  quote "
        f"{_fmt_ms(metrics.get('quote_server_ms_median'))}  paid {_fmt_ms(metrics.get('paid_server_ms'))}"
        f"{size_text}{tx_text}{hint_text}",
        flush=True,
    )
    if call["status"] not in GOOD_STATUSES and call.get("error_detail"):
        print(f"      {call['error_detail'][:300]}", flush=True)
    for hint in call.get("hints", []):
        if hint["severity"] == "high":
            print(f"      HIGH {hint['code']}: {hint['message'][:160]}", flush=True)


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


def _metric_values(calls: list[dict[str, Any]], key: str) -> list[Any]:
    return [c["metrics"][key] for c in calls if (c.get("metrics") or {}).get(key) is not None]


def build_report(
    calls: list[dict[str, Any]],
    *,
    mode: str,
    address: str,
    before: Decimal | None,
    after: Decimal | None,
    trace_state: str,
    samples: int,
) -> dict[str, Any]:
    from rdx_data_mcp import __version__

    try:
        import httpx

        httpx_version = httpx.__version__
    except Exception:
        httpx_version = None

    paid_reported = sum(
        (Decimal(call["paid_usdc"]) for call in calls if call.get("paid_usdc")), Decimal("0")
    )
    spent = (before - after) if before is not None and after is not None else None

    services: dict[str, dict[str, Any]] = {}
    for call in calls:
        entry = services.setdefault(
            call["host"],
            {"tools": [], "calls": 0, "statuses": [], "issues": [], "worst": None, "metrics": {}},
        )
        entry["calls"] += 1
        if call["tool"] not in entry["tools"]:
            entry["tools"].append(call["tool"])
        entry["statuses"].append(call["status"])
        for hint in call.get("hints", []):
            entry["issues"].append({"tool": call["tool"], "label": call.get("label") or None, **hint})
    for host, entry in services.items():
        host_calls = [call for call in calls if call["host"] == host]
        entry["metrics"] = {
            "quote_server_ms_median": _median(_metric_values(host_calls, "quote_server_ms_median")),
            "quote_server_ms_warm_median": _median(_metric_values(host_calls, "quote_server_ms_warm_median")),
            "paid_server_ms_max": max(_metric_values(host_calls, "paid_server_ms"), default=None),
            "payload_bytes_max": max(_metric_values(host_calls, "payload_bytes"), default=None),
            "vercel_regions": next(iter(_metric_values(host_calls, "vercel_regions")), None),
        }
        entry["issues"].sort(key=lambda hint: SEVERITY_ORDER[hint["severity"]])
        entry["worst"] = entry["issues"][0]["severity"] if entry["issues"] else None

    all_hints = [(call, hint) for call in calls for hint in call.get("hints", [])]
    by_severity = {level: 0 for level in ("high", "medium", "low")}
    by_code: dict[str, int] = {}
    for _, hint in all_hints:
        by_severity[hint["severity"]] += 1
        by_code[hint["code"]] = by_code.get(hint["code"], 0) + 1

    def ranking(key: str, limit: int = 8) -> list[dict[str, Any]]:
        rows = [c for c in calls if c.get("metrics", {}).get(key) is not None]
        rows.sort(key=lambda c: c["metrics"][key], reverse=True)
        return [{"tool": c["tool"], "host": c["host"], key: c["metrics"][key]} for c in rows[:limit]]

    priority = sorted(all_hints, key=lambda pair: SEVERITY_ORDER[pair[1]["severity"]])
    report = {
        "schema": SCHEMA,
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "mode": mode,
        "client": {
            "rdx_data_mcp": __version__,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "httpx": httpx_version,
            "connection_tracing": trace_state,
            "extra_free_quotes_per_endpoint": samples,
        },
        "wallet": None if mode == "quotes-only" else address,
        "usdc": {
            "before": str(before) if before is not None else None,
            "after": str(after) if after is not None else None,
            "spent_on_chain": str(spent) if spent is not None else None,
            "paid_reported": str(paid_reported),
            "reconciled": (abs(spent - paid_reported) <= TOLERANCE) if spent is not None else None,
        },
        "summary": {
            "services_tested": len(services),
            "calls": len(calls),
            "calls_good": sum(1 for c in calls if c["status"] in GOOD_STATUSES),
            "calls_with_problems": [
                {"tool": c["tool"], "label": c.get("label") or None, "status": c["status"]}
                for c in calls if c["status"] not in GOOD_STATUSES
            ],
            "issues_by_severity": by_severity,
            "issues_by_code": dict(sorted(by_code.items(), key=lambda kv: -kv[1])),
            "slowest_paid_server_ms": ranking("paid_server_ms"),
            "slowest_quote_server_ms": ranking("quote_server_ms_median"),
            "largest_payload_bytes": ranking("payload_bytes"),
            "priority": [
                f"{hint['severity'].upper()} {call['host']} {call['tool']}: {hint['code']} - {hint['message']}"
                for call, hint in priority[:40]
            ],
        },
        "services": services,
        "calls": calls,
        "how_to_read": {
            "timing_ms": "total = whole exchange; ttfb = until response headers; download = body; "
            "connect/tls = new connection only; server_wait = request sent -> headers received "
            "(present when connection tracing is on, otherwise ttfb stands in).",
            "response_data": "the complete JSON (or text) the API returned for the call: the paid "
            "answer, or the free answer when a route served data without payment. null when no data "
            "was returned (402 in quotes-only mode, errors: see exchanges[].error_body).",
            "phases": "quote = first unpaid request (402); quote_sample = extra free unpaid "
            "requests on one connection; paid = request carrying PAYMENT-SIGNATURE; "
            "paid_resent = the same authorization re-sent after a timeout or 5xx.",
            "paid_minus_quote_ms": "extra server time of the paid request over the quote: handler "
            "work + facilitator verify + on-chain settle.",
            "thresholds": THRESHOLDS,
            "statuses": "OK = served + settlement tx; OK_NO_TX_HASH = served and charged, no "
            "receipt header; OK_PRICE_DIFF = served at a price other than the catalog's; "
            "PAID_BODY_ERROR = HTTP 2xx after payment but the body reports an error; QUOTED = free "
            "402 (quotes-only); SERVED_FREE / NO_PAYMENT_ASKED = data without payment; "
            "HTTP_xxx_AFTER_SIGNING = a signed authorization was sent and the service failed.",
        },
    }
    return report


def print_summary(report: dict[str, Any], out: Path) -> None:
    summary = report["summary"]
    usdc = report["usdc"]
    print("\n==== Summary ====")
    print(f"Services tested       : {summary['services_tested']}  ({summary['calls']} calls, "
          f"{summary['calls_good']} good)")
    if report["mode"] != "quotes-only":
        print(f"USDC paid (reported)  : {usdc['paid_reported']}")
        if usdc["spent_on_chain"] is not None:
            verdict = "matches" if usdc["reconciled"] else "DOES NOT MATCH"
            print(f"USDC before / after   : {usdc['before']} / {usdc['after']}")
            print(f"USDC spent on chain   : {usdc['spent_on_chain']}  ({verdict} the reported total)")
        else:
            print("USDC balance check    : skipped (RPC unreachable)")
    sev = summary["issues_by_severity"]
    print(f"Optimization hints    : {sev['high']} high, {sev['medium']} medium, {sev['low']} low")
    for problem in summary["calls_with_problems"]:
        print(f"  PROBLEM {problem['status']:<24} {problem['tool']}")
    if summary["slowest_paid_server_ms"]:
        print("Slowest paid answers  :")
        for row in summary["slowest_paid_server_ms"][:5]:
            print(f"  {row['paid_server_ms']:>9,.0f} ms  {row['tool']}")
    shown = [line for line in summary["priority"] if not line.startswith("LOW")][:15]
    if shown:
        print("Top items to fix      :")
        for line in shown:
            print(f"  {line[:170]}")
    if report.get("wallet"):
        print(f"Wallet on Basescan    : https://basescan.org/address/{report['wallet']}#tokentxns")
    print(f"Profile written to    : {out}")


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Profile every RDX endpoint over x402.")
    parser.add_argument("--quotes-only", action="store_true",
                        help="free: only unpaid requests (HTTP 402), nothing is signed")
    parser.add_argument("--dry-run", action="store_true", help="show the plan and cost, pay nothing")
    parser.add_argument("--variants", action="store_true", help="also the filtered URL variants (+0.18 USDC)")
    parser.add_argument("--quant-probe", action="store_true", help="all 8 quant models (0.016 USDC)")
    parser.add_argument("--only", default="", help="comma-separated tool names")
    parser.add_argument("--quote-samples", type=int, default=3,
                        help="extra free unpaid quotes per endpoint (default 3, 0 to skip)")
    parser.add_argument("--sample-only", action="store_true",
                        help="keep only a short sample of each response instead of the full data")
    parser.add_argument("--sample-chars", type=int, default=1200,
                        help="characters kept per response with --sample-only (default 1200)")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help=f"output file (default {DEFAULT_OUT})")
    parser.add_argument("--no-trace", action="store_true", help="do not trace connection timings")
    parser.add_argument("--yes", action="store_true", help="skip the YES confirmation prompt")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    samples = max(0, min(args.quote_samples, 10))
    RECORDER.sample_chars = max(200, args.sample_chars)
    RECORDER.full_body = not args.sample_only
    RECORDER.trace_enabled = not args.no_trace
    if args.quotes_only:
        os.environ.pop("BUYER_PRIVATE_KEY", None)  # in-process only: nothing can be signed
    only = [name.strip() for name in args.only.split(",") if name.strip()]
    address = wallet_address()
    plan = build_plan(only, args.variants, address, args.quant_probe)
    if not plan:
        print("Nothing to test.")
        return 2
    total = plan_total(plan)
    print_plan(plan, total, address, args.quotes_only, samples)
    if args.dry_run:
        print("\nDry run: nothing was sent.")
        return 0

    from rdx_data_mcp import __version__

    if tuple(int(part) for part in __version__.split(".")[:2]) < (2, 3):
        print(f"\nrdx-data-mcp {__version__} is installed; this needs 2.3.0 or newer.")
        return 2

    before = None
    if not args.quotes_only:
        if not os.environ.get("BUYER_PRIVATE_KEY", "").strip():
            print("\nBUYER_PRIVATE_KEY is not set in this terminal. Export it first (it is never "
                  "printed), or run with --quotes-only for the free part.")
            return 2
        try:
            import eth_account  # noqa: F401
        except ImportError:
            print("\nThe 'eth-account' package is missing: run  uv pip install -e \".[dev]\"  first.")
            return 2
        if address == DEAD_ADDRESS:
            print("\nBUYER_PRIVATE_KEY is not a valid private key.")
            return 2
        before = read_usdc_balance(address)
        if before is None:
            print("\nBalance check skipped (Base RPC unreachable).")
        else:
            print(f"\nUSDC balance now: {before} (Base)")
            if before < total + USDC_MARGIN:
                print(f"Not enough USDC: need at least {total + USDC_MARGIN}. Fund the wallet on Base and retry.")
                return 2
        if not args.yes:
            answer = input(f"\nType YES to pay up to {total} USDC from this wallet: ")
            if answer.strip() != "YES":
                print("Cancelled; nothing was paid.")
                return 1

    from rdx_data_mcp import payment, server

    for noisy in ("httpx", "httpx2", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)  # one log line per request is too noisy
    install_instrumentation(payment)
    trace_state = "off (--no-trace)"
    if RECORDER.trace_enabled:
        trace_state = asyncio.run(preflight_trace())
    print(f"\nConnection tracing: {trace_state}")
    print("Running (a paid call takes a few seconds; wallet intelligence about 30 s)...\n", flush=True)
    calls = asyncio.run(run_all(server, plan, quotes_only=args.quotes_only, samples=samples))
    after = None
    if before is not None:
        time.sleep(5)  # let the last settlement land before reading the balance
        after = read_usdc_balance(address)
    mode = "quotes-only" if args.quotes_only else "paid"
    report = build_report(
        calls, mode=mode, address=address, before=before, after=after,
        trace_state=trace_state, samples=samples,
    )
    out = Path(args.out).expanduser()
    try:
        out.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    except OSError as exc:
        print(f"Could not write {out}: {exc}")
        return 1
    print_summary(report, out)
    return 0 if all(call["status"] in GOOD_STATUSES for call in calls) else 1


if __name__ == "__main__":
    sys.exit(main())
