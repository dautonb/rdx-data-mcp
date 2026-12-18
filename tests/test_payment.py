"""Offline tests for the dual-protocol payment handler (no network, no chain)."""

import asyncio
import base64
import json
import sys
import time
from decimal import Decimal

import httpx
import pytest

from rdx_data_mcp import payment

URL = "https://pulse.rdxdata.xyz/v1/pulse/market"
PAY_TO = "0x" + "ab" * 20
TX = "0x" + "11" * 32
PAYER = "0x" + "77" * 20
SIG = "0x" + "5a" * 65
KEY = "0x" + "22" * 32
ENV_VARS = (
    "SKYFIRE_API_KEY",
    "BUYER_PRIVATE_KEY",
    "RDX_MAX_PAYMENT_USDC",
    "RDX_PAID_TIMEOUT_SECONDS",
    "RDX_SKYFIRE_TOKEN_TYPE",
    "RDX_SKYFIRE_SERVICE_IDS",
    "RDX_ALLOW_CUSTOM_HOSTS",
    "SKYFIRE_API_BASE",
    "RDX_API_KEY",
    "RDX_MAX_RESPONSE_BYTES",
    "RDX_PERSIST_PAYMENTS",
)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def clean_state(monkeypatch, tmp_path):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RDX_STATE_DIR", str(tmp_path))  # never the real ~/.cache during tests
    monkeypatch.setattr(payment, "_state_loaded", True)
    payment._pending_payments.clear()
    payment._blocked_requests.clear()


def install(monkeypatch, handler):
    monkeypatch.setattr(
        payment,
        "_make_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5),
    )


def b64(document):
    return base64.b64encode(json.dumps(document).encode()).decode()


def decode(header_value):
    return json.loads(base64.b64decode(header_value))


def invoice_response(
    amount="10000",
    network="base",
    asset=payment.BASE_USDC_ADDRESS,
    pay_to=PAY_TO,
    as_header=True,
    scheme="exact",
    resource=None,
    max_timeout=None,
):
    requirement = {"scheme": scheme, "network": network, "amount": amount, "asset": asset, "payTo": pay_to}
    if max_timeout is not None:
        requirement["maxTimeoutSeconds"] = max_timeout
    body = {"x402Version": 2, "accepts": [requirement]}
    if resource is not None:
        body["resource"] = resource
    if as_header:
        return httpx.Response(402, headers={"Payment-Required": b64(body)}, json={})
    return httpx.Response(402, json=body)


def settled(transaction=TX):
    """A 200 response carrying the facilitator's settlement receipt."""
    receipt = {"success": True, "transaction": transaction, "network": "eip155:8453", "payer": PAYER}
    return httpx.Response(200, json={"ok": True}, headers={"PAYMENT-RESPONSE": b64(receipt)})


def install_signing(monkeypatch):
    """Replace the real EIP-3009 signing; records the invoice of every signature made."""
    calls = []

    def fake_sign(private_key, invoice, **kwargs):
        calls.append(invoice)
        authorization = {
            "from": PAYER,
            "to": invoice.pay_to,
            "value": str(invoice.amount_atomic),
            "validAfter": "1",
            "validBefore": "2",
            "nonce": "0x" + "00" * 32,
        }
        return SIG, authorization, PAYER

    monkeypatch.setattr(payment, "_sign_authorization", fake_sign)
    return calls


def install_failing_signing(monkeypatch, code):
    calls = []

    def fake_sign(private_key, invoice, **kwargs):
        calls.append(invoice)
        raise payment.PaymentError(code, f"simulated {code}")

    monkeypatch.setattr(payment, "_sign_authorization", fake_sign)
    return calls


# --------------------------------------------------------------------------
# Skyfire (secondary rail)
# --------------------------------------------------------------------------


def test_skyfire_kya_token_flow(monkeypatch):
    monkeypatch.setenv("SKYFIRE_API_KEY", "sk-test")
    seen = {}

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            seen["path"] = request.url.path
            seen["body"] = json.loads(request.content)
            seen["key_header"] = request.headers.get("skyfire-api-key")
            return httpx.Response(200, json={"token": "jwt-abc"})
        seen["kyapay"] = request.headers.get("kyapay-token")
        return httpx.Response(200, json={"btc": 100000})

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.001", skyfire_token_type="kya"))

    assert result["btc"] == 100000
    assert result["_rdx_payment"] == {"protocol": "skyfire", "token_type": "kya"}
    assert seen["path"] == "/api/v1/tokens"
    assert seen["body"]["type"] == "kya"
    assert "tokenAmount" not in seen["body"]
    assert seen["body"]["sellerDomainOrUrl"] == "pulse.rdxdata.xyz"
    assert seen["key_header"] == "sk-test"
    assert seen["kyapay"] == "jwt-abc"


def test_skyfire_paid_token_sized_to_price_with_service_id(monkeypatch):
    monkeypatch.setenv("SKYFIRE_API_KEY", "sk-test")
    monkeypatch.setenv("RDX_SKYFIRE_SERVICE_IDS", json.dumps({"pulse": "svc-1"}))
    seen = {}

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"token": "jwt-pay"})
        return httpx.Response(200, json={"ok": True})

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc=Decimal("0.01")))

    assert result["_rdx_payment"]["token_type"] == "kya-pay"
    assert seen["body"]["type"] == "kya-pay"
    assert seen["body"]["tokenAmount"] == "0.01"
    assert seen["body"]["sellerServiceId"] == "svc-1"
    assert "sellerDomainOrUrl" not in seen["body"]


