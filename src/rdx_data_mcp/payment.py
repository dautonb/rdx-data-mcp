"""Dual-protocol autonomous payment client for the RDX Data Network.

Primary rail - x402 on Base mainnet: the endpoint is called without credentials.
On HTTP 402 the invoice is decoded (Base64 ``Payment-Required`` header, or JSON
body). With ``BUYER_PRIVATE_KEY`` set, an ERC-20 USDC ``transfer`` is sent on Base
(chain id 8453) and the same request is retried with
``X-402-Payment-Receipt: <tx hash>``.

Secondary rail - Skyfire: a token is minted with ``SKYFIRE_API_KEY`` and sent in
the ``kyapay-token`` header. It is used (a) as the only rail when no wallet key is
set, (b) first when the token is a free ``kya`` identity token (nothing to pay), and
(c) as a fallback when x402 failed *before* any transaction was broadcast. It is
never used after a transfer was sent or may have been sent, so a call is never
paid twice. With neither rail usable, a structured guide describing how to enable
payments is returned.

Safety rails for an autonomous wallet: only https://*.rdxdata.xyz is ever paid,
only USDC on Base mainnet is ever sent, and no single payment may exceed
``RDX_MAX_PAYMENT_USDC`` (default 0.25). Secrets are never logged or returned.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse

import httpx

from . import __version__

logger = logging.getLogger("rdx_data_mcp.payment")

REQUEST_TIMEOUT_SECONDS = 25.0
ROOT_DOMAIN = "rdxdata.xyz"

BASE_CHAIN_ID = 8453
BASE_USDC_ADDRESS = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDC_DECIMALS = 6
USDC_UNIT = Decimal(10**USDC_DECIMALS)
BASE_NETWORK_ALIASES = frozenset({"base", "base-mainnet", "eip155:8453", "8453"})
DEFAULT_BASE_RPC_URL = "https://rpc.ankr.com/base"
FALLBACK_BASE_RPC_URL = "https://mainnet.base.org"

SKYFIRE_DEFAULT_API_BASE = "https://api.skyfire.xyz"
SKYFIRE_TOKEN_TYPES = ("kya", "pay", "kya-pay")
SKYFIRE_TOKEN_TTL_SECONDS = 300
SKYFIRE_FALLBACK_AMOUNT_USDC = Decimal("0.10")

RECEIPT_HEADER = "X-402-Payment-Receipt"
CONFIRMATION_WAIT_SECONDS = 6
RECEIPT_RETRY_DELAYS_SECONDS = (4, 6)
PENDING_RECEIPT_TTL_SECONDS = 600
DEFAULT_MAX_PAYMENT_USDC = Decimal("0.25")
MAX_TEXT_CHARS = 200_000

_ERC20_ABI = [
    {
        "constant": False,
        "inputs": [
            {"name": "_to", "type": "address"},
            {"name": "_value", "type": "uint256"},
        ],
        "name": "transfer",
        "outputs": [{"name": "", "type": "bool"}],
        "stateMutability": "nonpayable",
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [{"name": "_owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "balance", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
]

__all__ = ["PaymentError", "call_rdx_endpoint", "payment_status"]


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


class PaymentError(Exception):
    """A payment step failed in a way the calling agent should be told about."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def to_dict(self) -> dict[str, Any]:
        return _error(self.code, self.message, **self.extra)


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": code, "message": message, **extra}


def _env(name: str) -> str | None:
    """Environment variable value, treating unset and blank the same."""
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _max_payment_usdc() -> Decimal:
    raw = _env("RDX_MAX_PAYMENT_USDC")
    if raw:
        try:
            value = Decimal(raw)
            if value.is_finite() and value > 0:
                return value
        except InvalidOperation:
            pass
        logger.warning("Ignoring invalid RDX_MAX_PAYMENT_USDC; using %s", DEFAULT_MAX_PAYMENT_USDC)
    return DEFAULT_MAX_PAYMENT_USDC


