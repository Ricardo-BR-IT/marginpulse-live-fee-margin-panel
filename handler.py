"""
handler.py – Core logic for MarginPulse Live Fee & Margin Panel
"""

from __future__ import annotations

import datetime
import decimal
import hashlib
import hmac
import json
import math
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple, Union

try:
    import httpx  # optional, used only when an access token is present
except Exception:  # pragma: no cover
    httpx = None  # type: ignore

Decimal = decimal.Decimal
_TENANT_CTX = Dict[str, Any]

# --------------------------------------------------------------------------- #
# Helper utilities
# --------------------------------------------------------------------------- #


def _to_decimal(value: Union[int, float, str, Decimal]) -> Decimal:
    """Coerce a numeric value to Decimal with two‑digit rounding."""
    return Decimal(str(value)).quantize(Decimal("0.01"))


def calculate_mod11(number: str) -> int:
    """
    Compute Mod‑11 checksum for CPF/CNPJ validation.
    Returns the checksum digit (0‑9 or X for 10).
    """
    total = sum(int(d) * w for d, w in zip(reversed(number), range(2, 2 + len(number))))
    remainder = total % 11
    return 0 if remainder < 2 else 11 - remainder


def validate_cpf(cpf: str) -> bool:
    """Validate Brazilian CPF using Mod‑11."""
    digits = re.sub(r"\D", "", cpf)
    if len(digits) != 11 or digits == digits[0] * 11:
        return False
    first = calculate_mod11(digits[:9])
    second = calculate_mod11(digits[:10])
    return digits[-2:] == f"{first}{second}"


def validate_cnpj(cnpj: str) -> bool:
    """Validate Brazilian CNPJ using Mod‑11."""
    digits = re.sub(r"\D", "", cnpj)
    if len(digits) != 14 or digits == digits[0] * 14:
        return False
    weights1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    weights2 = [6] + weights1
    def _calc(digs, w):
        total = sum(int(d) * weight for d, weight in zip(digs, w))
        remainder = total % 11
        return "0" if remainder < 2 else str(11 - remainder)
    first = _calc(digits[:12], weights1)
    second = _calc(digits[:12] + first, weights2)
    return digits[-2:] == first + second


def crc16_ccitt(data: bytes) -> int:
    """
    Compute CRC‑16‑CCITT (0x1021) checksum.
    Used for PIX BRCode validation.
    """
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = (crc << 1) ^ 0x1021 if (crc & 0x8000) else crc << 1
            crc &= 0xFFFF
    return crc


def verify_hmac(payload: dict, secret: str, signature: str) -> bool:
    """
    Verify HMAC‑SHA256 signature of a JSON payload.
    """
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    mac = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, signature)


def _platform_fee_rate(platform: str, is_premium: bool) -> Decimal:
    """
    Return base fee rate for a marketplace.
    Premium sellers receive a 0.5 % discount on the fee.
    """
    base_rates = {
        "Shopee": Decimal("0.10"),
        "Mercado Livre": Decimal("0.12"),
        "Amazon": Decimal("0.15"),
        "eBay": Decimal("0.13"),
    }
    rate = base_rates.get(platform, Decimal("0.11"))
    if is_premium:
        rate -= Decimal("0.005")
    return rate.quantize(Decimal("0.0001"))


def fetch_platform_fees(
    platform: str,
    sku_price: Decimal,
    is_premium: bool,
    tenant_ctx: _TENANT_CTX,
) -> Dict[str, Any]:
    """
    Retrieve fee breakdown for a platform.
    If an access token is supplied, attempt a live lookup; otherwise use static rates.
    """
    fee_rate = _platform_fee_rate(platform, is_premium)
    fee_amount = (sku_price * fee_rate).quantize(Decimal("0.01"))
    result = {
        "platform": platform,
        "fee_rate": float(fee_rate),
        "fee_amount": float(fee_amount),
        "currency": "BRL",
    }

    token = tenant_ctx.get("access_token")
    if token and httpx:
        try:
            url = f"https://api.{platform.lower().replace(' ', '')}.com/v1/fees"
            resp = httpx.get(url, headers={"Authorization": f"Bearer {token}"}, timeout=3.0)
            if resp.status_code == 200:
                data = resp.json()
                result.update(
                    {
                        "fee_rate": data.get("rate", result["fee_rate"]),
                        "fee_amount": data.get("amount", result["fee_amount"]),
                    }
                )
        except Exception:  # pragma: no cover
            pass
    return result


def compute_net_margin(
    sku_price: Decimal,
    shipping_cost: Decimal,
    discount_rate: Decimal,
    platform: str,
    is_premium: bool,
    currency: str = "BRL",
) -> Dict[str, Any]:
    """
    Compute net margin after discount, shipping, and platform fees.
    Returns a detailed breakdown.
    """
    discount = (sku_price * discount_rate).quantize(Decimal("0.01"))
    price_after_discount = sku_price - discount
    fee_info = fetch_platform_fees(platform, price_after_discount, is_premium, {})
    platform_fee = Decimal(str(fee_info["fee_amount"]))
    net = price_after_discount - platform_fee - shipping_cost
    net = net.quantize(Decimal("0.01"))
    margin_pct = (net / sku_price * Decimal("100")).quantize(Decimal("0.1")) if sku_price else Decimal("0")
    return {
        "sku_price": float(sku_price),
        "discount_rate": float(discount_rate),
        "discount_amount": float(discount),
        "price_after_discount": float(price_after_discount),
        "shipping_cost": float(shipping_cost),
        "platform_fee": float(platform_fee),
        "net_margin": float(net),
        "net_margin_pct": float(margin_pct),
        "currency": currency,
        "breakdown": {
            "price_before": float(sku_price),
            "price_after_discount": float(price_after_discount),
            "platform_fee_rate": fee_info["fee_rate"],
        },
    }