def test_skyfire_token_failure_falls_back_to_x402_guide(monkeypatch):
    monkeypatch.setenv("SKYFIRE_API_KEY", "sk-test")

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(401, json={"message": "bad key"})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["error"] == "payment_required"
    assert "skyfire_token_error" in result["skyfire_attempt"]
    assert result["invoice"]["amount_usdc"] == "0.01"


def test_skyfire_rejection_by_seller_falls_back(monkeypatch):
    monkeypatch.setenv("SKYFIRE_API_KEY", "sk-test")

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(200, json={"token": "jwt"})
        return invoice_response()  # 402 with or without the Skyfire header

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["error"] == "payment_required"
    assert "skyfire_rejected" in result["skyfire_attempt"]


# --------------------------------------------------------------------------
# x402 (primary rail)
# --------------------------------------------------------------------------


def test_guide_without_any_keys_decodes_base64_header(monkeypatch):
    install(monkeypatch, lambda request: invoice_response(amount="50000"))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "payment_required"
    assert result["invoice"]["amount_usdc"] == "0.05"
    assert result["invoice"]["pay_to"] == PAY_TO
    assert result["invoice"]["network"] == "base"
    wallet = result["how_to_pay"]["option_1_base_usdc_wallet"]
    assert list(wallet["env"]) == ["BUYER_PRIVATE_KEY"]  # no RPC endpoint is needed any more
    assert "No ETH is needed" in " ".join(wallet["steps"])
    assert "SKYFIRE_API_KEY" in result["how_to_pay"]["option_2_skyfire"]["env"]


def test_json_body_invoice_fallback_with_v1_field_names(monkeypatch):
    body = {
        "x402Version": 1,
        "accepts": [
            {"network": "base", "maxAmountRequired": "20000", "asset": "USDC", "payTo": PAY_TO}
        ],
    }
    install(monkeypatch, lambda request: httpx.Response(402, json=body))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["invoice"]["amount_usdc"] == "0.02"


def test_decimal_amount_is_refused_not_guessed(monkeypatch):
    """x402 amounts are integer atomic units (x402-conformance K13): "0.01" is not read as USDC any more."""
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    for amount in ("0.01", "1e4", "+5"):
        install(monkeypatch, lambda request, amount=amount: invoice_response(amount=amount))
        assert run(payment.call_rdx_endpoint(URL))["error"] == "invoice_unreadable"
    assert signed == []


def test_exact_requirement_on_base_is_preferred(monkeypatch):
    base_exact = {
        "scheme": "exact",
        "network": "eip155:8453",
        "amount": "20000",
        "asset": payment.BASE_USDC_ADDRESS,
        "payTo": PAY_TO,
    }
    body = {
        "x402Version": 2,
        "accepts": [
            {**base_exact, "network": "eip155:1", "amount": "1"},
            {**base_exact, "scheme": "upto", "amount": "2"},
            base_exact,
        ],
    }
    install(monkeypatch, lambda request: httpx.Response(402, json=body))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["invoice"]["amount_usdc"] == "0.02"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 300), (5, 30), (120, 120), (99999, 900), ("abc", 300)],
)
def test_authorization_validity_window_is_clamped(raw, expected):
    requirement = {"scheme": "exact", "network": "base", "amount": "1", "payTo": PAY_TO}
    if raw is not None:
        requirement["maxTimeoutSeconds"] = raw
    assert payment._invoice_from_requirement(requirement).max_timeout_seconds == expected


def test_pays_with_a_signed_authorization_and_retries(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    seen = []

    def handler(request):
        header = request.headers.get("PAYMENT-SIGNATURE")
        seen.append((str(request.url), header))
        if header:
            return settled()
        return invoice_response(resource={"url": URL, "mimeType": "application/json"})

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, params={"url": "https://example.com", "skip": None}))

    assert result["ok"] is True
    assert result["_rdx_payment"] == {
        "protocol": "x402",
        "amount_usdc": "0.01",
        "network": "base",
        "payer": PAYER,
        "tx_hash": TX,
        "explorer_url": f"https://basescan.org/tx/{TX}",
    }
    assert len(signed) == 1
    assert signed[0].amount_atomic == 10000
    assert signed[0].pay_to == PAY_TO
    assert seen[0][0] == seen[1][0]  # identical request retried (same URL and params)
    assert "skip" not in seen[0][0]

    document = decode(seen[1][1])
    assert document["x402Version"] == 2
    assert document["accepted"]["payTo"] == PAY_TO  # the seller's own requirement, unchanged
    assert document["accepted"]["amount"] == "10000"
    assert document["resource"] == {"url": URL, "mimeType": "application/json"}
    assert document["payload"]["signature"] == SIG
    assert document["payload"]["authorization"]["value"] == "10000"
    assert payment._pending_payments == {}


def test_success_without_a_settlement_receipt_has_no_tx_hash(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)
    install(
        monkeypatch,
        lambda request: httpx.Response(200, json={"ok": True})
        if request.headers.get("PAYMENT-SIGNATURE")
        else invoice_response(),
    )
    result = run(payment.call_rdx_endpoint(URL))

    assert result["_rdx_payment"] == {
        "protocol": "x402",
        "amount_usdc": "0.01",
        "network": "base",
        "payer": PAYER,
        "settlement_receipt": "not returned",
    }


