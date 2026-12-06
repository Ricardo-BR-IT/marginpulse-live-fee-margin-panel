# test_handler.py
import json
import hashlib
import builtins
import types
import pytest

from handler import execute_action, handle_webhook

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


class DummyResponse:
    def __init__(self, status_code=200, json_data=None):
        self.status_code = status_code
        self._json = json_data or {}

    def json(self):
        return self._json


class DummyHTTPX:
    """Simple stub mimicking the subset of httpx used in handler."""

    def __init__(self):
        self.last_get = None
        self.last_post = None

    def get(self, url, headers=None, timeout=None):
        self.last_get = {"url": url, "headers": headers, "timeout": timeout}
        # Return a response that does NOT override static fees
        return DummyResponse()

    def post(self, url, json=None, headers=None, timeout=None):
        self.last_post = {"url": url, "json": json, "headers": headers, "timeout": timeout}
        return DummyResponse()


@pytest.fixture(autouse=True)
def patch_httpx(monkeypatch):
    """Patch handler.httpx with a dummy that never performs network I/O."""
    dummy = DummyHTTPX()
    monkeypatch.setattr("handler.httpx", dummy, raising=False)
    return dummy


# --------------------------------------------------------------------------- #
# Test cases
# --------------------------------------------------------------------------- #


def test_fetch_platform_fees_default_sample():
    payload = {
        "platform": "Shopee",
        "sku_price": 149.99,
        "is_premium_seller": True,
    }
    tenant_ctx = {}
    result = execute_action("fetch_platform_fees", payload, tenant_ctx)

    # Expected calculations
    expected_rate = 0.095  # 0.10 - 0.005
    expected_amount = round(149.99 * expected_rate, 2)  # 14.25

    assert result["platform"] == "Shopee"
    assert isinstance(result["fee_rate"], float)
    assert isinstance(result["fee_amount"], float)
    assert result["fee_rate"] == pytest.approx(expected_rate)
    assert result["fee_amount"] == pytest.approx(expected_amount)
    assert result["currency"] == "BRL"


def test_compute_net_margin_edge_cases():
    # sku_price zero, high shipping, non‑premium seller
    payload = {
        "platform": "Amazon",
        "sku_price": 0,
        "shipping_cost": 25.75,
        "discount_rate": 0.0,
        "is_premium_seller": False,
        "currency": "BRL",
    }
    tenant_ctx = {}
    result = execute_action("compute_net_margin", payload, tenant_ctx)

    # With zero price, fee amount is zero, net = -shipping_cost
    assert result["sku_price"] == 0.0
    assert result["shipping_cost"] == 25.75
    assert result["platform_fee"] == 0.0
    assert result["net_margin"] == pytest.approx(-25.75)
    assert result["net_margin_pct"] == 0.0  # division‑by‑zero guard


def test_generate_margin_report_and_httpx_post(patch_httpx):
    payload = {
        "platform": "Mercado Livre",
        "sku_price": 200.0,
        "shipping_cost": 15.0,
        "discount_rate": 0.10,
        "is_premium_seller": False,
        "currency": "BRL",
    }
    tenant_ctx = {"tenant_id": "tenant-123", "access_token": "secret-token"}
    report = execute_action("generate_margin_report", payload, tenant_ctx)

    # Core fields
    assert "generated_at" in report
    assert report["tenant_id"] == "tenant-123"
    assert isinstance(report["payload_hash"], str)

    # Verify hash matches payload content
    expected_hash = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    assert report["payload_hash"] == expected_hash

    # Verify that a POST was attempted via the patched httpx
    post_info = patch_httpx.last_post
    assert post_info is not None
    assert post_info["url"] == "https://chrome-extension-sync.example.com/report"
    assert post_info["headers"]["Authorization"] == "Bearer secret-token"
    # The posted JSON should contain the same report dict
    assert post_info["json"] == report


def test_handle_webhook_successful_compute():
    payload = {
        "platform": "eBay",
        "sku_price": 120.0,
        "shipping_cost": 10.0,
        "discount_rate": 0.05,
        "is_premium_seller": True,
        "currency": "BRL",
    }
    tenant_ctx = {}
    response = handle_webhook("order.created", payload, tenant_ctx)

    assert response["handled"] is True
    assert response["action"] == "compute_net_margin"
    assert "result" in response
    result = response["result"]
    # Basic sanity checks on the result structure
    assert result["sku_price"] == 120.0
    assert result["platform_fee"] >= 0.0
    assert result["net_margin"] <= result["sku_price"]


def test_invalid_inputs_and_unknown_events():
    # Non‑dict payload for execute_action
    with pytest.raises(ValueError, match="payload must be a dict"):
        execute_action("fetch_platform_fees", ["not", "a", "dict"], {})

    # Missing platform key
    with pytest.raises(ValueError, match="platform is required"):
        execute_action("fetch_platform_fees", {"sku_price": 10}, {})

    # Unknown webhook event
    resp = handle_webhook("unknown.event", {}, {})
    assert resp["handled"] is False
    assert resp.get("note") == "event type not recognized"