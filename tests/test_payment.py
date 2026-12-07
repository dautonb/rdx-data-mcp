"""Offline tests for the dual-protocol payment handler (no network, no chain)."""

import asyncio
import base64
import json
import sys
import types
from decimal import Decimal

import httpx
import pytest

from rdx_data_mcp import payment

URL = "https://pulse.rdxdata.xyz/v1/pulse/market"
PAY_TO = "0x" + "ab" * 20
TX = "0x" + "11" * 32
ENV_VARS = (
    "SKYFIRE_API_KEY",
    "BUYER_PRIVATE_KEY",
    "BASE_RPC_URL",
    "RDX_MAX_PAYMENT_USDC",
    "RDX_SKYFIRE_TOKEN_TYPE",
    "RDX_SKYFIRE_SERVICE_IDS",
    "RDX_ALLOW_CUSTOM_HOSTS",
    "SKYFIRE_API_BASE",
)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    payment._pending_receipts.clear()

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(payment, "_sleep", no_sleep)


def install(monkeypatch, handler):
    monkeypatch.setattr(
        payment,
        "_make_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5),
    )


def invoice_response(
    amount="10000", network="base", asset=payment.BASE_USDC_ADDRESS, pay_to=PAY_TO, as_header=True
):
    body = {
        "x402Version": 2,
        "accepts": [
            {"scheme": "exact", "network": network, "amount": amount, "asset": asset, "payTo": pay_to}
        ],
    }
    if as_header:
        encoded = base64.b64encode(json.dumps(body).encode()).decode()
        return httpx.Response(402, headers={"Payment-Required": encoded}, json={})
    return httpx.Response(402, json=body)


def install_transfer(monkeypatch, tx_hash=TX):
    calls = []

    async def fake_transfer(private_key, invoice):
        calls.append(invoice)
        return tx_hash

    monkeypatch.setattr(payment, "_send_usdc_transfer", fake_transfer)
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
    assert "BUYER_PRIVATE_KEY" in result["how_to_pay"]["option_1_base_usdc_wallet"]["env"]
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


def test_decimal_amount_string_is_treated_as_usdc(monkeypatch):
    install(monkeypatch, lambda request: invoice_response(amount="0.01"))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["invoice"]["amount_usdc"] == "0.01"


def test_pays_on_base_and_retries_with_receipt(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "22" * 32)
    transfers = install_transfer(monkeypatch)
    seen = []

    def handler(request):
        seen.append((str(request.url), request.headers.get("X-402-Payment-Receipt")))
        if request.headers.get("X-402-Payment-Receipt") == TX:
            return httpx.Response(200, json={"ok": True})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, params={"url": "https://example.com", "skip": None}))

    assert result["ok"] is True
    assert result["_rdx_payment"] == {
        "protocol": "x402",
        "tx_hash": TX,
        "amount_usdc": "0.01",
        "network": "base",
    }
    assert len(transfers) == 1
    assert transfers[0].amount_atomic == 10000
    assert transfers[0].pay_to == PAY_TO
    assert seen[0][0] == seen[1][0]  # identical request retried (same URL and params)
    assert "skip" not in seen[0][0]
    assert seen[1][1] == TX


def test_post_body_is_resent_unchanged_after_payment(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "22" * 32)
    install_transfer(monkeypatch)
    bodies = []

    def handler(request):
        bodies.append(json.loads(request.content))
        if request.headers.get("X-402-Payment-Receipt"):
            return httpx.Response(200, json={"kelly": 0.2})
        return invoice_response()

    install(monkeypatch, handler)
    body = {"calc_type": "kelly_criterion", "params": {"p": 0.6, "b": 1}}
    result = run(
        payment.call_rdx_endpoint(
            "https://sandbox.rdxdata.xyz/v1/sandbox/quant", method="POST", json_body=body
        )
    )

    assert result["kelly"] == 0.2
    assert bodies == [body, body]


def test_amount_above_cap_is_refused_and_nothing_is_paid(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "22" * 32)
    transfers = install_transfer(monkeypatch)
    install(monkeypatch, lambda request: invoice_response(amount="300000"))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "amount_exceeds_cap"
    assert transfers == []