def test_unreadable_settlement_header_is_reported_by_name_only(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)
    install(
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"ok": True}, headers={"X-Payment-Response": "not-a-receipt", "X-Other": "1"}
        )
        if request.headers.get("PAYMENT-SIGNATURE")
        else invoice_response(),
    )
    meta = run(payment.call_rdx_endpoint(URL))["_rdx_payment"]

    assert "tx_hash" not in meta
    assert meta["payment_headers_seen"] == ["x-payment-response"]  # the value is never echoed
    assert "not-a-receipt" not in json.dumps(meta)


@pytest.mark.parametrize(
    "receipt",
    [
        b64({"success": True, "txHash": TX}),
        b64({"success": True, "transactionHash": TX}),
        json.dumps({"success": True, "transaction": TX}),  # plain JSON, not Base64
        TX,  # a bare transaction hash
    ],
)
def test_settlement_receipts_in_other_shapes_are_understood(monkeypatch, receipt):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)
    install(
        monkeypatch,
        lambda request: httpx.Response(200, json={"ok": True}, headers={"PAYMENT-RESPONSE": receipt})
        if request.headers.get("PAYMENT-SIGNATURE")
        else invoice_response(),
    )
    meta = run(payment.call_rdx_endpoint(URL))["_rdx_payment"]

    assert meta["tx_hash"] == TX
    assert meta["explorer_url"] == f"https://basescan.org/tx/{TX}"


def test_x402_v1_seller_gets_the_x_payment_header(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)
    body = {
        "x402Version": 1,
        "accepts": [
            {"scheme": "exact", "network": "base", "maxAmountRequired": "20000", "asset": "USDC", "payTo": PAY_TO}
        ],
    }
    seen = {}

    def handler(request):
        if request.headers.get("X-PAYMENT"):
            seen["headers"] = dict(request.headers)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(402, json=body)

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL))

    assert result["ok"] is True
    assert "payment-signature" not in seen["headers"]
    document = decode(seen["headers"]["x-payment"])
    assert document["x402Version"] == 1
    assert (document["scheme"], document["network"]) == ("exact", "base")
    assert document["payload"]["signature"] == SIG


