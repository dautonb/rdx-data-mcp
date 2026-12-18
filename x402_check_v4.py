#!/usr/bin/env python3
"""Live x402 test of every rdx-data-mcp tool (version 2.3.0+): one process, real USDC on Base.

Run it inside the rdx-data-mcp venv, with BUYER_PRIVATE_KEY exported (a dedicated,
low-balance wallet only):

    python x402_check_v4.py --dry-run     # show the plan and the cost, pay nothing
    python x402_check_v4.py --only get_crypto_market_pulse    # one 0.001 USDC call first
    python x402_check_v4.py               # 1 call per paid tool (about 0.52 USDC)
    python x402_check_v4.py --variants    # also the filtered/variant endpoints
    python x402_check_v4.py --quant-probe # all 8 quant models (about 0.016 USDC), prints the inputs each accepts

How it pays: the wallet only SIGNS an x402 v2 authorization; the service's facilitator
settles it on Base. No ETH is needed. Funds move only when the service accepts the call.

Safety:
  * SKYFIRE_API_KEY is ignored (removed from this process only) so that every call goes
    through x402.
  * RDX_MAX_PAYMENT_USDC is forced to 0.10 (the dearest tool) for this process only.
  * The private key is never printed or written. The report file holds only the public
    wallet address, tx hashes, amounts and a short preview of each response.
  * Re-running the whole script signs NEW authorizations and pays again for calls that
    already succeeded. After a failure use --only for the tools that failed.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

# In-process only: force the x402 rail and size the per-call cap for the dearest tool.
os.environ.pop("SKYFIRE_API_KEY", None)
os.environ.pop("RDX_SKYFIRE_TOKEN_TYPE", None)
os.environ["RDX_MAX_PAYMENT_USDC"] = "0.10"
os.environ.setdefault("BASE_RPC_URL", "https://mainnet.base.org")  # only for the optional balance check

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles
    except Exception:
        pass

BASE_CHAIN_ID = 8453
BASE_USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
DEAD_ADDRESS = "0x000000000000000000000000000000000000dEaD"
REPORT_PATH = Path.home() / "x402_all_tools_report.json"
USDC_MARGIN = Decimal("0.01")
TOLERANCE = Decimal("0.0000005")

# Errors that mean nothing further can work, so the remaining paid calls are skipped.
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
    "mean_return_pct": 0, "win_prob": 0.55,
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


# --------------------------------------------------------------------------
# Plan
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


def price_of(name: str) -> Decimal:
    from rdx_data_mcp.catalog import BY_NAME

    return BY_NAME[name].price_usdc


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


def print_plan(plan: list[Case], total: Decimal, address: str, include_free: bool) -> None:
    print(f"Wallet: {address}")
    print("Network: Base mainnet (chain 8453), x402 v2 signed authorizations (no ETH needed)")
    print()
    if include_free:
        print("   0  list_rdx_catalog (free)")
    for index, case in enumerate(plan, start=1):
        label = f"  [{case.label}]" if case.label else ""
        print(f"  {index:>2}  {case.name:<40} {price_of(case.name):>7} USDC{label}")
    print(f"\n  {len(plan)} paid call(s), total {total} USDC")


# --------------------------------------------------------------------------
# Optional balance check (needs web3; skipped when it is not installed)
# --------------------------------------------------------------------------

_BALANCE_ABI = [
    {
        "name": "balanceOf",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "a", "type": "address"}],
        "outputs": [{"name": "", "type": "uint256"}],
    }
]


def read_usdc_balance(address: str) -> Decimal | None:
    """USDC held by the wallet on Base, or None when it cannot be read (web3 missing, RPC down)."""
    try:
        from web3 import Web3

        w3 = Web3(Web3.HTTPProvider(os.environ["BASE_RPC_URL"], request_kwargs={"timeout": 15}))
        if w3.eth.chain_id != BASE_CHAIN_ID:
            return None
        usdc = w3.eth.contract(address=Web3.to_checksum_address(BASE_USDC), abi=_BALANCE_ABI)
        raw = int(usdc.functions.balanceOf(Web3.to_checksum_address(address)).call())
        return Decimal(raw) / Decimal(10**6)
    except Exception:
        return None


# --------------------------------------------------------------------------
# Running and classifying the calls
# --------------------------------------------------------------------------


def _decimal(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def classify(result: dict[str, Any], price: Decimal) -> dict[str, Any]:
    """Turn one tool result into a report row (status, tx hash, amount paid)."""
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
                status = "OK_NO_TX_HASH"  # served, but the service sent no settlement receipt
            else:
                status = "OK"
        elif protocol == "none":
            status = "NO_PAYMENT_ASKED"
        else:
            status = "OK_UNKNOWN_RAIL"
        return {"status": status, "tx_hash": tx_hash, "paid_usdc": paid, "error": None}

    if error == "http_error" and meta.get("protocol") == "x402":
        # A signed authorization was sent, then the service failed: settlement is uncertain.
        status = f"HTTP_{result.get('status_code')}_AFTER_SIGNING"
        paid = None
    elif error == "http_error":
        status = f"HTTP_{result.get('status_code')}"
    elif error == "payment_not_accepted":
        status = "REJECTED"
        paid = None
    elif error == "payment_outcome_unknown":
        status = "UNKNOWN_OUTCOME"  # the service says the authorization was already used
        paid = None
    else:
        status = f"ERROR:{error}"
    return {"status": status, "tx_hash": tx_hash, "paid_usdc": paid, "error": error}


def preview(result: dict[str, Any], limit: int = 400) -> str:
    body = {key: value for key, value in result.items() if key != "_rdx_payment"}
    text = json.dumps(body, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "..."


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


def _missing_parameter(result: dict[str, Any]) -> str | None:
    """Name of the input a 422 reply says is missing, when the table above has a sample for it."""
    if result.get("error") != "http_error" or result.get("status_code") != 422:
        return None
    text = json.dumps([result.get("detail"), result.get("message")], default=str)
    found = _MISSING_PARAM.search(text)
    return found.group(1) if found and _sample_for(found.group(1)) is not None else None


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


async def run_all(
    server: Any, plan: list[Case], include_free: bool, sleep: Any = asyncio.sleep
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    halted: str | None = None

    if include_free:
        started = time.monotonic()
        catalog = await server.list_rdx_catalog()
        status = catalog.get("payment_configured") or {}
        ok = catalog.get("tool_count") is not None and status.get("primary_rail") == "x402"
        rows.append(
            {
                "tool": "list_rdx_catalog",
                "price": Decimal("0"),
                "status": "OK" if ok else "CHECK",
                "tx_hash": None,
                "paid_usdc": None,
                "seconds": time.monotonic() - started,
                "preview": f"tool_count={catalog.get('tool_count')} payment={status}",
            }
        )
        _print_row(0, len(plan), rows[-1])
        if not ok:
            halted = "x402 is not the primary rail (is BUYER_PRIVATE_KEY set?)"

    for index, case in enumerate(plan, start=1):
        price = price_of(case.name)
        if halted:
            rows.append(
                {"tool": case.name, "label": case.label, "price": price, "status": "SKIPPED",
                 "tx_hash": None, "paid_usdc": None, "seconds": 0.0, "preview": halted}
            )
            _print_row(index, len(plan), rows[-1])
            continue

        started = time.monotonic()
        result, attempts = await run_case(server, case, sleep)
        row = classify(result, price)
        row.update(
            tool=case.name, label=case.label, price=price, attempts=attempts,
            seconds=time.monotonic() - started, preview=preview(result),
        )
        meta = result.get("_rdx_payment") or {}
        if case.name == QUANT_TOOL:
            row["params_used"] = case.kwargs.get("params")
        if row["error"] == "payment_not_accepted":
            row["preview"] = f"reason: {result.get('reason')}; {row['preview']}"
        elif row["error"] == "payment_outcome_unknown":
            row["preview"] = f"already used; check {result.get('check_wallet')}"
        elif row["status"] == "OK_NO_TX_HASH":
            row["preview"] = f"no settlement tx hash; payment headers seen: {meta.get('payment_headers_seen', 'none')}"
        rows.append(row)
        _print_row(index, len(plan), row)

        if row["error"] in STOP_CODES:
            halted = f"stopped after {case.name}: {row['error']}"
            print(f"      STOPPING: {halted}. The remaining calls are skipped.", flush=True)
        else:
            await sleep(PAUSE_BETWEEN_CALLS_SECONDS)
    return rows


def _print_row(index: int, total: int, row: dict[str, Any]) -> None:
    tx = row.get("tx_hash")
    tx_text = f"{tx[:10]}...{tx[-6:]}" if tx else "-"
    label = f" [{row['label']}]" if row.get("label") else ""
    print(
        f"[{index:>2}/{total}] {row['status']:<26} {row['tool']}{label}  "
        f"{row['price']} USDC  tx {tx_text}  {row['seconds']:.1f}s",
        flush=True,
    )
    if row["status"] not in ("OK", "SKIPPED") and row.get("preview"):
        print(f"      {row['preview'][:300]}", flush=True)
    if row.get("params_used"):
        print(f"      inputs used: {json.dumps(row['params_used'])}", flush=True)


# --------------------------------------------------------------------------
# Summary
# --------------------------------------------------------------------------


def summarize(
    rows: list[dict[str, Any]], address: str, before: Decimal | None, after: Decimal | None
) -> int:
    paid_rows = [row for row in rows if row["tool"] != "list_rdx_catalog"]
    free_rows = [row for row in rows if row["tool"] == "list_rdx_catalog"]
    ok = [row for row in paid_rows if row["status"] == "OK"]
    # Served and paid, but the service sends no settlement receipt: a limit of that service, not
    # a failure of this server (the balance check below still proves the money moved).
    no_receipt = [row for row in paid_rows if row["status"] == "OK_NO_TX_HASH"]
    problems = [row for row in rows if row["status"] not in ("OK", "OK_NO_TX_HASH")]
    reported = sum(
        (row["paid_usdc"] for row in paid_rows if row["status"].startswith("OK") and row.get("paid_usdc")),
        Decimal("0"),
    )

    print("\n==== Summary ====")
    print(f"Served, receipt + tx  : {len(ok)} of {len(paid_rows)}")
    if no_receipt:
        print(f"Served, no receipt    : {len(no_receipt)} (the service returns no transaction hash)")
        for row in no_receipt:
            print(f"  NOTE    {row['tool']}  {row.get('label', '')}")
    if free_rows:
        print(f"Free catalog call     : {free_rows[0]['status']}")
    print(f"USDC paid (reported)  : {reported}")
    if before is not None and after is not None:
        spent = before - after
        verdict = "matches" if abs(spent - reported) <= TOLERANCE else "DOES NOT MATCH"
        print(f"USDC before / after   : {before} / {after}")
        print(f"USDC spent on chain   : {spent}  ({verdict} the reported total)")
        if verdict != "matches":
            print("  Check Basescan: a call that timed out can settle late, and a service that pays")
            print("  this same wallet nets to zero. Compare the tx hashes above with the wallet page.")
    else:
        print("USDC balance check    : skipped (web3 not installed or RPC unreachable)")
    for row in problems:
        print(f"  PROBLEM {row['status']:<26} {row['tool']}  {row.get('label', '')}")
    print(f"Wallet on Basescan    : https://basescan.org/address/{address}#tokentxns")

    report = {
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "wallet": address,
        "usdc_before": str(before) if before is not None else None,
        "usdc_after": str(after) if after is not None else None,
        "rows": [
            {
                key: (str(value) if isinstance(value, Decimal) else value)
                for key, value in row.items()
                if key != "error" or value
            }
            for row in rows
        ],
    }
    try:
        REPORT_PATH.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"Report written to     : {REPORT_PATH}")
    except OSError as exc:
        print(f"Could not write the report: {exc}")
    return 0 if not problems else 1


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live x402 test of every rdx-data-mcp tool.")
    parser.add_argument("--dry-run", action="store_true", help="show the plan and cost, pay nothing")
    parser.add_argument("--variants", action="store_true", help="also test the filtered endpoint variants")
    parser.add_argument(
        "--quant-probe", action="store_true",
        help="call all 8 quant models once and print the inputs each accepts (about 0.016 USDC)",
    )
    parser.add_argument("--only", default="", help="comma-separated tool names to test")
    parser.add_argument("--yes", action="store_true", help="skip the YES confirmation prompt")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    only = [name.strip() for name in args.only.split(",") if name.strip()]
    address = wallet_address()
    plan = build_plan(only, args.variants, address, args.quant_probe)
    if not plan:
        print("Nothing to test.")
        return 2
    include_free = not only and not args.quant_probe
    total = plan_total(plan)
    print_plan(plan, total, address, include_free)

    if args.dry_run:
        print("\nDry run: nothing was paid.")
        return 0
    if not os.environ.get("BUYER_PRIVATE_KEY", "").strip():
        print("\nBUYER_PRIVATE_KEY is not set in this terminal. Export it first (it is never printed).")
        return 2

    try:
        import eth_account  # noqa: F401
    except ImportError:
        print("\nThe 'eth-account' package is missing: run  uv pip install -e \".[dev]\"  in the repo first.")
        return 2
    from rdx_data_mcp import __version__

    if tuple(int(part) for part in __version__.split(".")[:2]) < (2, 3):
        print(f"\nrdx-data-mcp {__version__} is installed; this test needs 2.3.0 or newer (the x402 fix).")
        return 2

    before = read_usdc_balance(address)
    if before is None:
        print("\nBalance check skipped (web3 not installed or the RPC is unreachable).")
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

    from rdx_data_mcp import server

    print("\nRunning (each paid call takes a few seconds)...\n", flush=True)
    rows = asyncio.run(run_all(server, plan, include_free))
    after = read_usdc_balance(address) if before is not None else None
    return summarize(rows, address, before, after)


if __name__ == "__main__":
    sys.exit(main())