def test_cap_can_be_raised_with_env(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "22" * 32)
    monkeypatch.setenv("RDX_MAX_PAYMENT_USDC", "1")
    transfers = install_transfer(monkeypatch)

    def handler(request):
        if request.headers.get("X-402-Payment-Receipt"):
            return httpx.Response(200, json={"ok": True})
        return invoice_response(amount="300000")

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL))

    assert result["ok"] is True
    assert len(transfers) == 1


def test_testnet_invoice_is_refused(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "22" * 32)
    transfers = install_transfer(monkeypatch)
    install(monkeypatch, lambda request: invoice_response(network="base-sepolia"))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "unsupported_network"
    assert transfers == []


def test_non_usdc_asset_is_refused(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "22" * 32)
    transfers = install_transfer(monkeypatch)
    install(monkeypatch, lambda request: invoice_response(asset="0x" + "99" * 20))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "unsupported_asset"
    assert transfers == []


def test_unreadable_invoice_with_wallet_is_an_error(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "22" * 32)
    transfers = install_transfer(monkeypatch)
    install(monkeypatch, lambda request: httpx.Response(402, text="pay me"))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "invoice_unreadable"
    assert transfers == []


def test_receipt_not_accepted_never_pays_twice(monkeypatch):
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "22" * 32)
    transfers = install_transfer(monkeypatch)
    state = {"accept": False}

    def handler(request):
        if state["accept"] and request.headers.get("X-402-Payment-Receipt") == TX:
            return httpx.Response(200, json={"ok": True})
        return invoice_response()

    install(monkeypatch, handler)

    first = run(payment.call_rdx_endpoint(URL))
    assert first["error"] == "payment_sent_but_not_accepted"
    assert first["tx_hash"] == TX
    assert first["explorer_url"] == f"https://basescan.org/tx/{TX}"
    assert len(transfers) == 1

    still_pending = run(payment.call_rdx_endpoint(URL))
    assert still_pending["error"] == "payment_sent_but_not_accepted"
    assert len(transfers) == 1  # no second payment

    state["accept"] = True
    resumed = run(payment.call_rdx_endpoint(URL))
    assert resumed["ok"] is True
    assert resumed["_rdx_payment"]["reused_receipt"] is True
    assert len(transfers) == 1
    assert payment._pending_receipts == {}


# --------------------------------------------------------------------------
# Rail priority: x402 first, Skyfire second
# --------------------------------------------------------------------------


def set_both_keys(monkeypatch):
    monkeypatch.setenv("SKYFIRE_API_KEY", "sk-test")
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "22" * 32)


def install_failing_transfer(monkeypatch, code):
    calls = []

    async def fake_transfer(private_key, invoice):
        calls.append(invoice)
        raise payment.PaymentError(code, f"simulated {code}")

    monkeypatch.setattr(payment, "_send_usdc_transfer", fake_transfer)
    return calls


def test_x402_is_used_first_when_both_rails_are_configured(monkeypatch):
    set_both_keys(monkeypatch)
    transfers = install_transfer(monkeypatch)
    skyfire_hits = []

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            skyfire_hits.append(request)
            return httpx.Response(200, json={"token": "jwt"})
        if request.headers.get("X-402-Payment-Receipt") == TX:
            return httpx.Response(200, json={"ok": True})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["_rdx_payment"]["protocol"] == "x402"
    assert len(transfers) == 1
    assert skyfire_hits == []


def test_skyfire_is_the_fallback_when_the_wallet_cannot_pay(monkeypatch):
    set_both_keys(monkeypatch)
    transfers = install_failing_transfer(monkeypatch, "insufficient_usdc_balance")
    seen = {}

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(200, json={"token": "jwt-fallback"})
        seen["kyapay"] = request.headers.get("kyapay-token")
        if seen["kyapay"]:
            return httpx.Response(200, json={"ok": True})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["ok"] is True
    assert result["_rdx_payment"]["protocol"] == "skyfire"
    assert seen["kyapay"] == "jwt-fallback"
    assert len(transfers) == 1  # attempted once and failed before anything was sent