def test_post_body_is_resent_unchanged_after_payment(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if request.headers.get("PAYMENT-SIGNATURE"):
            return httpx.Response(200, json={"kelly": 0.2})
        return invoice_response()

    install(monkeypatch, handler)
    body = {
        "calc_type": "kelly_criterion",
        "params": {"win_prob": 0.6, "win_loss_ratio": 1, "bankroll_usd": 1000},
    }
    result = run(
        payment.call_rdx_endpoint(
            "https://sandbox.rdxdata.xyz/v1/sandbox/quant", method="POST", json_body=body
        )
    )

    assert result["kelly"] == 0.2
    assert bodies == [body, body]


def test_amount_above_cap_is_refused_and_nothing_is_signed(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    install(monkeypatch, lambda request: invoice_response(amount="300000"))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "amount_exceeds_cap"
    assert signed == []


def test_cap_can_be_raised_with_env(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    monkeypatch.setenv("RDX_MAX_PAYMENT_USDC", "1")
    signed = install_signing(monkeypatch)

    def handler(request):
        if request.headers.get("PAYMENT-SIGNATURE"):
            return httpx.Response(200, json={"ok": True})
        return invoice_response(amount="300000")

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL))

    assert result["ok"] is True
    assert len(signed) == 1


def test_testnet_invoice_is_refused(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    install(monkeypatch, lambda request: invoice_response(network="base-sepolia"))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "unsupported_network"
    assert signed == []


def test_non_usdc_asset_is_refused(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    install(monkeypatch, lambda request: invoice_response(asset="0x" + "99" * 20))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "unsupported_asset"
    assert signed == []


def test_unsupported_scheme_is_refused(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    install(monkeypatch, lambda request: invoice_response(scheme="upto"))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "unsupported_scheme"
    assert signed == []


def test_unreadable_invoice_with_wallet_is_an_error(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    install(monkeypatch, lambda request: httpx.Response(402, text="pay me"))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "invoice_unreadable"
    assert signed == []


def test_rejected_authorization_is_reported_and_forgotten(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)

    def handler(request):
        if request.headers.get("PAYMENT-SIGNATURE"):
            return httpx.Response(402, json={"error": "insufficient_funds"})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "payment_not_accepted"
    assert result["reason"] == "insufficient_funds"
    assert result["pay_to"] == PAY_TO
    assert result["payer"] == PAYER
    assert result["amount_usdc"] == "0.01"
    assert len(signed) == 1
    assert payment._pending_payments == {}


def test_rejection_reason_is_read_from_the_payment_required_header(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)

    def handler(request):
        if request.headers.get("PAYMENT-SIGNATURE"):
            return httpx.Response(
                402, headers={"PAYMENT-REQUIRED": b64({"x402Version": 2, "error": "invalid_signature"})}
            )
        return invoice_response()

    install(monkeypatch, handler)
    assert run(payment.call_rdx_endpoint(URL))["reason"] == "invalid_signature"


def test_server_error_after_signing_resends_the_same_authorization(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    state = {"fail": True}
    sent_headers = []

    def handler(request):
        header = request.headers.get("PAYMENT-SIGNATURE")
        if header:
            sent_headers.append(header)
            if state["fail"]:
                return httpx.Response(503, json={"detail": "facilitator down"})
            return settled()
        return invoice_response()

    install(monkeypatch, handler)

    first = run(payment.call_rdx_endpoint(URL))
    assert first["error"] == "http_error"
    assert first["status_code"] == 503
    assert first["_rdx_payment"]["protocol"] == "x402"
    assert "re-sends the same authorization" in first["_rdx_payment"]["note"]
    assert len(payment._pending_payments) == 1

    state["fail"] = False
    second = run(payment.call_rdx_endpoint(URL))
    assert second["ok"] is True
    assert second["_rdx_payment"]["resent_authorization"] is True
    assert second["_rdx_payment"]["tx_hash"] == TX
    assert len(signed) == 1  # signed once, never again
    assert sent_headers[0] == sent_headers[1]
    assert payment._pending_payments == {}


def test_timeout_after_signing_resends_the_same_authorization(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    state = {"timeout": True}

    def handler(request):
        if request.headers.get("PAYMENT-SIGNATURE"):
            if state["timeout"]:
                raise httpx.ReadTimeout("slow", request=request)
            return settled()
        return invoice_response()

    install(monkeypatch, handler)

    assert run(payment.call_rdx_endpoint(URL))["error"] == "timeout"
    assert len(payment._pending_payments) == 1

    state["timeout"] = False
    second = run(payment.call_rdx_endpoint(URL))
    assert second["ok"] is True
    assert len(signed) == 1


def test_client_error_after_signing_forgets_the_authorization(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)

    def handler(request):
        if request.headers.get("PAYMENT-SIGNATURE"):
            return httpx.Response(400, json={"detail": "bad parameters"})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "http_error"
    assert result["status_code"] == 400
    assert payment._pending_payments == {}


def test_already_used_authorization_is_an_unknown_outcome_never_a_fallback(monkeypatch):
    """First attempt times out after the seller accepted it; the re-sent authorization is then 'already used'."""
    set_both_keys(monkeypatch)
    signed = install_signing(monkeypatch)
    skyfire_hits, requests_seen = [], []
    state = {"timeout": True}

    def handler(request):
        requests_seen.append(request)
        if request.url.host == "api.skyfire.xyz":
            skyfire_hits.append(request)
            return httpx.Response(200, json={"token": "jwt"})
        if request.headers.get("PAYMENT-SIGNATURE"):
            if state["timeout"]:
                state["timeout"] = False
                raise httpx.ReadTimeout("slow", request=request)
            return httpx.Response(
                402, json={"error": "payment_already_used: this payment authorization was already used"}
            )
        return invoice_response()

    install(monkeypatch, handler)

    assert run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))["error"] == "timeout"

    second = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))
    assert second["error"] == "payment_outcome_unknown"
    assert "Do NOT pay again" in second["message"]
    assert second["payer"] == PAYER
    assert second["check_wallet"] == f"https://basescan.org/address/{PAYER}#tokentxns"
    assert skyfire_hits == []  # never paid a second time through Skyfire
    assert len(signed) == 1

    sent_so_far = len(requests_seen)
    third = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))
    assert third["error"] == "payment_outcome_unknown"
    assert len(signed) == 1  # blocked: no new authorization for an identical request
    assert len(requests_seen) == sent_so_far  # and nothing was even sent


def test_a_block_expires_and_other_requests_are_not_blocked(monkeypatch):
    payment._blocked_requests["k"] = time.time() - 1
    assert payment._is_blocked("k") is False
    assert "k" not in payment._blocked_requests

    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)
    other = payment._Request("GET", URL, {"a": 1}, None).fingerprint()
    payment._blocked_requests[other] = time.time() + 600
    install(monkeypatch, lambda request: settled() if request.headers.get("PAYMENT-SIGNATURE") else invoice_response())
    assert run(payment.call_rdx_endpoint(URL))["ok"] is True  # different parameters: not blocked


def test_expired_pending_authorization_is_dropped():
    payment._pending_payments["k"] = payment._PendingPayment(
        "PAYMENT-SIGNATURE", "v", Decimal("0.01"), PAYER, time.time() - 1
    )
    assert payment._get_pending_payment("k") is None
    assert "k" not in payment._pending_payments



# --------------------------------------------------------------------------
# Rail priority: x402 first, Skyfire second
# --------------------------------------------------------------------------


def set_both_keys(monkeypatch):
    monkeypatch.setenv("SKYFIRE_API_KEY", "sk-test")
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)


def test_x402_is_used_first_when_both_rails_are_configured(monkeypatch):
    set_both_keys(monkeypatch)
    signed = install_signing(monkeypatch)
    skyfire_hits = []

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            skyfire_hits.append(request)
            return httpx.Response(200, json={"token": "jwt"})
        if request.headers.get("PAYMENT-SIGNATURE"):
            return settled()
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["_rdx_payment"]["protocol"] == "x402"
    assert len(signed) == 1
    assert skyfire_hits == []


