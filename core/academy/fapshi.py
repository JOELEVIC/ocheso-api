"""
Fapshi, server-side only: MTN MoMo and Orange Money in Cameroon, in CFA francs.
Docs: https://docs.fapshi.com. Same rule as Paystack: only Fapshi's own answer
to our question settles a payment.

What is different from Paystack, and what follows from it:
  - The webhook isn't signed. It carries a fixed secret, is sent once and never
    again. It is a hint to ask; the tick asks too (private.ac_tick_pending).
  - Nothing stops the same request making two payments. Each reference is used
    for one request, never repeated, and is sent as `userId` as well: Fapshi
    finds payments by it, so a lost answer loses nothing.
  - It has no refunds. Staff send the money back and say so.
  - Francs have no cents. Our amounts are in hundredths, Fapshi's in francs.

FAPSHI_BASE_URL exists for tests and the local end-to-end run.
"""

from __future__ import annotations

import hmac
import os
from typing import Any, Optional

import httpx

from academy.paystack import REFERENCE, PaystackError as ProviderError, Verified
from config import settings

TIMEOUT = httpx.Timeout(10.0, connect=5.0)
STATUS = {"SUCCESSFUL": "success", "FAILED": "failed", "EXPIRED": "abandoned", "CREATED": "pending", "PENDING": "pending"}

# Tests put an httpx.MockTransport here; None is the real network.
TRANSPORT: Optional[httpx.BaseTransport] = None


def base_url() -> str:
    real = "https://live.fapshi.com" if settings.FAPSHI_ENV == "live" else "https://sandbox.fapshi.com"
    return os.environ.get("FAPSHI_BASE_URL", real).rstrip("/")


def enabled() -> bool:
    return settings.fapshi_mode != "off"


def _call(method: str, path: str, json: Optional[dict] = None) -> Any:
    if not enabled():
        raise ProviderError(503, "payments_unavailable", "Payments aren't switched on yet.")
    try:
        with httpx.Client(base_url=base_url(), timeout=TIMEOUT, transport=TRANSPORT,
                          headers={"apiuser": settings.FAPSHI_API_USER, "apikey": settings.FAPSHI_API_KEY}) as client:
            resp = client.request(method, path, json=json) if json is not None else client.request(method, path)
    except httpx.HTTPError:
        raise ProviderError(502, "provider_unreachable", "We couldn't reach the payment provider. Try again.")
    if resp.status_code != 200:
        raise ProviderError(502, "provider_refused", "The payment provider refused that. Try again in a minute.")
    try:
        return resp.json()
    except ValueError:
        raise ProviderError(502, "provider_refused", "The payment provider's answer made no sense. Try again.")


def initialize(*, amount_minor: int, currency: str, reference: str, callback_url: str, message: str,
               email: Optional[str] = None) -> str:
    """Start a checkout; returns the page to send the payer to (alive 24 hours)."""
    if currency != "XAF" or amount_minor % 100 or amount_minor < 10000:
        raise ProviderError(409, "bad_amount", "Mobile money takes whole francs, 100 FCFA or more.")
    body = {"amount": amount_minor // 100, "externalId": reference, "userId": reference,
            "redirectUrl": callback_url, "message": message[:200]}
    if email:
        body["email"] = email
    data = _call("POST", "/initiate-pay", body)
    url = data.get("link") if isinstance(data, dict) else None
    local = base_url().startswith("http://127.0.0.1:") and isinstance(url, str) and url.startswith("http://127.0.0.1:")
    if not isinstance(url, str) or not (url.startswith("https://") or local):
        raise ProviderError(502, "provider_refused", "The payment provider didn't give us a payment page.")
    return url


def verify(reference: str) -> Verified:
    """What Fapshi holds under this reference. If it somehow holds two, a paid
    one wins; otherwise the newest speaks."""
    if not REFERENCE.match(reference):
        raise ProviderError(404, "not_found", "No such payment.")
    rows = _call("GET", f"/transaction/{reference}")
    ours = [r for r in rows if isinstance(r, dict) and r.get("externalId") == reference] if isinstance(rows, list) else []
    if not ours:
        raise ProviderError(404, "not_found", "The payment provider doesn't know that payment.")
    ours.sort(key=lambda r: (r.get("status") == "SUCCESSFUL", str(r.get("dateInitiated") or "")), reverse=True)
    t = ours[0]
    amount, revenue = t.get("amount"), t.get("revenue")
    amount = int(amount) if isinstance(amount, (int, float)) else 0
    fee = amount - int(revenue) if isinstance(revenue, (int, float)) and 0 <= revenue <= amount else 0
    return Verified(reference=reference, status=STATUS.get(str(t.get("status")), "unknown"), amount=amount * 100,
                    currency="XAF", id=t.get("transId"), fees=fee * 100, channel=t.get("medium"),
                    # Fapshi gives no time zone, so the database's own clock is used.
                    paid_at=None, mode=settings.fapshi_mode, provider="fapshi")


def secret_ok(given: Optional[str]) -> bool:
    want = settings.FAPSHI_WEBHOOK_SECRET
    return bool(want and given) and hmac.compare_digest(want.encode(), given.encode())