def _money(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return text


def payment_status() -> dict[str, Any]:
    """Which payment rails are configured (never reveals secrets)."""
    skyfire = bool(_env("SKYFIRE_API_KEY"))
    wallet = bool(_env("BUYER_PRIVATE_KEY"))
    return {
        "skyfire_configured": skyfire,
        "x402_base_usdc_configured": wallet,
        "primary_rail": "x402" if wallet else ("skyfire" if skyfire else None),
        "fallback_rail": "skyfire" if (wallet and skyfire) else None,
        "max_payment_usdc_per_call": _money(_max_payment_usdc()),
    }


def _host_allowed(url: str) -> bool:
    if (_env("RDX_ALLOW_CUSTOM_HOSTS") or "").lower() in {"1", "true", "yes"}:
        return True
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (host == ROOT_DOMAIN or host.endswith("." + ROOT_DOMAIN))


@dataclass(frozen=True)
class _Request:
    method: str
    url: str
    params: dict[str, Any] | None
    json_body: dict[str, Any] | None

    def fingerprint(self) -> str:
        return json.dumps(
            [self.method, self.url, self.params, self.json_body], sort_keys=True, default=str
        )


@dataclass(frozen=True)
class Invoice:
    amount_usdc: Decimal
    amount_atomic: int
    pay_to: str
    network: str
    asset: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "amount_usdc": _money(self.amount_usdc),
            "pay_to": self.pay_to,
            "network": self.network,
            "asset": self.asset,
            "asset_contract_base": BASE_USDC_ADDRESS,
        }


# Receipts for payments that were broadcast but not yet accepted by the seller,
# keyed by request fingerprint, so an identical retry never pays twice.
_pending_receipts: dict[str, tuple[str, float]] = {}
_tx_lock: asyncio.Lock | None = None


def _get_tx_lock() -> asyncio.Lock:
    global _tx_lock
    if _tx_lock is None:
        _tx_lock = asyncio.Lock()
    return _tx_lock


def _get_pending_receipt(fingerprint: str) -> str | None:
    entry = _pending_receipts.get(fingerprint)
    if entry is None:
        return None
    tx_hash, created = entry
    if time.monotonic() - created > PENDING_RECEIPT_TTL_SECONDS:
        _pending_receipts.pop(fingerprint, None)
        return None
    return tx_hash


def _make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,
        headers={"User-Agent": f"rdx-data-mcp/{__version__}", "Accept": "application/json"},
    )


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _send(
    client: httpx.AsyncClient, request: _Request, headers: dict[str, str] | None = None
) -> httpx.Response:
    return await client.request(
        request.method,
        request.url,
        params=request.params,
        json=request.json_body,
        headers=headers,
    )


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------