def test_skyfire_is_the_fallback_when_the_seller_rejects_the_authorization(monkeypatch):
    set_both_keys(monkeypatch)
    signed = install_signing(monkeypatch)
    seen = {}

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(200, json={"token": "jwt-fallback"})
        seen["kyapay"] = request.headers.get("kyapay-token")
        if seen["kyapay"]:
            return httpx.Response(200, json={"ok": True})
        if request.headers.get("PAYMENT-SIGNATURE"):
            return httpx.Response(402, json={"error": "insufficient_funds"})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["ok"] is True
    assert result["_rdx_payment"]["protocol"] == "skyfire"
    assert seen["kyapay"] == "jwt-fallback"
    assert len(signed) == 1  # signed once; the seller refused it, so nothing was settled


def test_skyfire_is_the_fallback_when_the_wallet_cannot_sign(monkeypatch):
    set_both_keys(monkeypatch)
    signed = install_failing_signing(monkeypatch, "invalid_private_key")

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(200, json={"token": "jwt"})
        if request.headers.get("kyapay-token"):
            return httpx.Response(200, json={"ok": True})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["_rdx_payment"]["protocol"] == "skyfire"
    assert len(signed) == 1


def test_unsupported_invoice_falls_back_to_skyfire(monkeypatch):
    set_both_keys(monkeypatch)
    signed = install_signing(monkeypatch)

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(200, json={"token": "jwt"})
        if request.headers.get("kyapay-token"):
            return httpx.Response(200, json={"ok": True})
        return invoice_response(network="base-sepolia")

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["_rdx_payment"]["protocol"] == "skyfire"
    assert signed == []


def test_both_rails_failing_reports_the_x402_error_with_the_skyfire_note(monkeypatch):
    set_both_keys(monkeypatch)
    install_signing(monkeypatch)

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(401, json={"message": "bad key"})
        if request.headers.get("PAYMENT-SIGNATURE"):
            return httpx.Response(402, json={"error": "insufficient_funds"})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["error"] == "payment_not_accepted"
    assert "skyfire_token_error" in result["skyfire_fallback"]


def test_no_skyfire_fallback_when_the_outcome_is_unknown(monkeypatch):
    set_both_keys(monkeypatch)
    install_signing(monkeypatch)
    skyfire_hits = []

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            skyfire_hits.append(request)
            return httpx.Response(200, json={"token": "jwt"})
        if request.headers.get("PAYMENT-SIGNATURE"):
            return httpx.Response(500, json={"detail": "boom"})  # may or may not have settled
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["error"] == "http_error"
    assert result["status_code"] == 500
    assert skyfire_hits == []


def test_no_skyfire_fallback_after_a_timeout_following_the_signature(monkeypatch):
    set_both_keys(monkeypatch)
    install_signing(monkeypatch)
    skyfire_hits = []

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            skyfire_hits.append(request)
            return httpx.Response(200, json={"token": "jwt"})
        if request.headers.get("PAYMENT-SIGNATURE"):
            raise httpx.ReadTimeout("slow", request=request)
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["error"] == "timeout"
    assert skyfire_hits == []


def test_spending_cap_is_not_bypassed_through_skyfire(monkeypatch):
    set_both_keys(monkeypatch)
    signed = install_signing(monkeypatch)
    skyfire_hits = []

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            skyfire_hits.append(request)
            return httpx.Response(200, json={"token": "jwt"})
        return invoice_response(amount="300000")

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.30"))

    assert result["error"] == "amount_exceeds_cap"
    assert signed == []
    assert skyfire_hits == []


def test_free_kya_token_is_tried_before_signing_anything(monkeypatch):
    set_both_keys(monkeypatch)
    signed = install_signing(monkeypatch)

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(200, json={"token": "jwt-kya"})
        return httpx.Response(200, json={"btc": 100000})

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.001", skyfire_token_type="kya"))

    assert result["_rdx_payment"] == {"protocol": "skyfire", "token_type": "kya"}
    assert signed == []


def test_rejected_kya_token_falls_through_to_the_wallet(monkeypatch):
    set_both_keys(monkeypatch)
    signed = install_signing(monkeypatch)

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(200, json={"token": "jwt-kya"})
        if request.headers.get("PAYMENT-SIGNATURE"):
            return settled()
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01", skyfire_token_type="kya"))

    assert result["_rdx_payment"]["protocol"] == "x402"
    assert len(signed) == 1


def test_payment_status_reports_the_rail_order(monkeypatch):
    assert payment.payment_status()["primary_rail"] is None
    monkeypatch.setenv("SKYFIRE_API_KEY", "sk")
    status = payment.payment_status()
    assert (status["primary_rail"], status["fallback_rail"]) == ("skyfire", None)
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "33" * 32)
    status = payment.payment_status()
    assert (status["primary_rail"], status["fallback_rail"]) == ("x402", "skyfire")


# --------------------------------------------------------------------------
# Guards, passthrough and errors
# --------------------------------------------------------------------------


def test_foreign_hosts_are_never_called_or_paid(monkeypatch):
    hits = []
    install(monkeypatch, lambda request: hits.append(request) or httpx.Response(200, json={}))

    for url in (
        "https://evil.example.com/v1/x",
        "https://rdxdata.xyz.evil.com/v1/x",
        "http://pulse.rdxdata.xyz/v1/x",
    ):
        assert run(payment.call_rdx_endpoint(url))["error"] == "host_not_allowed"
    assert hits == []


def test_custom_hosts_can_be_enabled_for_self_hosting(monkeypatch):
    monkeypatch.setenv("RDX_ALLOW_CUSTOM_HOSTS", "1")
    install(monkeypatch, lambda request: httpx.Response(200, json={"ok": 1}))
    assert run(payment.call_rdx_endpoint("http://localhost:8000/health"))["ok"] == 1


