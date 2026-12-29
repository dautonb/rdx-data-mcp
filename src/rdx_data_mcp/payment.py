"""Dual-protocol autonomous payment client for the RDX Data Network.

Primary rail - x402 v2 on Base mainnet (the ``exact`` scheme). The endpoint is called
without credentials. On HTTP 402 the payment requirements are decoded (Base64
``PAYMENT-REQUIRED`` header, or JSON body). With ``BUYER_PRIVATE_KEY`` set, the wallet
*signs* an EIP-3009 ``transferWithAuthorization`` for the exact USDC amount and the
same request is retried with the signed payload in the ``PAYMENT-SIGNATURE`` header
(``X-PAYMENT`` for x402 v1 sellers). Signing is offline: this client broadcasts nothing
and needs no RPC endpoint and no ETH for gas. The seller's facilitator verifies the
signature and settles the transfer on-chain, and the settlement transaction hash comes
back in the ``PAYMENT-RESPONSE`` header. A signed authorization can be settled at most
once, so re-sending it can never pay twice.

Secondary rail - Skyfire: a token is minted with ``SKYFIRE_API_KEY`` and sent in the
``kyapay-token`` header. It is used (a) as the only rail when no wallet key is set,
(b) first when the token is a free ``kya`` identity token (nothing to pay), and (c) as
a fallback when x402 could not complete and nothing was settled (unsupported invoice,
or the seller rejected the signed authorization, for example because the wallet holds
no USDC). It is never used when the outcome is unknown (timeout or server error after
the authorization was sent). With neither rail usable, a structured guide describing
how to enable payments is returned.

API key (since 2.4.0) - with ``RDX_API_KEY`` set (a ``rdx_live_...`` key with prepaid
credit, for AI-agent tool platforms such as Composio, Arcade.dev or LangChain tools), the
first request carries ``X-API-Key`` and nothing is signed. If the service does not take
keys yet (it answers with an x402 402) or the key has no credit left, the call continues
on the rails above with that same 402. The key is only ever sent to https://*.rdxdata.xyz,
even when RDX_ALLOW_CUSTOM_HOSTS is set.

Safety rails for an autonomous wallet: only https://*.rdxdata.xyz is ever paid, only
USDC on Base mainnet is ever authorized, and no single payment may exceed
``RDX_MAX_PAYMENT_USDC`` (default 0.25). An offer whose ``resource.url`` names another
address than the one called is refused, amounts must be integer atomic units, and the
cheapest Base USDC offer within the cap is the one taken. Signed authorizations whose
outcome is unknown are kept on disk (``RDX_STATE_DIR``) until they expire, so a
restarted server re-sends the same authorization instead of signing a second one.
Secrets are never logged or returned.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import re
import secrets
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse

import httpx

from . import __version__

logger = logging.getLogger("rdx_data_mcp.payment")

REQUEST_TIMEOUT_SECONDS = 25.0
# A request that carries a payment may be served by a slow upstream (wallet intelligence takes
# 30 s or more), and the payment is only settled once the service answers. Giving up early
# would leave the outcome unknown, so these requests wait longer. Override with
# RDX_PAID_TIMEOUT_SECONDS (clamped to 10-120 s; MCP clients usually give up near 60 s).
PAID_REQUEST_TIMEOUT_SECONDS = 55.0
PAID_TIMEOUT_ENV = "RDX_PAID_TIMEOUT_SECONDS"
PAID_TIMEOUT_MIN_SECONDS = 10.0
PAID_TIMEOUT_MAX_SECONDS = 120.0
ROOT_DOMAIN = "rdxdata.xyz"

BASE_CHAIN_ID = 8453
BASE_USDC_ADDRESS = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDC_DECIMALS = 6
USDC_UNIT = Decimal(10**USDC_DECIMALS)
BASE_NETWORK_ALIASES = frozenset({"base", "base-mainnet", "eip155:8453", "8453"})

SKYFIRE_DEFAULT_API_BASE = "https://api.skyfire.xyz"
SKYFIRE_TOKEN_TYPES = ("kya", "pay", "kya-pay")
SKYFIRE_TOKEN_TTL_SECONDS = 300
SKYFIRE_FALLBACK_AMOUNT_USDC = Decimal("0.10")

PAYMENT_HEADER_V2 = "PAYMENT-SIGNATURE"
PAYMENT_HEADER_V1 = "X-PAYMENT"
SETTLEMENT_HEADERS = ("payment-response", "x-payment-response")
AUTH_DEFAULT_TIMEOUT_SECONDS = 300
AUTH_MIN_TIMEOUT_SECONDS = 30
AUTH_MAX_TIMEOUT_SECONDS = 900
AUTH_VALID_AFTER_SKEW_SECONDS = 600
BLOCK_AFTER_UNKNOWN_SECONDS = 600
DEFAULT_MAX_PAYMENT_USDC = Decimal("0.25")
MAX_TEXT_CHARS = 200_000
DEFAULT_MAX_RESPONSE_BYTES = 5_000_000  # RDX_MAX_RESPONSE_BYTES: larger answers are not handed to the agent whole
API_KEY_HEADER = "X-API-Key"
API_KEY_ENV = "RDX_API_KEY"
STATE_FILE = "payments-state.json"

# EIP-712 type of USDC's EIP-3009 transferWithAuthorization (the x402 "exact" scheme on EVM).
_EIP3009_TYPES = {
    "TransferWithAuthorization": [
        {"name": "from", "type": "address"},
        {"name": "to", "type": "address"},
        {"name": "value", "type": "uint256"},
        {"name": "validAfter", "type": "uint256"},
        {"name": "validBefore", "type": "uint256"},
        {"name": "nonce", "type": "bytes32"},
    ]
}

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


# Hosted mode (rdx_data_mcp.remote): the caller's own RDX API key, taken from its HTTP request. While it is set the
# process environment is never read, so a hosted server can never pay with an operator wallet, Skyfire key or API
# key, nor be loosened by operator settings such as RDX_ALLOW_CUSTOM_HOSTS.
_REQUEST_CREDENTIALS: ContextVar[dict[str, str] | None] = ContextVar("rdx_request_credentials", default=None)
HOSTED_ALLOWED_ENV = frozenset({"RDX_API_KEY"})


def use_request_credentials(credentials: dict[str, str]) -> Token:
    """Serve the current task (and the tasks it starts) with these credentials only; returns a reset token."""
    return _REQUEST_CREDENTIALS.set({k: v for k, v in credentials.items() if k in HOSTED_ALLOWED_ENV and v})


def reset_request_credentials(token: Token) -> None:
    _REQUEST_CREDENTIALS.reset(token)


def hosted_mode() -> bool:
    return _REQUEST_CREDENTIALS.get() is not None


def _env(name: str) -> str | None:
    """Environment variable value, treating unset and blank the same (request credentials in hosted mode)."""
    hosted = _REQUEST_CREDENTIALS.get()
    value = hosted.get(name) if hosted is not None else os.environ.get(name)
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
    api_key = bool(_env(API_KEY_ENV))
    onchain = "x402" if wallet else ("skyfire" if skyfire else None)
    return {
        "api_key_configured": api_key,
        "skyfire_configured": skyfire,
        "x402_base_usdc_configured": wallet,
        "primary_rail": "api_key" if api_key else onchain,
        "fallback_rail": onchain if api_key else ("skyfire" if (wallet and skyfire) else None),
        "max_payment_usdc_per_call": _money(_max_payment_usdc()),
    }


def _is_rdx_host(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (host == ROOT_DOMAIN or host.endswith("." + ROOT_DOMAIN))


def _host_allowed(url: str) -> bool:
    if (_env("RDX_ALLOW_CUSTOM_HOSTS") or "").lower() in {"1", "true", "yes"}:
        return True
    return _is_rdx_host(url)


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
    scheme: str = "exact"
    x402_version: int = 2
    max_timeout_seconds: int = AUTH_DEFAULT_TIMEOUT_SECONDS
    # The chosen payment requirement and the whole 402 document; both are echoed back to the seller.
    requirement: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    payment_required: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "amount_usdc": _money(self.amount_usdc),
            "pay_to": self.pay_to,
            "network": self.network,
            "asset": self.asset,
            "asset_contract_base": BASE_USDC_ADDRESS,
        }


@dataclass(frozen=True)
class _PendingPayment:
    header_name: str
    header_value: str
    amount_usdc: Decimal
    payer: str
    expires: float  # time.time() deadline: the authorization's validity window (wall clock, so it can be stored)


# Signed authorizations whose outcome is unknown (timeout or server error), keyed by request
# fingerprint. An identical retry re-sends the SAME authorization, which can be settled at most
# once, so it can never pay twice.
_pending_payments: dict[str, _PendingPayment] = {}

# Requests whose earlier authorization the service reported as "already used": it was most likely
# settled even though the response never arrived. No new authorization is signed for an identical
# request until this deadline passes, so an agent that retries in a loop cannot pay twice.
_blocked_requests: dict[str, float] = {}
_ALREADY_USED = re.compile(r"already[\s_-]*used|nonce[^.]{0,24}used|replay", re.IGNORECASE)
_TX_HASH = re.compile(r"^0x[0-9a-fA-F]{64}$")
_TX_KEYS = ("transaction", "txHash", "transactionHash", "tx_hash", "transaction_hash")


_state_loaded = False


def _state_path() -> str | None:
    """Where unknown-outcome authorizations are kept across restarts (None = memory only)."""
    if (_env("RDX_PERSIST_PAYMENTS") or "1").lower() in {"0", "false", "no"}:
        return None
    base = _env("RDX_STATE_DIR")
    if base is None:
        root = os.environ.get("LOCALAPPDATA") if os.name == "nt" else None
        base = os.path.join(root, "rdx-data-mcp") if root else os.path.join(os.path.expanduser("~"), ".cache", "rdx-data-mcp")
    return os.path.join(base, STATE_FILE)


def _load_state() -> None:
    """Read the stored entries once per process; expired ones are dropped."""
    global _state_loaded
    if _state_loaded:
        return
    _state_loaded = True
    path = _state_path()
    if not path or not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        now = time.time()
        for fingerprint, item in (data.get("pending") or {}).items():
            if float(item["expires"]) > now and fingerprint not in _pending_payments:
                _pending_payments[fingerprint] = _PendingPayment(
                    item["header_name"], item["header_value"], Decimal(item["amount_usdc"]), item["payer"], float(item["expires"])
                )
        for fingerprint, deadline in (data.get("blocked") or {}).items():
            if float(deadline) > now:
                _blocked_requests.setdefault(fingerprint, float(deadline))
    except Exception:  # a damaged file must never stop a call; it is rewritten on the next change
        logger.warning("Ignoring unreadable payment state file %s", path)


def _save_state() -> None:
    path = _state_path()
    if not path:
        return
    now = time.time()
    data = {
        "note": "rdx-data-mcp: signed payment authorizations whose outcome is unknown; kept until they expire",
        "pending": {
            fingerprint: {
                "header_name": entry.header_name,
                "header_value": entry.header_value,
                "amount_usdc": str(entry.amount_usdc),
                "payer": entry.payer,
                "expires": entry.expires,
            }
            for fingerprint, entry in _pending_payments.items()
            if entry.expires > now
        },
        "blocked": {fingerprint: deadline for fingerprint, deadline in _blocked_requests.items() if deadline > now},
    }
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temporary = f"{path}.{os.getpid()}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(temporary, path)
    except OSError:
        logger.warning("Could not write the payment state file %s; keeping it in memory only", path)


def _remember_pending(fingerprint: str, entry: _PendingPayment) -> None:
    _load_state()
    _pending_payments[fingerprint] = entry
    _save_state()


def _forget_pending(fingerprint: str) -> None:
    _load_state()
    if _pending_payments.pop(fingerprint, None) is not None:
        _save_state()


def _block(fingerprint: str) -> None:
    _load_state()
    _blocked_requests[fingerprint] = time.time() + BLOCK_AFTER_UNKNOWN_SECONDS
    _save_state()


def _is_blocked(fingerprint: str) -> bool:
    _load_state()
    deadline = _blocked_requests.get(fingerprint)
    if deadline is None:
        return False
    if time.time() > deadline:
        _blocked_requests.pop(fingerprint, None)
        _save_state()
        return False
    return True


def _get_pending_payment(fingerprint: str) -> _PendingPayment | None:
    _load_state()
    entry = _pending_payments.get(fingerprint)
    if entry is None:
        return None
    if time.time() > entry.expires:
        _forget_pending(fingerprint)
        return None
    return entry


def _make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,
        headers={"User-Agent": f"rdx-data-mcp/{__version__}", "Accept": "application/json"},
    )


def _paid_timeout_seconds() -> float:
    """Timeout for a request that carries a payment (see PAID_REQUEST_TIMEOUT_SECONDS)."""
    raw = os.environ.get(PAID_TIMEOUT_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = PAID_REQUEST_TIMEOUT_SECONDS
        if math.isfinite(value):
            return min(max(value, PAID_TIMEOUT_MIN_SECONDS), PAID_TIMEOUT_MAX_SECONDS)
    return PAID_REQUEST_TIMEOUT_SECONDS


async def _send(
    client: httpx.AsyncClient, request: _Request, headers: dict[str, str] | None = None
) -> httpx.Response:
    # Extra headers mean a payment is attached: wait longer for the answer.
    timeout = _paid_timeout_seconds() if headers else REQUEST_TIMEOUT_SECONDS
    return await client.request(
        request.method,
        request.url,
        params=request.params,
        json=request.json_body,
        headers=headers,
        timeout=timeout,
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

    if hosted_mode() and not _env(API_KEY_ENV):
        return _error(
            "api_key_required",
            "This hosted RDX server pays only with your own prepaid RDX API key. Send it with every request as "
            "the header 'X-API-Key: rdx_live_...' (or 'Authorization: Bearer rdx_live_...'). Nothing was charged.",
            how_to_get="Buy a key at https://rdxdata.xyz/keys (USDC on Base; the key appears right away), or run the "
            "local server (uvx rdx-data-mcp) to pay per call from your own Base wallet or Skyfire key.",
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
            f"No response from {urlparse(url).hostname} in time "
            f"({REQUEST_TIMEOUT_SECONDS:.0f}s to quote a price, {_paid_timeout_seconds():.0f}s once "
            "a payment is attached). If a payment was already signed, repeating the identical call "
            "re-sends the same authorization, which can be settled only once.",
        )
    except httpx.HTTPError as exc:
        return _error("network_error", f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # last resort: tools must return data, not crash the server
        logger.exception("Unexpected error calling %s", urlparse(url).hostname)
        return _error("internal_error", f"{type(exc).__name__} while calling the RDX endpoint.")


# --------------------------------------------------------------------------
# Rail selection
# --------------------------------------------------------------------------

# x402 outcomes where nothing was settled: this client stopped before sending an authorization,
# or the seller rejected it outright (HTTP 402 with a reason, for example an empty wallet).
# Falling back to Skyfire then can never lead to paying the same call twice. Deliberately
# excluded: timeouts and server errors after the authorization was sent (outcome unknown) and
# "amount_exceeds_cap" (the user's spending limit must not be bypassed).
_X402_NOTHING_SETTLED = frozenset(
    {
        "unsupported_network",
        "unsupported_asset",
        "unsupported_scheme",
        "invoice_unreadable",
        "eth_account_not_installed",
        "invalid_private_key",
        "signing_failed",
        "payment_not_accepted",
        "resource_mismatch",
    }
)


async def _route_payment(
    client: httpx.AsyncClient,
    request: _Request,
    price_usdc: Any,
    skyfire_token_type: str | None,
) -> dict:
    """API key first when set; then x402 when a wallet key is set; Skyfire is the secondary rail."""
    skyfire_ready = bool(_env("SKYFIRE_API_KEY"))
    wallet_ready = bool(_env("BUYER_PRIVATE_KEY"))

    challenge: httpx.Response | None = None  # a 402 already received with the key, reused by x402
    api_key = _env(API_KEY_ENV)
    if api_key and _is_rdx_host(request.url):  # never sent to a custom host
        outcome = await _try_api_key(client, request, api_key, other_rails=wallet_ready or skyfire_ready)
        if isinstance(outcome, dict):
            return outcome
        challenge = outcome
    # A Skyfire "kya" token only identifies the agent and costs nothing, so it is
    # tried before spending on-chain.
    free_identity_token = skyfire_ready and _resolve_token_type(skyfire_token_type) == "kya"

    if wallet_ready and not free_identity_token:
        try:
            return await _pay_with_x402(client, request, None, challenge)
        except PaymentError as exc:
            if not skyfire_ready or exc.code not in _X402_NOTHING_SETTLED:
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
    return await _pay_with_x402(client, request, note, challenge)


# --------------------------------------------------------------------------
# API key (prepaid credit), tried before any on-chain rail
# --------------------------------------------------------------------------

_KEY_REJECTED = frozenset({"invalid_api_key", "api_key_revoked"})


def _error_code(response: httpx.Response) -> str:
    data = _try_json(response)
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            return str(error.get("code") or "")
        if isinstance(error, str):
            return error
    return ""


def _is_x402_challenge(response: httpx.Response) -> bool:
    if response.status_code != 402:
        return False
    if response.headers.get("payment-required"):
        return True
    data = _try_json(response)
    return isinstance(data, dict) and bool(data.get("accepts") or data.get("paymentRequirements"))


async def _try_api_key(
    client: httpx.AsyncClient, request: _Request, api_key: str, *, other_rails: bool
) -> dict | httpx.Response | None:
    """A final result (dict), a 402 challenge to pay on-chain (the service takes no keys), or None (go on unpaid)."""
    response = await _send(client, request, {API_KEY_HEADER: api_key})
    meta: dict[str, Any] = {}
    gateway = response.headers.get("x-payment-gateway")
    if gateway:
        meta["gateway"] = gateway
    credit = response.headers.get("x-credit-remaining-usdc")
    if credit:
        meta["credit_remaining_usdc"] = credit
    code = _error_code(response)

    if _is_x402_challenge(response) and code != "insufficient_credit":
        logger.info("%s takes no API key yet; paying on-chain", urlparse(request.url).hostname)
        return response
    if (response.status_code == 402 and code == "insufficient_credit") or (
        response.status_code in (401, 403) and code in _KEY_REJECTED
    ):
        if other_rails:
            logger.info("API key not usable (%s); trying the on-chain rails", code)
            return None
        reason = "has no credit left" if code == "insufficient_credit" else "was refused"
        return _error(
            "api_key_" + ("no_credit" if code == "insufficient_credit" else "rejected"),
            f"The RDX API key {reason} (HTTP {response.status_code}). Nothing was charged. Top up or replace "
            "RDX_API_KEY, or set BUYER_PRIVATE_KEY / SKYFIRE_API_KEY to pay per call.",
            status_code=response.status_code,
            detail=_try_json(response) if _try_json(response) is not _NOT_JSON else response.text[:300],
        )
    if _paywall_in_ok(response):
        raise PaymentError("unexpected_paywall", _PAYWALL_MESSAGE, status_code=response.status_code)
    return _finalize(response, "api_key", meta)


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
# Primary rail: x402 v2 (signed USDC authorization on Base mainnet)
# --------------------------------------------------------------------------


async def _pay_with_x402(
    client: httpx.AsyncClient,
    request: _Request,
    skyfire_note: str | None,
    challenge: httpx.Response | None = None,
) -> dict:
    fingerprint = request.fingerprint()

    if _is_blocked(fingerprint):
        raise PaymentError(
            "payment_outcome_unknown",
            "An earlier payment authorization for this identical request was reported as already "
            "used, so it was probably settled. No new payment is signed for this request for "
            f"{BLOCK_AFTER_UNKNOWN_SECONDS // 60} minutes. Check the wallet's latest USDC transfers "
            "on Basescan.",
        )

    # An authorization for this exact request was already sent and its outcome is unknown
    # (timeout or server error): re-send the same one. It can be settled at most once.
    pending = _get_pending_payment(fingerprint)
    if pending is not None:
        response = await _send(client, request, {pending.header_name: pending.header_value})
        return _after_payment(
            response, fingerprint, pending.amount_usdc, pending.payer, None, resent=True
        )

    response = challenge if challenge is not None else await _send(client, request)
    if response.status_code != 402:
        if _paywall_in_ok(response):
            raise PaymentError("unexpected_paywall", _PAYWALL_MESSAGE, status_code=response.status_code)
        return _finalize(response, "none")

    invoice = _parse_invoice(response)
    private_key = _env("BUYER_PRIVATE_KEY")
    if private_key is None:
        return _setup_guide(invoice, skyfire_note)
    if invoice is None:
        raise PaymentError(
            "invoice_unreadable",
            "The service returned HTTP 402 but the invoice could not be decoded "
            "(expected a Base64 PAYMENT-REQUIRED header or a JSON body with payTo and amount).",
        )

    _check_invoice(invoice)
    _check_resource(invoice, request.url)
    header_name, header_value, payer = _build_payment_header(private_key, invoice)
    # Kept until the outcome is known, so that a retry after a timeout re-sends this same
    # authorization instead of signing a new one.
    _remember_pending(
        fingerprint,
        _PendingPayment(header_name, header_value, invoice.amount_usdc, payer, time.time() + invoice.max_timeout_seconds),
    )
    logger.info("Signed a %s USDC authorization for %s", _money(invoice.amount_usdc), invoice.pay_to)

    response = await _send(client, request, {header_name: header_value})
    return _after_payment(response, fingerprint, invoice.amount_usdc, payer, invoice.pay_to)


def _after_payment(
    response: httpx.Response,
    fingerprint: str,
    amount_usdc: Decimal,
    payer: str,
    pay_to: str | None,
    *,
    resent: bool = False,
) -> dict:
    status = response.status_code
    meta: dict[str, Any] = {"amount_usdc": _money(amount_usdc), "network": "base", "payer": payer}
    if resent:
        meta["resent_authorization"] = True

    if 200 <= status < 300:
        _forget_pending(fingerprint)
        settlement = _settlement_info(response)
        transaction = next(
            (settlement[key] for key in _TX_KEYS if isinstance(settlement.get(key), str) and settlement[key]),
            None,
        )
        if transaction:
            meta["tx_hash"] = transaction
            meta["explorer_url"] = f"https://basescan.org/tx/{transaction}"
        else:
            meta["settlement_receipt"] = "not returned"
            seen = sorted(
                name
                for name in response.headers.keys()
                if any(word in name.lower() for word in ("payment", "x402", "settle"))
            )
            if seen:
                meta["payment_headers_seen"] = seen  # header names only, to help diagnose the seller
        return _finalize(response, "x402", meta)

    if status == 402:
        # The seller refused the authorization outright, so nothing was settled.
        _forget_pending(fingerprint)
        reason = _rejection_reason(response)
        extra: dict[str, Any] = {
            "reason": reason,
            "amount_usdc": _money(amount_usdc),
            "payer": payer,
        }
        if pay_to:
            extra["pay_to"] = pay_to
        if _ALREADY_USED.search(reason):
            # The same authorization reached the service before (typically the first attempt timed
            # out after the service had accepted it), so the money has most likely been settled.
            _block(fingerprint)
            extra["check_wallet"] = f"https://basescan.org/address/{payer}#tokentxns"
            raise PaymentError(
                "payment_outcome_unknown",
                "The service says this payment authorization was already used. That usually means "
                "an earlier attempt was settled (or is still being processed) even though its "
                "response never arrived. Do NOT pay again: check the wallet's latest USDC transfers "
                "on Basescan, then try again later.",
                **extra,
            )
        raise PaymentError(
            "payment_not_accepted",
            "The service rejected the signed USDC authorization (HTTP 402), so no payment was "
            "settled. Funds only move when the service settles an authorization; check the "
            "wallet's USDC balance on Base if you are unsure.",
            **extra,
        )

    if status >= 500:
        # Outcome unknown: keep the authorization so a retry re-sends it instead of signing again.
        meta["note"] = (
            "The service failed after receiving the signed authorization. Retrying re-sends "
            "the same authorization, which can be settled at most once."
        )
    else:
        _forget_pending(fingerprint)
    return _finalize(response, "x402", meta)


_PAYWALL_MESSAGE = (
    "The service answered with a success status but its answer is a payment request (an x402 "
    "PaymentRequired object). That points to a misconfigured paywall or proxy; nothing was paid "
    "and the answer was not handed over as data."
)


def _paywall_in_ok(response: httpx.Response) -> bool:
    """A 2xx that is really a payment request (header, or a version 2 PaymentRequired body)."""
    if not 200 <= response.status_code < 300:
        return False
    if response.headers.get("payment-required"):
        return True
    data = _try_json(response)
    return isinstance(data, dict) and "x402Version" in data and isinstance(data.get("accepts"), list)


def _offer_resource(invoice: Invoice) -> str | None:
    resource = invoice.payment_required.get("resource") if isinstance(invoice.payment_required, dict) else None
    if isinstance(resource, dict):
        resource = resource.get("url")
    if not resource:
        resource = invoice.requirement.get("resource")  # x402 v1 puts it in the requirement
    return resource if isinstance(resource, str) and resource.strip() else None


def _check_resource(invoice: Invoice, requested: str) -> None:
    """Refuse an offer for another address than the one called (path must match; the query is not compared).

    Two hosts under rdxdata.xyz are accepted as the same service (compute.rdxdata.xyz is served by depin.rdxdata.xyz),
    the path never is."""
    resource = _offer_resource(invoice)
    if resource is None:
        return
    offered, asked = urlparse(resource.strip()), urlparse(requested)
    same_host = (offered.hostname or "").lower() == (asked.hostname or "").lower()
    both_rdx = _is_rdx_host(resource) and _is_rdx_host(requested)
    same_path = (offered.path or "/").rstrip("/") == (asked.path or "/").rstrip("/")
    if offered.scheme != asked.scheme or not same_path or not (same_host or both_rdx):
        raise PaymentError(
            "resource_mismatch",
            f"The payment offer is for {resource!r}, not for the address that was called. Nothing was signed.",
            invoice=invoice.to_dict(),
        )


def _settlement_info(response: httpx.Response) -> dict[str, Any]:
    """Decode the settlement receipt (``PAYMENT-RESPONSE``) the facilitator's result is returned in."""
    for name in SETTLEMENT_HEADERS:
        value = response.headers.get(name)
        if value:
            data = _decode_json_blob(value)
            if isinstance(data, dict):
                return data
            if _TX_HASH.match(value.strip()):
                return {"transaction": value.strip()}
    return {}