def test_unsupported_invoice_falls_back_to_skyfire(monkeypatch):
    set_both_keys(monkeypatch)
    transfers = install_transfer(monkeypatch)

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(200, json={"token": "jwt"})
        if request.headers.get("kyapay-token"):
            return httpx.Response(200, json={"ok": True})
        return invoice_response(network="base-sepolia")

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["_rdx_payment"]["protocol"] == "skyfire"
    assert transfers == []


def test_both_rails_failing_reports_the_x402_error_with_the_skyfire_note(monkeypatch):
    set_both_keys(monkeypatch)
    install_failing_transfer(monkeypatch, "insufficient_eth_for_gas")

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(401, json={"message": "bad key"})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["error"] == "insufficient_eth_for_gas"
    assert "skyfire_token_error" in result["skyfire_fallback"]


def test_no_skyfire_fallback_after_a_payment_was_sent(monkeypatch):
    set_both_keys(monkeypatch)
    transfers = install_transfer(monkeypatch)
    skyfire_hits = []

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            skyfire_hits.append(request)
            return httpx.Response(200, json={"token": "jwt"})
        return invoice_response()  # the seller never accepts the receipt

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["error"] == "payment_sent_but_not_accepted"
    assert len(transfers) == 1
    assert skyfire_hits == []


def test_no_skyfire_fallback_when_a_send_may_have_been_broadcast(monkeypatch):
    set_both_keys(monkeypatch)
    install_failing_transfer(monkeypatch, "transaction_failed")
    skyfire_hits = []

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            skyfire_hits.append(request)
            return httpx.Response(200, json={"token": "jwt"})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01"))

    assert result["error"] == "transaction_failed"
    assert skyfire_hits == []


def test_spending_cap_is_not_bypassed_through_skyfire(monkeypatch):
    set_both_keys(monkeypatch)
    transfers = install_transfer(monkeypatch)
    skyfire_hits = []

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            skyfire_hits.append(request)
            return httpx.Response(200, json={"token": "jwt"})
        return invoice_response(amount="300000")

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.30"))

    assert result["error"] == "amount_exceeds_cap"
    assert transfers == []
    assert skyfire_hits == []


def test_free_kya_token_is_tried_before_spending_on_chain(monkeypatch):
    set_both_keys(monkeypatch)
    transfers = install_transfer(monkeypatch)

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(200, json={"token": "jwt-kya"})
        return httpx.Response(200, json={"btc": 100000})

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.001", skyfire_token_type="kya"))

    assert result["_rdx_payment"] == {"protocol": "skyfire", "token_type": "kya"}
    assert transfers == []


def test_rejected_kya_token_falls_through_to_the_wallet(monkeypatch):
    set_both_keys(monkeypatch)
    transfers = install_transfer(monkeypatch)

    def handler(request):
        if request.url.host == "api.skyfire.xyz":
            return httpx.Response(200, json={"token": "jwt-kya"})
        if request.headers.get("X-402-Payment-Receipt") == TX:
            return httpx.Response(200, json={"ok": True})
        return invoice_response()

    install(monkeypatch, handler)
    result = run(payment.call_rdx_endpoint(URL, price_usdc="0.01", skyfire_token_type="kya"))

    assert result["_rdx_payment"]["protocol"] == "x402"
    assert len(transfers) == 1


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
    monkeypatch.setenv("BUYER_PRIVATE_KEY", "0x" + "22" * 32)
    transfers = install_transfer(monkeypatch)
    install(monkeypatch, lambda request: httpx.Response(500, json={"detail": "boom"}))
    result = run(payment.call_rdx_endpoint(URL))

    assert result["error"] == "http_error"
    assert result["status_code"] == 500
    assert result["detail"] == {"detail": "boom"}
    assert transfers == []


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
# On-chain transfer, against a fake of the small web3 surface we use
# --------------------------------------------------------------------------