def test_free_endpoint_passes_through_without_payment(monkeypatch):
    install(monkeypatch, lambda request: httpx.Response(200, json={"free": True}))
    result = run(payment.call_rdx_endpoint(URL))

    assert result == {"free": True, "_rdx_payment": {"protocol": "none"}}


def test_list_json_and_plain_text_responses_are_wrapped(monkeypatch):
    install(monkeypatch, lambda request: httpx.Response(200, json=[1, 2, 3]))
    assert run(payment.call_rdx_endpoint(URL))["data"] == [1, 2, 3]

    install(monkeypatch, lambda request: httpx.Response(200, text="# Title"))
    assert run(payment.call_rdx_endpoint(URL))["text"] == "# Title"


def test_server_errors_are_reported_and_never_paid(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    install(monkeypatch, lambda request: httpx.Response(500, json={"detail": "boom"}))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "http_error"
    assert result["status_code"] == 500
    assert result["detail"] == {"detail": "boom"}
    assert signed == []



def test_timeout_is_reported(monkeypatch):
    def handler(request):
        raise httpx.ConnectTimeout("slow", request=request)

    install(monkeypatch, handler)
    assert run(payment.call_rdx_endpoint(URL))["error"] == "timeout"


def test_unsupported_method_is_rejected():
    assert run(payment.call_rdx_endpoint(URL, method="DELETE"))["error"] == "unsupported_method"


def test_payment_status_never_reveals_secrets(monkeypatch):
    monkeypatch.setenv("SKYFIRE_API_KEY", "sk-secret")
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "33" * 32)
    status = payment.payment_status()

    assert status["skyfire_configured"] is True
    assert status["x402_base_usdc_configured"] is True
    assert "sk-secret" not in json.dumps(status)
    assert "33" * 32 not in json.dumps(status)



# --------------------------------------------------------------------------
# Offline signing of the EIP-3009 authorization
# --------------------------------------------------------------------------


def make_invoice(**overrides):
    requirement = {
        "scheme": "exact",
        "network": "eip155:8453",
        "amount": "10000",
        "asset": payment.BASE_USDC_ADDRESS,
        "payTo": PAY_TO,
        "maxTimeoutSeconds": 300,
        "extra": {"name": "USD Coin", "version": "2"},
    }
    requirement.update(overrides)
    return payment._invoice_from_requirement(requirement, {"x402Version": 2, "accepts": [requirement]})


def test_signature_recovers_to_the_wallet_and_binds_the_invoice():
    pytest.importorskip("eth_account")
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from eth_utils import to_checksum_address

    now, nonce = 1_700_000_000, b"\x07" * 32
    signature, authorization, payer = payment._sign_authorization(
        KEY, make_invoice(), now=now, nonce=nonce
    )
    wallet = Account.from_key(KEY).address

    assert payer == wallet
    assert signature.startswith("0x") and len(signature) == 132
    assert authorization == {
        "from": wallet,
        "to": to_checksum_address(PAY_TO),
        "value": "10000",
        "validAfter": str(now - 600),
        "validBefore": str(now + 300),
        "nonce": "0x" + "07" * 32,
    }

    def signable(chain_id):
        return encode_typed_data(
            domain_data={
                "name": "USD Coin",
                "version": "2",
                "chainId": chain_id,
                "verifyingContract": payment.BASE_USDC_ADDRESS,
            },
            message_types=payment._EIP3009_TYPES,
            message_data={
                "from": wallet,
                "to": to_checksum_address(PAY_TO),
                "value": 10000,
                "validAfter": now - 600,
                "validBefore": now + 300,
                "nonce": nonce,
            },
        )

    assert Account.recover_message(signable(8453), signature=signature) == wallet
    # The signature is bound to Base: the same message on another chain recovers someone else.
    assert Account.recover_message(signable(1), signature=signature) != wallet


def test_each_signature_uses_a_fresh_random_nonce():
    pytest.importorskip("eth_account")
    first = payment._sign_authorization(KEY, make_invoice())[1]["nonce"]
    second = payment._sign_authorization(KEY, make_invoice())[1]["nonce"]
    assert first != second
    assert len(first) == 66


def test_invalid_private_key_is_reported_without_echoing_it():
    pytest.importorskip("eth_account")
    with pytest.raises(payment.PaymentError) as caught:
        payment._sign_authorization("not-a-key", make_invoice())
    assert caught.value.code == "invalid_private_key"
    assert "not-a-key" not in caught.value.message


def test_missing_eth_account_is_reported(monkeypatch):
    monkeypatch.setitem(sys.modules, "eth_account", None)
    with pytest.raises(payment.PaymentError) as caught:
        payment._sign_authorization(KEY, make_invoice())
    assert caught.value.code == "eth_account_not_installed"


def test_payment_header_wraps_the_signature_for_x402_v2(monkeypatch):
    install_signing(monkeypatch)
    invoice = make_invoice()
    name, value, payer = payment._build_payment_header(KEY, invoice)

    assert (name, payer) == ("PAYMENT-SIGNATURE", PAYER)
    document = decode(value)
    assert document["x402Version"] == 2
    assert document["accepted"] == invoice.requirement
    assert document["payload"]["signature"] == SIG
    assert "resource" not in document  # only echoed when the seller sent one