def _rejection_reason(response: httpx.Response) -> str:
    candidates: list[Any] = []
    header = response.headers.get("payment-required")
    if header:
        candidates.append(_decode_json_blob(header))
    candidates.append(_try_json(response))
    for payload in candidates:
        if isinstance(payload, dict):
            for key in ("error", "errorReason", "invalidReason", "reason", "message", "detail"):
                value = payload.get(key)
                if value:
                    return str(value)[:200]
    return "no reason given"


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
        on_base = [
            entry for entry in entries if entry.get("network") and _is_base_network(entry.get("network"))
        ]
        exact = [e for e in on_base if str(e.get("scheme") or "exact").strip().lower() == "exact"]
        usdc = [e for e in exact if str(e.get("asset") or "usdc").strip().lower() in {"usdc", BASE_USDC_ADDRESS.lower()}]
        if usdc or exact:
            # The cheapest offer: a dearer tier listed first must not make a payable call fail.
            return min(usdc or exact, key=_offer_atomic)
        if on_base:
            return on_base[0]
        return entries[0] if entries else None
    return payload  # flat invoice: {"asset": ..., "payTo": ..., "amount": ...}


_AMOUNT_KEYS = ("amount", "maxAmountRequired", "max_amount_required", "amount_usdc")


def _offer_atomic(entry: dict) -> float:
    for key in _AMOUNT_KEYS:
        if entry.get(key) is not None:
            parsed = _parse_amount(entry[key], is_decimal_usdc=key == "amount_usdc")
            return float(parsed[1]) if parsed else math.inf
    return math.inf


