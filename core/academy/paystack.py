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
    # Paystack's `domain`: test or live. Falls back to the key's own mode.
    mode: Optional[str] = None
    provider: str = "paystack"

    def settle_body(self) -> dict[str, Any]:
        return {"reference": self.reference, "provider": self.provider,
                "verified": {"amount": self.amount, "currency": self.currency, "id": self.id, "fees": self.fees,
                             "channel": self.channel, "paid_at": self.paid_at,
                             "mode": self.mode if self.mode in ("test", "live") else settings.paystack_mode}}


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
        paid_at=data.get("paid_at") or data.get("paidAt"), mode=data.get("domain"))


def signature_ok(raw_body: bytes, signature: Optional[str]) -> bool:
    """HMAC-SHA512 of the raw body with the secret key, in constant time."""
    if not signature or not enabled():
        return False
    expected = hmac.new(settings.PAYSTACK_SECRET_KEY.encode(), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


# -----------------------------------------------------------------------------
# Payout accounts, transfers and refunds (week 5)
# -----------------------------------------------------------------------------
PAYOUT_REFERENCE = re.compile(r"^OCHP-[0-9A-F]{16}$")
ACCOUNT_NUMBER = re.compile(r"^[0-9]{10}$")  # NUBAN
BANK_CODE = re.compile(r"^[0-9A-Za-z]{2,12}$")
_banks: dict[str, Any] = {"at": 0.0, "list": []}
BANKS_TTL_S = 86400


def banks(now: Optional[float] = None) -> list[dict[str, str]]:
    """Nigerian banks that take NUBAN transfers, cached for a day."""
    import time

    t = time.time() if now is None else now
    if _banks["list"] and t - _banks["at"] < BANKS_TTL_S:
        return _banks["list"]
    data = _call("GET", "/bank?country=nigeria&currency=NGN&perPage=200")
    rows = data if isinstance(data, list) else []
    out = sorted(({"code": str(b["code"]), "name": str(b["name"])} for b in rows
                  if b.get("active", True) and not b.get("is_deleted") and b.get("code") and b.get("name")),
                 key=lambda b: b["name"].lower())
    _banks.update(at=t, list=out)
    return out


def resolve(account_number: str, bank_code: str) -> str:
    """The name on a bank account, as the bank holds it."""
    if not ACCOUNT_NUMBER.match(account_number) or not BANK_CODE.match(bank_code):
        raise PaystackError(400, "invalid_account", "Enter the 10-digit account number and choose the bank.")
    try:
        data = _call("GET", f"/bank/resolve?account_number={account_number}&bank_code={bank_code}")
    except PaystackError as e:
        if e.code == "provider_refused":
            raise PaystackError(400, "account_not_found",
                                "The bank doesn't know that account number. Check it and the bank.") from None
        raise
    name = data.get("account_name")
    if not isinstance(name, str) or not name.strip():
        raise PaystackError(400, "account_not_found", "The bank doesn't know that account number.")
    return name.strip()


def create_recipient(name: str, account_number: str, bank_code: str) -> str:
    data = _call("POST", "/transferrecipient", {"type": "nuban", "name": name, "account_number": account_number,
                                                 "bank_code": bank_code, "currency": "NGN"})
    code = data.get("recipient_code")
    if not isinstance(code, str) or not code.startswith("RCP_"):
        raise PaystackError(502, "provider_refused", "The payment provider couldn't set up that account.")
    return code


def _words(name: str) -> set[str]:
    return {w for w in re.sub(r"[^A-Z ]", " ", name.upper()).split() if len(w) > 1}


def names_match(account_name: str, display_name: str) -> bool:
    """Does the bank's name for the account belong to this coach? Two names in
    common (or the coach's only name, if they gave one), in any order."""
    have, want = _words(account_name), _words(display_name)
    return bool(want) and len(have & want) >= min(2, len(want))


def bulk_transfer(currency: str, transfers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """At most 100 per request (§4.2 step 5); `source: balance`."""
    out: list[dict[str, Any]] = []
    for i in range(0, len(transfers), 100):
        chunk = transfers[i:i + 100]
        data = _call("POST", "/transfer/bulk", {
            "currency": currency, "source": "balance",
            "transfers": [{"amount": t["amount"], "recipient": t["recipient"], "reference": t["reference"],
                           "reason": "Ocheso Academy earnings"} for t in chunk]})
        out.extend(d for d in (data if isinstance(data, list) else []) if isinstance(d, dict))
    return out


def transfer_fee(amount_minor: int) -> int:
    """Paystack's NGN transfer fee tiers (spec §4.2: confirm in test mode):
    ₦10 up to ₦5,000, ₦25 up to ₦50,000, ₦50 above."""
    if amount_minor <= 500000:
        return 1000
    if amount_minor <= 5000000:
        return 2500
    return 5000


def verify_transfer(reference: str) -> dict[str, Any]:
    """{reference, status, transfer_code, fee, reason} for ac-payout-result."""
    if not PAYOUT_REFERENCE.match(reference):
        raise PaystackError(404, "not_found", "No such payout.")
    data = _call("GET", f"/transfer/verify/{reference}")
    if data.get("reference") not in (None, reference):
        raise PaystackError(502, "provider_refused", "The payment provider answered about another transfer.")
    amount = int(data.get("amount") or 0)
    fee = data.get("fee_charged", data.get("fees"))
    return {"reference": reference, "status": str(data.get("status") or "unknown"),
            "transfer_code": data.get("transfer_code"),
            "fee": int(fee) if isinstance(fee, (int, float)) else transfer_fee(amount),
            "reason": data.get("reason") or data.get("failures") or None}


def refund(reference: str, amount_minor: int) -> Optional[str]:
    """Ask Paystack to refund part or all of a charge; its refund id."""
    if not REFERENCE.match(reference):
        raise PaystackError(404, "not_found", "No such payment.")
    data = _call("POST", "/refund", {"transaction": reference, "amount": amount_minor})
    rid = data.get("id")
    return str(rid) if rid is not None else None


def refund_status(refund_id: str) -> str:
    if not re.match(r"^[0-9A-Za-z_-]{1,40}$", refund_id):
        raise PaystackError(404, "not_found", "No such refund.")
    data = _call("GET", f"/refund/{refund_id}")
    return str(data.get("status") or "unknown")


def _pages(path: str, params: dict[str, Any], max_pages: int = 20) -> list[dict[str, Any]]:
    """Every row of a listing endpoint (transaction, transfer), 100 a page."""
    if not enabled():
        raise PaystackError(503, "payments_unavailable", "Payments aren't switched on yet.")
    out: list[dict[str, Any]] = []
    try:
        with _client() as client:
            for page in range(1, max_pages + 1):
                resp = client.get(path, params={**params, "perPage": 100, "page": page})
                try:
                    body = resp.json()
                except ValueError:
                    body = {}
                if resp.status_code >= 400 or not body.get("status"):
                    raise PaystackError(502, "provider_refused", "The payment provider refused the listing.")
                rows = body.get("data") or []
                out.extend(r for r in rows if isinstance(r, dict))
                meta = body.get("meta") or {}
                if len(rows) < 100 or page >= int(meta.get("pageCount") or page):
                    break
    except httpx.HTTPError:
        raise PaystackError(502, "provider_unreachable", "We couldn't reach the payment provider. Try again.")
    return out


def transactions(day_from: str, day_to: str) -> list[dict[str, Any]]:
    """Successful charges between two dates (YYYY-MM-DD, both included)."""
    rows = _pages("/transaction", {"from": day_from, "to": f"{day_to}T23:59:59Z", "status": "success"})
    return [{"reference": r.get("reference"), "amount": r.get("amount"), "currency": r.get("currency"),
             "fees": r.get("fees"), "paid_at": r.get("paid_at") or r.get("paidAt"), "domain": r.get("domain")}
            for r in rows]


def transfers(day_from: str, day_to: str) -> list[dict[str, Any]]:
    """Transfers between two dates (YYYY-MM-DD, both included), any status."""
    rows = _pages("/transfer", {"from": day_from, "to": f"{day_to}T23:59:59Z"})
    return [{"reference": r.get("reference"), "amount": r.get("amount"), "currency": r.get("currency"),
             "status": r.get("status"), "created_at": r.get("createdAt") or r.get("created_at")}
            for r in rows]