def generate_margin_report(
    payload: dict,
    tenant_ctx: _TENANT_CTX,
) -> Dict[str, Any]:
    """
    Produce a timestamped report for a single SKU payload.
    """
    required = {"platform", "sku_price", "shipping_cost", "discount_rate", "is_premium_seller", "currency"}
    missing = required - payload.keys()
    if missing:
        raise ValueError(f"Missing fields for report generation: {missing}")

    sku_price = _to_decimal(payload["sku_price"])
    shipping = _to_decimal(payload["shipping_cost"])
    discount = Decimal(str(payload["discount_rate"]))
    platform = payload["platform"]
    premium = bool(payload["is_premium_seller"])
    currency = payload["currency"]

    margin = compute_net_margin(sku_price, shipping, discount, platform, premium, currency)

    report = {
        "generated_at": datetime.datetime.utcnow().isoformat() + "Z",
        "tenant_id": tenant_ctx.get("tenant_id", "unknown"),
        "payload_hash": hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
        "margin_details": margin,
    }

    # Optional live sync if token present
    token = tenant_ctx.get("access_token")
    if token and httpx:
        try:
            url = "https://chrome-extension-sync.example.com/report"
            httpx.post(url, json=report, headers={"Authorization": f"Bearer {token}"}, timeout=2.0)
        except Exception:  # pragma: no cover
            pass
    return report


# --------------------------------------------------------------------------- #
# Core contract functions
# --------------------------------------------------------------------------- #


def execute_action(action: str, payload: dict, tenant_ctx: dict) -> dict:
    """
    Dispatch supported actions and return a structured result.
    Supported actions:
        - fetch_platform_fees
        - compute_net_margin
        - generate_margin_report
    """
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dict")
    action = action.lower()
    if action == "fetch_platform_fees":
        platform = payload.get("platform")
        sku_price = _to_decimal(payload.get("sku_price", 0))
        premium = bool(payload.get("is_premium_seller", False))
        if not platform:
            raise ValueError("platform is required")
        return fetch_platform_fees(platform, sku_price, premium, tenant_ctx)

    if action == "compute_net_margin":
        required = {"platform", "sku_price", "shipping_cost", "discount_rate", "is_premium_seller", "currency"}
        if not required.issubset(payload):
            raise ValueError(f"Missing fields for compute_net_margin: {required - payload.keys()}")
        return compute_net_margin(
            sku_price=_to_decimal(payload["sku_price"]),
            shipping_cost=_to_decimal(payload["shipping_cost"]),
            discount_rate=Decimal(str(payload["discount_rate"])),
            platform=payload["platform"],
            is_premium=bool(payload["is_premium_seller"]),
            currency=payload["currency"],
        )

    if action == "generate_margin_report":
        return generate_margin_report(payload, tenant_ctx)

    # Unknown action – attempt a best‑effort generic handler
    if action.startswith("calc_"):
        # simple calculator fallback
        try:
            expr = payload.get("expression", "")
            result = eval(expr, {"__builtins__": {}}, {})
            return {"expression": expr, "result": result}
        except Exception as exc:  # pragma: no cover
            raise ValueError(f"Failed generic calculation: {exc}") from exc

    raise ValueError(f"Unsupported action: {action}")


def handle_webhook(event_type: str, payload: dict, tenant_ctx: dict) -> dict:
    """
    Classify webhook events and invoke appropriate actions.
    Returns a dict with handling status and any generated data.
    """
    normalized = event_type.lower()
    response: dict = {"handled": False, "event_type": event_type, "timestamp": datetime.datetime.utcnow().isoformat() + "Z"}

    # Map known events to actions
    if normalized in {"order.created", "orders/paid"}:
        action = "compute_net_margin"
    elif normalized == "invoice.payment_failed":
        action = "fetch_platform_fees"
    elif normalized == "payment_overdue":
        action = "generate_margin_report"
    else:
        # Unknown events are logged but not processed
        response["note"] = "event type not recognized"
        return response

    try:
        result = execute_action(action, payload, tenant_ctx)
        response.update({"handled": True, "action": action, "result": result})
    except Exception as exc:  # pragma: no cover
        response.update({"error": str(exc), "handled": False})

    return response


# --------------------------------------------------------------------------- #
# Exported symbols
# --------------------------------------------------------------------------- #

__all__ = [
    "execute_action",
    "handle_webhook",
    "validate_cpf",
    "validate_cnpj",
    "crc16_ccitt",
    "verify_hmac",
]