def _parse_amount(raw: Any, *, is_decimal_usdc: bool) -> tuple[Decimal, int] | None:
    text = str(raw).strip()
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    if is_decimal_usdc:
        atomic = int((value * USDC_UNIT).to_integral_value(rounding=ROUND_CEILING))
        return value, atomic
    if not text.isdigit():
        # x402 amounts are integer atomic units: "0.01", "1e4" or "+5" are refused, not guessed.
        return None
    atomic = int(value)  # x402 amounts are integer atomic units (USDC has 6 decimals)
    return Decimal(atomic) / USDC_UNIT, atomic


def _invoice_from_requirement(
    requirement: dict, payment_required: Any = None, default_version: int = 2
) -> Invoice | None:
    pay_to = requirement.get("payTo") or requirement.get("pay_to")
    if not isinstance(pay_to, str) or len(pay_to) != 42 or not pay_to.startswith("0x"):
        return None
    try:
        int(pay_to[2:], 16)
    except ValueError:
        return None

    parsed = None
    for key in _AMOUNT_KEYS:
        if requirement.get(key) is not None:
            parsed = _parse_amount(requirement[key], is_decimal_usdc=key == "amount_usdc")
            break
    if parsed is None:
        return None
    usdc, atomic = parsed

    document = payment_required if isinstance(payment_required, dict) else requirement
    try:
        version = int(document.get("x402Version"))
    except (TypeError, ValueError):
        version = 1 if "maxAmountRequired" in requirement else default_version
    try:
        timeout = int(requirement.get("maxTimeoutSeconds"))
    except (TypeError, ValueError):
        timeout = AUTH_DEFAULT_TIMEOUT_SECONDS
    timeout = min(max(timeout, AUTH_MIN_TIMEOUT_SECONDS), AUTH_MAX_TIMEOUT_SECONDS)

    return Invoice(
        amount_usdc=usdc,
        amount_atomic=atomic,
        pay_to=pay_to,
        network=str(requirement.get("network") or requirement.get("chain") or "base"),
        asset=str(requirement.get("asset") or "USDC"),
        scheme=str(requirement.get("scheme") or "exact").strip().lower(),
        x402_version=version,
        max_timeout_seconds=timeout,
        requirement=requirement,
        payment_required=document,
    )