def test_http_client_timeout_is_25_seconds():
    assert payment.REQUEST_TIMEOUT_SECONDS == 25.0
    assert payment._make_client().timeout == httpx.Timeout(25.0)


def _read_timeouts_seen(monkeypatch, handler_extra=None):
    """Run one x402 call and return {request kind: read timeout} as the HTTP layer saw it."""
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)
    seen = {}

    def handler(request):
        paid = bool(request.headers.get("PAYMENT-SIGNATURE"))
        seen["paid" if paid else "quote"] = request.extensions["timeout"]["read"]
        return settled() if paid else invoice_response()

    install(monkeypatch, handler)
    assert run(payment.call_rdx_endpoint(URL))["ok"] is True
    return seen


def test_paid_request_waits_longer_than_the_price_quote(monkeypatch):
    """Slow upstreams (wallet intelligence) answer after 25 s; the payment must not be abandoned."""
    monkeypatch.delenv(payment.PAID_TIMEOUT_ENV, raising=False)
    seen = _read_timeouts_seen(monkeypatch)
    assert seen["quote"] == payment.REQUEST_TIMEOUT_SECONDS == 25.0
    assert seen["paid"] == payment.PAID_REQUEST_TIMEOUT_SECONDS == 55.0


def test_paid_timeout_can_be_overridden_by_environment(monkeypatch):
    monkeypatch.setenv(payment.PAID_TIMEOUT_ENV, "80")
    seen = _read_timeouts_seen(monkeypatch)
    assert seen["quote"] == 25.0
    assert seen["paid"] == 80.0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", 55.0),
        ("abc", 55.0),
        ("nan", 55.0),
        ("inf", 55.0),
        ("1", 10.0),
        ("-5", 10.0),
        ("30", 30.0),
        ("9999", 120.0),
    ],
)
def test_paid_timeout_is_clamped(monkeypatch, raw, expected):
    monkeypatch.setenv(payment.PAID_TIMEOUT_ENV, raw)
    assert payment._paid_timeout_seconds() == expected


def test_skyfire_request_also_gets_the_paid_timeout(monkeypatch):
    monkeypatch.setenv("SKYFIRE_API_KEY", "sk-test")
    monkeypatch.delenv(payment.PAID_TIMEOUT_ENV, raising=False)
    seen = {}

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(200, json={"token": "jwt-abc"})
        seen["read"] = request.extensions["timeout"]["read"]
        return httpx.Response(200, json={"btc": 1})

    install(monkeypatch, handler)
    assert run(payment.call_rdx_endpoint(URL, price_usdc="0.001"))["btc"] == 1
    assert seen["read"] == 55.0


# --------------------------------------------------------------------------
# 2.4.0: API key rail, and the hardening asked by the x402-conformance report (2026-12-15)
# --------------------------------------------------------------------------

API_KEY = "rdx_live_test-key-0123456789"


def test_api_key_is_tried_first_and_nothing_is_signed(monkeypatch):
    monkeypatch.setenv("RDX_API_KEY", API_KEY)
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    seen = []

    def handler(request):
        seen.append(dict(request.headers))
        return httpx.Response(200, json={"ok": True}, headers={"X-Payment-Gateway": "api-key", "X-Credit-Remaining-USDC": "4.95"})

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL))
    assert result["ok"] is True and signed == [] and len(seen) == 1
    assert seen[0]["x-api-key"] == API_KEY
    assert result["_rdx_payment"] == {"protocol": "api_key", "gateway": "api-key", "credit_remaining_usdc": "4.95"}
    assert payment.payment_status()["primary_rail"] == "api_key"
    assert payment.payment_status()["fallback_rail"] == "x402"


def test_service_without_key_support_reuses_its_402_for_x402(monkeypatch):
    monkeypatch.setenv("RDX_API_KEY", API_KEY)
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)
    seen = []

    def handler(request):
        seen.append(request)
        return settled() if request.headers.get("PAYMENT-SIGNATURE") else invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL))
    assert result["ok"] is True and result["_rdx_payment"]["protocol"] == "x402"
    assert len(seen) == 2  # the keyed request's 402 is the challenge: no third, unpaid request
    assert "x-api-key" not in seen[1].headers  # the paid retry carries the payment only


def test_key_without_credit_falls_back_to_x402(monkeypatch):
    monkeypatch.setenv("RDX_API_KEY", API_KEY)
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)

    def handler(request):
        if request.headers.get("x-api-key"):
            return httpx.Response(402, json={"status": "error", "error": {"code": "insufficient_credit"}})
        return settled() if request.headers.get("PAYMENT-SIGNATURE") else invoice_response()

    install(monkeypatch, handler)
    assert run(payment.call_rdx_endpoint(URL))["_rdx_payment"]["protocol"] == "x402"


def test_rejected_key_with_no_other_rail_explains(monkeypatch):
    monkeypatch.setenv("RDX_API_KEY", API_KEY)
    install(monkeypatch, lambda request: httpx.Response(401, json={"status": "error", "error": {"code": "invalid_api_key"}}))
    result = run(payment.call_rdx_endpoint(URL))
    assert result["error"] == "api_key_rejected" and API_KEY not in json.dumps(result)


def test_key_errors_from_the_route_are_returned_not_paid_around(monkeypatch):
    monkeypatch.setenv("RDX_API_KEY", API_KEY)
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    install(monkeypatch, lambda request: httpx.Response(503, json={"error": "feed_not_ready"}))
    result = run(payment.call_rdx_endpoint(URL))
    assert result["error"] == "http_error" and result["status_code"] == 503 and signed == []


