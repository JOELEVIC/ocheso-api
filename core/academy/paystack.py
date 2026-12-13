"""
Paystack, server-side only (spec §4.2). Every call carries the secret key as a
bearer; nothing here runs in a browser. One request at a time, a 10-second
timeout, no retries inside a request: the caller decides what to do next.

The rule that keeps the money honest: a payment is settled only after
GET /transaction/verify/{reference} says `success` with the amount and
currency we asked for. A webhook is only a reason to verify.

PAYSTACK_BASE_URL exists for tests and the local end-to-end run (a fake
Paystack); production always talks to api.paystack.co.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from dataclasses import dataclass
from typing import Any, Optional

import httpx

from config import settings

TIMEOUT = httpx.Timeout(10.0, connect=5.0)
CHANNELS = ["card", "bank", "ussd", "bank_transfer"]
# Our references (db/academy.sql makes them): OCH- and 16 hex digits.
REFERENCE = re.compile(r"^OCH-[0-9A-F]{16}$")


def base_url() -> str:
    return os.environ.get("PAYSTACK_BASE_URL", "https://api.paystack.co").rstrip("/")


class PaystackError(Exception):
    """Paystack couldn't be reached or refused: a stable code for the caller."""

    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail


@dataclass
class Verified:
    """What /transaction/verify said, in the shape the settler wants."""

    reference: str
    status: str  # success | failed | abandoned | ongoing | pending | ...
    amount: int
    currency: str
    id: Optional[str]
    fees: int
    channel: Optional[str]
    paid_at: Optional[str]

    def settle_body(self) -> dict[str, Any]:
        return {"reference": self.reference,
                "verified": {"amount": self.amount, "currency": self.currency, "id": self.id, "fees": self.fees,
                             "channel": self.channel, "paid_at": self.paid_at}}


# Tests put an httpx.MockTransport here; None is the real network.
TRANSPORT: Optional[httpx.BaseTransport] = None


def enabled() -> bool:
    return bool(settings.PAYSTACK_SECRET_KEY)


def _client() -> httpx.Client:
    return httpx.Client(base_url=base_url(), timeout=TIMEOUT, transport=TRANSPORT,
                        headers={"Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}",
                                 "Content-Type": "application/json", "Accept": "application/json"})


def _call(method: str, path: str, json: Optional[dict] = None) -> dict[str, Any]:
    if not enabled():
        raise PaystackError(503, "payments_unavailable", "Payments aren't switched on yet.")
    try:
        with _client() as client:
            resp = client.request(method, path, json=json)
    except httpx.HTTPError:
        raise PaystackError(502, "provider_unreachable", "We couldn't reach the payment provider. Try again.")
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400 or not data.get("status"):
        raise PaystackError(502, "provider_refused",
                            "The payment provider refused that. Try again, or use another method.")
    return data.get("data") or {}


def initialize(*, email: str, amount_minor: int, currency: str, reference: str, callback_url: str,
               metadata: dict[str, Any]) -> str:
    """Start a checkout; returns the authorization_url to send the payer to."""
    data = _call("POST", "/transaction/initialize", {
        "email": email, "amount": amount_minor, "currency": currency, "reference": reference,
        "callback_url": callback_url, "channels": CHANNELS, "metadata": metadata,
    })
    url = data.get("authorization_url")
    # Real Paystack checkouts are https. A local fake (PAYSTACK_BASE_URL on
    # 127.0.0.1) may serve its page over plain http on the same address.
    local = base_url().startswith("http://127.0.0.1:") and isinstance(url, str) and url.startswith("http://127.0.0.1:")
    if not isinstance(url, str) or not (url.startswith("https://") or local):
        raise PaystackError(502, "provider_refused", "The payment provider didn't give us a checkout page.")
    return url


def verify(reference: str) -> Verified:
    if not REFERENCE.match(reference):
        raise PaystackError(404, "not_found", "No such payment.")
    data = _call("GET", f"/transaction/verify/{reference}")
    if data.get("reference") not in (None, reference):
        raise PaystackError(502, "provider_refused", "The payment provider answered about another payment.")
    return Verified(
        reference=reference, status=str(data.get("status") or "unknown"),
        amount=int(data.get("amount") or 0), currency=str(data.get("currency") or ""),
        id=str(data["id"]) if data.get("id") is not None else None,
        fees=int(data.get("fees") or 0), channel=data.get("channel"),
        paid_at=data.get("paid_at") or data.get("paidAt"))


def signature_ok(raw_body: bytes, signature: Optional[str]) -> bool:
    """HMAC-SHA512 of the raw body with the secret key, in constant time."""
    if not signature or not enabled():
        return False
    expected = hmac.new(settings.PAYSTACK_SECRET_KEY.encode(), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())