def _parse_invoice(response: httpx.Response) -> Invoice | None:
    """Decode the 402 invoice from the PAYMENT-REQUIRED header, else from the JSON body."""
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
            invoice = _invoice_from_requirement(requirement, payload)
            if invoice is not None:
                return invoice
    return None


def _check_invoice(invoice: Invoice) -> None:
    """Refuse anything other than a capped USDC payment on Base mainnet."""
    if invoice.scheme != "exact":
        raise PaymentError(
            "unsupported_scheme",
            f"The invoice uses the payment scheme {invoice.scheme!r}; only the x402 'exact' "
            "scheme is supported.",
            invoice=invoice.to_dict(),
        )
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
                    f"Fund it with USDC on Base mainnet (contract {BASE_USDC_ADDRESS}). "
                    "No ETH is needed: each payment is a signed authorization that the service settles.",
                    "Put its private key into BUYER_PRIVATE_KEY.",
                    f"Each payment is capped at {_money(_max_payment_usdc())} USDC "
                    "(change with RDX_MAX_PAYMENT_USDC).",
                ],
                "env": {"BUYER_PRIVATE_KEY": "0x<private key of the dedicated wallet>"},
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
# Offline signing of the x402 "exact" payment (eth-account is imported lazily)
# --------------------------------------------------------------------------