def test_key_is_never_sent_to_a_custom_host(monkeypatch):
    monkeypatch.setenv("RDX_API_KEY", API_KEY)
    monkeypatch.setenv("RDX_ALLOW_CUSTOM_HOSTS", "1")
    seen = []
    install(monkeypatch, lambda request: seen.append(request) or httpx.Response(200, json={"ok": True}))
    run(payment.call_rdx_endpoint("https://example.test/v1/x"))
    assert seen and "x-api-key" not in seen[0].headers


def test_offer_for_another_resource_is_refused(monkeypatch):
    """K7: an offer whose resource.url names another path is not signed."""
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    other = {"url": "https://pulse.rdxdata.xyz/v1/other", "mimeType": "application/json"}
    install(monkeypatch, lambda request: invoice_response(resource=other))
    assert run(payment.call_rdx_endpoint(URL))["error"] == "resource_mismatch"
    attacker = {"url": "https://evil.example/v1/pulse/market"}
    install(monkeypatch, lambda request: invoice_response(resource=attacker))
    assert run(payment.call_rdx_endpoint(URL))["error"] == "resource_mismatch"
    assert signed == []


def test_resource_on_a_sibling_rdx_host_and_with_a_query_is_accepted(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    install_signing(monkeypatch)
    sibling = {"url": "https://depin.rdxdata.xyz/v1/pulse/market"}  # compute.* is served by depin.*
    install(monkeypatch, lambda request: settled() if request.headers.get("PAYMENT-SIGNATURE") else invoice_response(resource=sibling))
    assert run(payment.call_rdx_endpoint(URL, params={"a": "1"}))["ok"] is True


def test_200_carrying_a_payment_request_is_an_error(monkeypatch):
    """K8: a misconfigured paywall that answers 200 with a PaymentRequired object is not handed over as data."""
    body = {"x402Version": 2, "accepts": [{"scheme": "exact", "amount": "10000"}]}
    install(monkeypatch, lambda request: httpx.Response(200, json=body, headers={"Payment-Required": b64(body)}))
    assert run(payment.call_rdx_endpoint(URL))["error"] == "unexpected_paywall"


def test_cheapest_payable_offer_is_taken(monkeypatch):
    """K9b: a dearer tier listed first no longer makes a payable call fail."""
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    offers = {"x402Version": 2, "accepts": [
        {"scheme": "exact", "network": "eip155:8453", "amount": "300000", "asset": payment.BASE_USDC_ADDRESS, "payTo": PAY_TO},
        {"scheme": "exact", "network": "eip155:8453", "amount": "10000", "asset": payment.BASE_USDC_ADDRESS, "payTo": PAY_TO},
    ]}
    install(monkeypatch, lambda request: settled() if request.headers.get("PAYMENT-SIGNATURE")
            else httpx.Response(402, headers={"Payment-Required": b64(offers)}, json={}))
    assert run(payment.call_rdx_endpoint(URL))["ok"] is True
    assert [invoice.amount_atomic for invoice in signed] == [10000]


def test_unknown_outcome_survives_a_restart(monkeypatch, tmp_path):
    """The authorization of a timed-out paid call is re-sent after a restart instead of a new one being signed."""
    monkeypatch.setenv("BUYER_PRIVATE_KEY", KEY)
    signed = install_signing(monkeypatch)
    calls = {"n": 0}

    def handler(request):
        if not request.headers.get("PAYMENT-SIGNATURE"):
            return invoice_response(max_timeout=300)
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return settled()

    install(monkeypatch, handler)
    assert run(payment.call_rdx_endpoint(URL))["error"] == "timeout"
    stored = json.loads((tmp_path / payment.STATE_FILE).read_text())
    assert len(stored["pending"]) == 1
    assert oct((tmp_path / payment.STATE_FILE).stat().st_mode & 0o777) == "0o600"

    payment._pending_payments.clear()  # "restart": memory is gone, the file is not
    monkeypatch.setattr(payment, "_state_loaded", False)
    result = run(payment.call_rdx_endpoint(URL))
    assert result["ok"] is True and result["_rdx_payment"]["resent_authorization"] is True
    assert len(signed) == 1  # still only one authorization ever signed
    assert json.loads((tmp_path / payment.STATE_FILE).read_text())["pending"] == {}


def test_damaged_state_file_is_ignored(monkeypatch, tmp_path):
    (tmp_path / payment.STATE_FILE).write_text("{not json")
    monkeypatch.setattr(payment, "_state_loaded", False)
    assert payment._get_pending_payment("x") is None


def test_state_can_be_kept_in_memory_only(monkeypatch, tmp_path):
    monkeypatch.setenv("RDX_PERSIST_PAYMENTS", "0")
    payment._block("fp")
    assert not (tmp_path / payment.STATE_FILE).exists() and payment._is_blocked("fp")


def test_oversized_answer_is_not_handed_over(monkeypatch):
    monkeypatch.setenv("RDX_MAX_RESPONSE_BYTES", "10000")
    install(monkeypatch, lambda request: httpx.Response(200, json={"rows": ["x" * 100] * 500}))
    result = run(payment.call_rdx_endpoint(URL))
    assert result["error"] == "response_too_large" and len(result["preview"]) <= 500