def install_fake_web3(monkeypatch, *, usdc_balance=5_000_000, eth_balance=10**17, chain=8453):
    sent = {}

    class Call:
        def __init__(self, value=None):
            self.value = value

        def call(self):
            return self.value

        def build_transaction(self, tx):
            sent["tx_request"] = tx
            return {**tx, "gas": 60_000}

    class Functions:
        def balanceOf(self, owner):
            return Call(usdc_balance)

        def transfer(self, to, value):
            sent["transfer"] = (to, value)
            return Call()

    class Contract:
        functions = Functions()

    class Signed:
        raw_transaction = b"\x01\x02"

    class Account:
        address = "0x" + "11" * 20

        def sign_transaction(self, tx):
            sent["signed"] = tx
            return Signed()

    class Eth:
        chain_id = chain
        gas_price = 1_000_000
        max_priority_fee = 1_000
        account = types.SimpleNamespace(from_key=lambda key: Account())

        def contract(self, address, abi):
            sent["usdc_contract"] = address
            return Contract()

        def get_block(self, tag):
            return {"baseFeePerGas": 1_000}

        def get_transaction_count(self, address, tag):
            return 7

        def get_balance(self, address):
            return eth_balance

        def send_raw_transaction(self, raw):
            sent["raw"] = raw
            return bytes.fromhex("ab" * 32)  # .hex() has no 0x prefix, like hexbytes 1.x

    class Web3:
        class HTTPProvider:
            def __init__(self, url, request_kwargs=None):
                self.url = url

        def __init__(self, provider):
            self.eth = Eth()

        @staticmethod
        def to_checksum_address(address):
            return address

    module = types.ModuleType("web3")
    module.Web3 = Web3
    monkeypatch.setitem(sys.modules, "web3", module)
    return sent


def test_transfer_builds_signs_and_normalizes_hash(monkeypatch):
    sent = install_fake_web3(monkeypatch)
    tx_hash = payment._send_usdc_transfer_sync("ab" * 32, PAY_TO, 10000)

    assert tx_hash == "0x" + "ab" * 32
    assert sent["transfer"] == (PAY_TO, 10000)
    assert sent["usdc_contract"] == payment.BASE_USDC_ADDRESS
    assert sent["tx_request"]["chainId"] == 8453
    assert sent["tx_request"]["nonce"] == 7
    assert sent["signed"]["gas"] == 72_000  # 60,000 estimate plus 20% buffer
    assert sent["raw"] == b"\x01\x02"


def test_transfer_refuses_when_usdc_balance_is_too_low(monkeypatch):
    install_fake_web3(monkeypatch, usdc_balance=5_000)
    with pytest.raises(payment.PaymentError) as caught:
        payment._send_usdc_transfer_sync("ab" * 32, PAY_TO, 10000)
    assert caught.value.code == "insufficient_usdc_balance"


def test_transfer_refuses_when_eth_for_gas_is_missing(monkeypatch):
    install_fake_web3(monkeypatch, eth_balance=0)
    with pytest.raises(payment.PaymentError) as caught:
        payment._send_usdc_transfer_sync("ab" * 32, PAY_TO, 10000)
    assert caught.value.code == "insufficient_eth_for_gas"


def test_transfer_refuses_a_non_base_rpc(monkeypatch):
    install_fake_web3(monkeypatch, chain=1)
    with pytest.raises(payment.PaymentError) as caught:
        payment._send_usdc_transfer_sync("ab" * 32, PAY_TO, 10000)
    assert caught.value.code == "rpc_unavailable"


def test_transfer_reports_missing_web3(monkeypatch):
    monkeypatch.setitem(sys.modules, "web3", None)
    with pytest.raises(payment.PaymentError) as caught:
        payment._send_usdc_transfer_sync("ab" * 32, PAY_TO, 10000)
    assert caught.value.code == "web3_not_installed"


def test_http_client_timeout_is_25_seconds():
    assert payment.REQUEST_TIMEOUT_SECONDS == 25.0
    assert payment._make_client().timeout == httpx.Timeout(25.0)