def _hex(data: Any) -> str:
    return "0x" + bytes(data).hex()


def _sign_authorization(
    private_key: str,
    invoice: Invoice,
    *,
    now: int | None = None,
    nonce: bytes | None = None,
) -> tuple[str, dict[str, str], str]:
    """Sign an EIP-3009 transferWithAuthorization of USDC on Base.

    Returns ``(signature, authorization, payer)``. Nothing is sent anywhere: the seller's
    facilitator submits the signed authorization on-chain, so no gas and no RPC are needed.
    """
    try:
        from eth_account import Account
        from eth_account.messages import encode_typed_data
        from eth_utils import to_checksum_address
    except ImportError:
        raise PaymentError(
            "eth_account_not_installed",
            "The 'eth-account' package is required for x402 payments: pip install eth-account",
        ) from None

    key = private_key if private_key.startswith("0x") else "0x" + private_key
    try:
        account = Account.from_key(key)
    except Exception:
        raise PaymentError(
            "invalid_private_key", "BUYER_PRIVATE_KEY is not a valid 32-byte hex private key."
        ) from None

    extra = invoice.requirement.get("extra")
    extra = extra if isinstance(extra, dict) else {}
    domain = {
        "name": str(extra.get("name") or "USD Coin"),
        "version": str(extra.get("version") or "2"),
        "chainId": BASE_CHAIN_ID,
        "verifyingContract": BASE_USDC_ADDRESS,
    }
    issued_at = int(time.time()) if now is None else now
    valid_after = issued_at - AUTH_VALID_AFTER_SKEW_SECONDS  # tolerate clock skew
    valid_before = issued_at + invoice.max_timeout_seconds
    nonce_bytes = secrets.token_bytes(32) if nonce is None else nonce
    recipient = to_checksum_address(invoice.pay_to)
    message = {
        "from": account.address,
        "to": recipient,
        "value": invoice.amount_atomic,
        "validAfter": valid_after,
        "validBefore": valid_before,
        "nonce": nonce_bytes,
    }
    try:
        signable = encode_typed_data(
            domain_data=domain, message_types=_EIP3009_TYPES, message_data=message
        )
        signature = _hex(Account.sign_message(signable, private_key=key).signature)
        if Account.recover_message(signable, signature=signature) != account.address:
            raise ValueError("the signature does not recover to the wallet address")
    except Exception as exc:
        raise PaymentError(
            "signing_failed",
            f"Could not sign the USDC authorization: {type(exc).__name__}: {str(exc)[:200]}",
        ) from None

    authorization = {
        "from": account.address,
        "to": recipient,
        "value": str(invoice.amount_atomic),
        "validAfter": str(valid_after),
        "validBefore": str(valid_before),
        "nonce": "0x" + nonce_bytes.hex(),
    }
    return signature, authorization, account.address