async def call_rdx_endpoint(
    url: str,
    method: str = "GET",
    params: dict | None = None,
    json_body: dict | None = None,
    *,
    price_usdc: Decimal | float | str | None = None,
    skyfire_token_type: str | None = None,
) -> dict:
    """Call an RDX endpoint, paying automatically via x402 (Base USDC) or Skyfire.

    x402 is the primary rail and Skyfire the secondary one (see the module
    docstring). ``price_usdc`` sizes the Skyfire token; ``skyfire_token_type``
    selects ``kya`` (free preview), ``pay`` or ``kya-pay`` (default). Always
    returns a dict: the endpoint's JSON on success, or
    ``{"error": ..., "message": ...}``.
    """
    method = (method or "GET").upper()
    if method not in {"GET", "POST"}:
        return _error("unsupported_method", f"Only GET and POST are supported, got {method!r}.")
    if not _host_allowed(url):
        return _error(
            "host_not_allowed",
            f"Refusing to call or pay {urlparse(url).hostname!r}: "
            f"only https://*.{ROOT_DOMAIN} endpoints are allowed.",
        )

    clean_params = {k: v for k, v in (params or {}).items() if v is not None} or None
    request = _Request(method, url, clean_params, json_body)

    try:
        async with _make_client() as client:
            return await _route_payment(client, request, price_usdc, skyfire_token_type)
    except PaymentError as exc:
        return exc.to_dict()
    except httpx.TimeoutException:
        return _error(
            "timeout",
            f"No response from {urlparse(url).hostname} within {REQUEST_TIMEOUT_SECONDS:.0f}s.",
        )
    except httpx.HTTPError as exc:
        return _error("network_error", f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # last resort: tools must return data, not crash the server
        logger.exception("Unexpected error calling %s", urlparse(url).hostname)
        return _error("internal_error", f"{type(exc).__name__} while calling the RDX endpoint.")


# --------------------------------------------------------------------------
# Rail selection
# --------------------------------------------------------------------------

# x402 failures that happen before any transaction can have been broadcast, so
# falling back to Skyfire can never lead to paying the same call twice. Deliberately
# excluded: "transaction_failed" (a timeout while sending may still have broadcast the
# transfer) and "amount_exceeds_cap" (the user's spending limit must not be bypassed).
_X402_NOTHING_SENT = frozenset(
    {
        "unsupported_network",
        "unsupported_asset",
        "invoice_unreadable",
        "web3_not_installed",
        "rpc_unavailable",
        "invalid_private_key",
        "insufficient_usdc_balance",
        "insufficient_eth_for_gas",
        "transaction_build_failed",
    }
)


async def _route_payment(
    client: httpx.AsyncClient,
    request: _Request,
    price_usdc: Any,
    skyfire_token_type: str | None,
) -> dict:
    """x402 first when a wallet key is set; Skyfire is the secondary rail."""
    skyfire_ready = bool(_env("SKYFIRE_API_KEY"))
    wallet_ready = bool(_env("BUYER_PRIVATE_KEY"))
    # A Skyfire "kya" token only identifies the agent and costs nothing, so it is
    # tried before spending on-chain.
    free_identity_token = skyfire_ready and _resolve_token_type(skyfire_token_type) == "kya"

    if wallet_ready and not free_identity_token:
        try:
            return await _pay_with_x402(client, request, None)
        except PaymentError as exc:
            if not skyfire_ready or exc.code not in _X402_NOTHING_SENT:
                raise
            logger.info("x402 unavailable (%s); trying Skyfire", exc.code)
            result, note = await _try_skyfire(client, request, price_usdc, skyfire_token_type)
            if result is not None:
                return result
            exc.extra["skyfire_fallback"] = note
            raise

    note: str | None = None
    if skyfire_ready:
        result, note = await _try_skyfire(client, request, price_usdc, skyfire_token_type)
        if result is not None:
            return result
    return await _pay_with_x402(client, request, note)


# --------------------------------------------------------------------------
# Secondary rail: Skyfire
# --------------------------------------------------------------------------


def _resolve_token_type(requested: str | None) -> str:
    for candidate in (_env("RDX_SKYFIRE_TOKEN_TYPE"), requested):
        if not candidate:
            continue
        normalized = candidate.strip().lower().replace("+", "-")
        if normalized in SKYFIRE_TOKEN_TYPES:
            return normalized
        logger.warning("Ignoring unknown Skyfire token type %r", candidate)
    return "kya-pay"


def _to_decimal(value: Any, default: Decimal) -> Decimal:
    if value is None:
        return default
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return default
    return result if result.is_finite() and result >= 0 else default


def _format_token_amount(amount: Decimal) -> str:
    text = format(amount.quantize(Decimal("0.000001")), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _skyfire_service_id(host: str) -> str | None:
    raw = _env("RDX_SKYFIRE_SERVICE_IDS")
    if not raw:
        return None
    try:
        mapping = json.loads(raw)
    except ValueError:
        logger.warning("RDX_SKYFIRE_SERVICE_IDS is not valid JSON; ignoring it")
        return None
    if not isinstance(mapping, dict):
        return None
    value = mapping.get(host) or mapping.get(host.split(".")[0])
    return str(value) if value else None


async def _create_skyfire_token(
    client: httpx.AsyncClient,
    api_key: str,
    token_type: str,
    amount: Decimal,
    seller_host: str,
) -> str:
    base = (_env("SKYFIRE_API_BASE") or SKYFIRE_DEFAULT_API_BASE).rstrip("/")
    body: dict[str, Any] = {
        "type": token_type,
        "buyerTag": "rdx-data-mcp",
        "expiresAt": int(time.time()) + SKYFIRE_TOKEN_TTL_SECONDS,
    }
    if token_type != "kya":
        body["tokenAmount"] = _format_token_amount(amount)
    service_id = _skyfire_service_id(seller_host)
    if service_id:
        body["sellerServiceId"] = service_id
    else:
        body["sellerDomainOrUrl"] = seller_host

    # Skyfire documents `skyfire-api-key`; Bearer is sent as well for gateways that expect it.
    headers = {"skyfire-api-key": api_key, "Authorization": f"Bearer {api_key}"}
    response: httpx.Response | None = None
    try:
        for path in ("/api/v1/tokens", "/api/v1/tokens/create"):
            response = await client.post(base + path, json=body, headers=headers)
            if response.status_code not in (404, 405):
                break
    except httpx.HTTPError as exc:
        raise PaymentError("skyfire_unreachable", f"Could not reach Skyfire: {type(exc).__name__}.") from None

    assert response is not None
    if not 200 <= response.status_code < 300:
        raise PaymentError(
            "skyfire_token_error",
            f"Skyfire refused to create a {token_type} token (HTTP {response.status_code}): "
            f"{_detail_text(response)}",
        )
    try:
        data = response.json()
    except ValueError:
        data = {}
    token = None
    if isinstance(data, dict):
        token = data.get("token") or data.get("jwt") or data.get("accessToken")
    if not isinstance(token, str) or not token:
        raise PaymentError("skyfire_token_error", "Skyfire's response did not contain a token.")
    return token


async def _try_skyfire(
    client: httpx.AsyncClient,
    request: _Request,
    price_usdc: Any,
    requested_token_type: str | None,
) -> tuple[dict | None, str | None]:
    """Return ``(result, note)``. ``result`` is None when Skyfire could not complete the call."""
    api_key = _env("SKYFIRE_API_KEY")
    assert api_key is not None
    token_type = _resolve_token_type(requested_token_type)
    amount = _to_decimal(price_usdc, SKYFIRE_FALLBACK_AMOUNT_USDC)
    host = urlparse(request.url).hostname or ""

    try:
        token = await _create_skyfire_token(client, api_key, token_type, amount, host)
    except PaymentError as exc:
        return None, f"{exc.code}: {exc.message}"

    response = await _send(client, request, {"kyapay-token": token, "skyfire-pay-id": token})
    if response.status_code in (401, 402):
        return None, (
            f"skyfire_rejected: the service answered HTTP {response.status_code} "
            f"to the Skyfire {token_type} token."
        )
    return _finalize(response, "skyfire", {"token_type": token_type}), None


# --------------------------------------------------------------------------
# Primary rail: x402 (Base mainnet USDC)
# --------------------------------------------------------------------------


async def _pay_with_x402(
    client: httpx.AsyncClient, request: _Request, skyfire_note: str | None
) -> dict:
    fingerprint = request.fingerprint()

    # A payment for this exact request was already broadcast: never pay twice.
    pending = _get_pending_receipt(fingerprint)
    if pending:
        response = await _send(client, request, {RECEIPT_HEADER: pending})
        if response.status_code == 402:
            return _not_accepted_error(pending, None)
        if 200 <= response.status_code < 300:
            _pending_receipts.pop(fingerprint, None)
        return _finalize(response, "x402", {"tx_hash": pending, "reused_receipt": True})

    response = await _send(client, request)
    if response.status_code != 402:
        return _finalize(response, "none")

    invoice = _parse_invoice(response)
    private_key = _env("BUYER_PRIVATE_KEY")
    if private_key is None:
        return _setup_guide(invoice, skyfire_note)
    if invoice is None:
        raise PaymentError(
            "invoice_unreadable",
            "The service returned HTTP 402 but the invoice could not be decoded "
            "(expected a Base64 Payment-Required header or a JSON body with payTo and amount).",
        )

    _check_invoice(invoice)
    async with _get_tx_lock():
        tx_hash = await _send_usdc_transfer(private_key, invoice)
    _pending_receipts[fingerprint] = (tx_hash, time.monotonic())
    logger.info("Broadcast %s USDC payment %s", _money(invoice.amount_usdc), tx_hash)

    await _sleep(CONFIRMATION_WAIT_SECONDS)
    headers = {RECEIPT_HEADER: tx_hash}
    response = await _send(client, request, headers)
    for delay in RECEIPT_RETRY_DELAYS_SECONDS:
        if response.status_code != 402:
            break
        await _sleep(delay)
        response = await _send(client, request, headers)

    if response.status_code == 402:
        return _not_accepted_error(tx_hash, invoice)
    if 200 <= response.status_code < 300:
        _pending_receipts.pop(fingerprint, None)
    return _finalize(
        response,
        "x402",
        {"tx_hash": tx_hash, "amount_usdc": _money(invoice.amount_usdc), "network": "base"},
    )


def _decode_json_blob(value: str) -> Any | None:
    value = value.strip()
    if not value:
        return None
    if value[0] in "{[":
        try:
            return json.loads(value)
        except ValueError:
            return None
    padded = value + "=" * (-len(value) % 4)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            return json.loads(decoder(padded).decode("utf-8"))
        except ValueError:  # includes binascii.Error, UnicodeDecodeError, JSONDecodeError
            continue
    return None


def _is_base_network(network: Any) -> bool:
    return str(network or "base").strip().lower() in BASE_NETWORK_ALIASES


def _pick_requirement(payload: Any) -> dict | None:
    if not isinstance(payload, dict):
        return None
    accepts = (
        payload.get("accepts")
        or payload.get("paymentRequirements")
        or payload.get("payment_requirements")
    )
    if isinstance(accepts, dict):
        accepts = [accepts]
    if isinstance(accepts, list):
        entries = [entry for entry in accepts if isinstance(entry, dict)]
        for entry in entries:
            if entry.get("network") and _is_base_network(entry.get("network")):
                return entry
        return entries[0] if entries else None
    return payload  # flat invoice: {"asset": ..., "payTo": ..., "amount": ...}


def _parse_amount(raw: Any, *, is_decimal_usdc: bool) -> tuple[Decimal, int] | None:
    text = str(raw).strip()
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    if is_decimal_usdc or "." in text or "e" in text.lower():
        atomic = int((value * USDC_UNIT).to_integral_value(rounding=ROUND_CEILING))
        return value, atomic
    atomic = int(value)  # x402 amounts are integer atomic units (USDC has 6 decimals)
    return Decimal(atomic) / USDC_UNIT, atomic


def _invoice_from_requirement(requirement: dict) -> Invoice | None:
    pay_to = requirement.get("payTo") or requirement.get("pay_to")
    if not isinstance(pay_to, str) or len(pay_to) != 42 or not pay_to.startswith("0x"):
        return None
    try:
        int(pay_to[2:], 16)
    except ValueError:
        return None

    parsed = None
    for key in ("amount", "maxAmountRequired", "max_amount_required", "amount_usdc"):
        if requirement.get(key) is not None:
            parsed = _parse_amount(requirement[key], is_decimal_usdc=key == "amount_usdc")
            break
    if parsed is None:
        return None
    usdc, atomic = parsed
    return Invoice(
        amount_usdc=usdc,
        amount_atomic=atomic,
        pay_to=pay_to,
        network=str(requirement.get("network") or requirement.get("chain") or "base"),
        asset=str(requirement.get("asset") or "USDC"),
    )


def _parse_invoice(response: httpx.Response) -> Invoice | None:
    """Decode the 402 invoice from the Payment-Required header, else from the JSON body."""
    sources: list[Any] = []
    header = response.headers.get("payment-required")
    if header:
        sources.append(_decode_json_blob(header))
    try:
        sources.append(response.json())
    except ValueError:
        pass
    for payload in sources:
        requirement = _pick_requirement(payload)
        if requirement is not None:
            invoice = _invoice_from_requirement(requirement)
            if invoice is not None:
                return invoice
    return None


def _check_invoice(invoice: Invoice) -> None:
    """Refuse anything other than a capped USDC payment on Base mainnet."""
    if not _is_base_network(invoice.network):
        raise PaymentError(
            "unsupported_network",
            f"The invoice asks for network {invoice.network!r}, but this client only pays on Base "
            "mainnet (eip155:8453). If the service is running in testnet mode, switch it to "
            "mainnet or pay through Skyfire instead.",
            invoice=invoice.to_dict(),
        )
    if invoice.asset.strip().lower() not in {"usdc", BASE_USDC_ADDRESS.lower()}:
        raise PaymentError(
            "unsupported_asset",
            f"The invoice asks for asset {invoice.asset!r}; only USDC on Base "
            f"({BASE_USDC_ADDRESS}) is paid automatically.",
            invoice=invoice.to_dict(),
        )
    if invoice.amount_atomic <= 0:
        raise PaymentError("invalid_amount", "The invoice amount is zero or negative.", invoice=invoice.to_dict())
    cap = _max_payment_usdc()
    if invoice.amount_usdc > cap:
        raise PaymentError(
            "amount_exceeds_cap",
            f"The invoice asks for {_money(invoice.amount_usdc)} USDC, above the per-call safety cap "
            f"of {_money(cap)} USDC. Nothing was paid. Raise RDX_MAX_PAYMENT_USDC only if you trust "
            "this price.",
            invoice=invoice.to_dict(),
        )


def _not_accepted_error(tx_hash: str, invoice: Invoice | None) -> dict[str, Any]:
    extra: dict[str, Any] = {
        "tx_hash": tx_hash,
        "explorer_url": f"https://basescan.org/tx/{tx_hash}",
    }
    if invoice is not None:
        extra["amount_usdc"] = _money(invoice.amount_usdc)
        extra["pay_to"] = invoice.pay_to
    return _error(
        "payment_sent_but_not_accepted",
        "The USDC transfer was broadcast on Base but the service has not accepted the receipt yet. "
        "Do NOT pay again: call the same tool again in about 30 seconds and the saved receipt is "
        "re-submitted automatically; no second payment is made for an identical request for "
        f"{PENDING_RECEIPT_TTL_SECONDS // 60} minutes.",
        **extra,
    )


def _setup_guide(invoice: Invoice | None, skyfire_note: str | None) -> dict[str, Any]:
    guide: dict[str, Any] = {
        "error": "payment_required",
        "status_code": 402,
        "message": (
            "This RDX endpoint costs USDC per call and no working payment method is configured. "
            "Set SKYFIRE_API_KEY or BUYER_PRIVATE_KEY in this MCP server's environment, restart "
            "the MCP client, then call the tool again."
        ),
        "invoice": invoice.to_dict() if invoice else None,
        "how_to_pay": {
            "option_1_base_usdc_wallet": {
                "note": "Primary rail (x402).",
                "steps": [
                    "Create a dedicated wallet used only for this agent; never reuse a main wallet.",
                    f"Fund it with USDC on Base mainnet (contract {BASE_USDC_ADDRESS}) "
                    "and a few cents of ETH on Base for gas.",
                    "Put its private key into BUYER_PRIVATE_KEY.",
                    f"Each payment is capped at {_money(_max_payment_usdc())} USDC "
                    "(change with RDX_MAX_PAYMENT_USDC).",
                ],
                "env": {
                    "BUYER_PRIVATE_KEY": "0x<private key of the dedicated wallet>",
                    "BASE_RPC_URL": "optional, defaults to https://rpc.ankr.com/base",
                },
            },
            "option_2_skyfire": {
                "note": "Secondary rail: used when no wallet is set, or when the wallet cannot pay.",
                "steps": [
                    "Create a Skyfire account at https://skyfire.xyz and a Buyer agent.",
                    "Fund the Buyer agent's wallet with USDC (docs: https://docs.skyfire.xyz).",
                    "Copy the Buyer agent API key into SKYFIRE_API_KEY.",
                    "get_crypto_market_pulse is free with a Skyfire KYA token.",
                ],
                "env": {"SKYFIRE_API_KEY": "<your Skyfire Buyer agent API key>"},
            },
        },
    }
    if skyfire_note:
        guide["skyfire_attempt"] = skyfire_note
    return guide


# --------------------------------------------------------------------------
# On-chain transfer (web3 is imported lazily to keep MCP start-up fast)
# --------------------------------------------------------------------------


async def _send_usdc_transfer(private_key: str, invoice: Invoice) -> str:
    return await asyncio.to_thread(
        _send_usdc_transfer_sync, private_key, invoice.pay_to, invoice.amount_atomic
    )


def _rpc_candidates() -> list[str]:
    urls: list[str] = []
    for candidate in (_env("BASE_RPC_URL") or DEFAULT_BASE_RPC_URL, FALLBACK_BASE_RPC_URL):
        if candidate not in urls:
            urls.append(candidate)
    return urls


def _connect_base(web3_cls: Any) -> Any:
    problems: list[str] = []
    for url in _rpc_candidates():
        host = urlparse(url).hostname or "rpc"  # URLs may embed API keys: only log the host
        try:
            w3 = web3_cls(web3_cls.HTTPProvider(url, request_kwargs={"timeout": 15}))
            chain_id = w3.eth.chain_id
        except Exception as exc:
            problems.append(f"{host}: {type(exc).__name__}")
            continue
        if chain_id == BASE_CHAIN_ID:
            return w3
        problems.append(f"{host}: reports chain id {chain_id}, expected {BASE_CHAIN_ID}")
    raise PaymentError(
        "rpc_unavailable",
        "Could not connect to a Base mainnet RPC (" + "; ".join(problems) + "). "
        "Set BASE_RPC_URL to a working Base mainnet endpoint.",
    )


def _send_usdc_transfer_sync(private_key: str, pay_to: str, amount_atomic: int) -> str:
    try:
        from web3 import Web3
    except ImportError:
        raise PaymentError(
            "web3_not_installed",
            "The 'web3' package is required for Base USDC payments: pip install web3",
        ) from None

    key = private_key if private_key.startswith("0x") else "0x" + private_key
    w3 = _connect_base(Web3)
    try:
        account = w3.eth.account.from_key(key)
    except Exception:
        raise PaymentError(
            "invalid_private_key", "BUYER_PRIVATE_KEY is not a valid 32-byte hex private key."
        ) from None

    usdc = w3.eth.contract(address=Web3.to_checksum_address(BASE_USDC_ADDRESS), abi=_ERC20_ABI)
    recipient = Web3.to_checksum_address(pay_to)

    balance = int(usdc.functions.balanceOf(account.address).call())
    if balance < amount_atomic:
        raise PaymentError(
            "insufficient_usdc_balance",
            f"Wallet {account.address} holds {Decimal(balance) / USDC_UNIT} USDC on Base but the "
            f"invoice needs {Decimal(amount_atomic) / USDC_UNIT}. Fund it and try again.",
            wallet=account.address,
        )

    try:
        latest = w3.eth.get_block("latest")
        base_fee = latest.get("baseFeePerGas") or w3.eth.gas_price
        try:
            priority_fee = int(w3.eth.max_priority_fee)
        except Exception:
            priority_fee = 1_000_000  # 0.001 gwei fallback; Base fees are tiny
        max_fee = int(base_fee * 2 + priority_fee)
        tx = usdc.functions.transfer(recipient, amount_atomic).build_transaction(
            {
                "from": account.address,
                "nonce": w3.eth.get_transaction_count(account.address, "pending"),
                "chainId": BASE_CHAIN_ID,
                "maxFeePerGas": max_fee,
                "maxPriorityFeePerGas": priority_fee,
            }
        )
        tx["gas"] = int(tx["gas"] * 1.2)
    except Exception as exc:
        raise PaymentError(
            "transaction_build_failed", f"Could not prepare the USDC transfer: {type(exc).__name__}: {exc}"
        ) from None

    if w3.eth.get_balance(account.address) < tx["gas"] * max_fee:
        raise PaymentError(
            "insufficient_eth_for_gas",
            f"Wallet {account.address} needs a little ETH on Base to pay gas for the USDC transfer.",
            wallet=account.address,
        )

    try:
        signed = account.sign_transaction(tx)
        raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
        tx_hash = w3.eth.send_raw_transaction(raw).hex()
    except Exception as exc:
        raise PaymentError(
            "transaction_failed", f"The USDC transfer was not sent: {type(exc).__name__}: {exc}"
        ) from None
    return tx_hash if tx_hash.startswith("0x") else "0x" + tx_hash


# --------------------------------------------------------------------------
# Response shaping
# --------------------------------------------------------------------------

_NOT_JSON = object()


def _try_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return _NOT_JSON


def _detail_text(response: httpx.Response) -> str:
    data = _try_json(response)
    text = response.text if data is _NOT_JSON else json.dumps(data, default=str)
    return text[:300]


def _finalize(response: httpx.Response, protocol: str, extra: dict[str, Any] | None = None) -> dict:
    meta: dict[str, Any] = {"protocol": protocol}
    if extra:
        meta.update(extra)

    if 200 <= response.status_code < 300:
        data = _try_json(response)
        if data is _NOT_JSON:
            return {
                "content_type": response.headers.get("content-type", ""),
                "text": response.text[:MAX_TEXT_CHARS],
                "_rdx_payment": meta,
            }
        if isinstance(data, dict):
            return {**data, "_rdx_payment": meta}
        return {"data": data, "_rdx_payment": meta}

    detail = _try_json(response)
    if detail is _NOT_JSON:
        detail = response.text[:500]
    return _error(
        "http_error",
        f"The RDX endpoint returned HTTP {response.status_code}.",
        status_code=response.status_code,
        detail=detail,
        _rdx_payment=meta,
    )