def _build_payment_header(private_key: str, invoice: Invoice) -> tuple[str, str, str]:
    """Return ``(header name, Base64 header value, payer address)`` for the paid retry."""
    signature, authorization, payer = _sign_authorization(private_key, invoice)
    inner = {"signature": signature, "authorization": authorization}
    if invoice.x402_version >= 2:
        document: dict[str, Any] = {"x402Version": 2}
        resource = invoice.payment_required.get("resource")
        if resource is not None:
            document["resource"] = resource
        document["accepted"] = invoice.requirement
        document["payload"] = inner
        extensions = invoice.payment_required.get("extensions")
        if extensions:
            document["extensions"] = extensions
        name = PAYMENT_HEADER_V2
    else:
        document = {
            "x402Version": 1,
            "scheme": invoice.scheme,
            "network": str(invoice.requirement.get("network") or "base"),
            "payload": inner,
        }
        name = PAYMENT_HEADER_V1
    encoded = base64.b64encode(json.dumps(document, separators=(",", ":")).encode("utf-8"))
    return name, encoded.decode("ascii"), payer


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


def _max_response_bytes() -> int:
    raw = _env("RDX_MAX_RESPONSE_BYTES")
    try:
        return max(10_000, int(raw)) if raw else DEFAULT_MAX_RESPONSE_BYTES
    except ValueError:
        return DEFAULT_MAX_RESPONSE_BYTES


def _finalize(response: httpx.Response, protocol: str, extra: dict[str, Any] | None = None) -> dict:
    meta: dict[str, Any] = {"protocol": protocol}
    if extra:
        meta.update(extra)

    size, limit = len(response.content), _max_response_bytes()
    if size > limit:
        # Not handed to the agent whole; any payment made is still reported in _rdx_payment.
        return _error(
            "response_too_large",
            f"The RDX endpoint answered with {size} bytes, above RDX_MAX_RESPONSE_BYTES ({limit}). The answer "
            "was not passed on; ask for less (fewer items or pages) or raise the limit.",
            status_code=response.status_code,
            preview=response.text[:500],
            _rdx_payment=meta,
        )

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
