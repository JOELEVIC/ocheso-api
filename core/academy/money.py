"""
Each step that touches Paystack, shared by the routes, the webhook and the
tick (spec §4.2). The rule throughout: the database prepares and records,
Paystack is asked, and only Paystack's own answer (a verify, never a
webhook's word) moves anything to done.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from postgrest import APIError

from academy import paystack
from config import settings
from db import academy_call

log = logging.getLogger("ocheso.academy.money")

Call = Callable[[str, dict], Any]


def settle(reference: str, call: Call = academy_call) -> Optional[dict]:
    """Ask Paystack about a charge and settle it if it succeeded."""
    verified = paystack.verify(reference)
    if verified.status == "success":
        return call("ac-settle", verified.settle_body())
    if verified.status in ("failed", "abandoned"):
        call("ac-payment-failed", {"reference": reference, "status": verified.status})
    return None


def send_refund(r: dict, call: Call = academy_call) -> bool:
    """{refund_id, reference, amount_minor} -> POST /refund -> ac-refund-started.
    A refusal is not settled here: the tick tries again, and support sees it."""
    try:
        rid = paystack.refund(r["reference"], int(r["amount_minor"]))
    except paystack.PaystackError as e:
        log.warning("refund %s not sent: %s", r.get("refund_id"), e.code)
        return False
    call("ac-refund-started", {"refund_id": r["refund_id"], "provider_refund_id": rid})
    return True


def check_payout(reference: str, call: Call = academy_call) -> bool:
    try:
        result = paystack.verify_transfer(reference)
    except paystack.PaystackError as e:
        log.warning("transfer %s not verified: %s", reference, e.code)
        return False
    if result["status"] not in ("success", "failed", "reversed"):
        return False
    call("ac-payout-result", result)
    return True


def send_batch(batch_id: str, call: Call = academy_call) -> dict:
    """Claim a confirmed batch (posting it, once) and send its transfers.
    References never change, so a retry after a timeout can't pay twice:
    Paystack refuses a reference it has seen."""
    claim = call("ac-payout-claim", {"batch": batch_id}) or {}
    transfers = claim.get("transfers") or []
    if not transfers:
        return {"batch": batch_id, "sent": 0, "status": claim.get("status")}
    try:
        answer = paystack.bulk_transfer(claim.get("currency") or "NGN", transfers)
    except paystack.PaystackError as e:
        call("ac-payout-sent", {"batch": batch_id, "error": f"{e.code}: {e.detail}"})
        return {"batch": batch_id, "sent": 0, "error": e.code}
    call("ac-payout-sent", {"batch": batch_id, "mode": settings.paystack_mode, "transfers": [
        {"reference": a.get("reference"), "transfer_code": a.get("transfer_code")} for a in answer]})
    return {"batch": batch_id, "sent": len(answer)}


def handle_event(name: str, data: dict, call: Call = academy_call) -> str:
    """One Paystack webhook event, after its signature was checked. Returns
    what happened, for the log."""
    if name == "charge.success":
        ref = str(data.get("reference") or "")
        if not paystack.REFERENCE.match(ref):
            return "not ours"
        try:
            settle(ref, call)
        except APIError as e:
            log.error("paystack charge %s refused: %s", ref, e.message)
        return "charge"
    if name in ("transfer.success", "transfer.failed", "transfer.reversed"):
        ref = str(data.get("reference") or "")
        if not paystack.PAYOUT_REFERENCE.match(ref):
            return "not ours"
        if not check_payout(ref, call):
            raise paystack.PaystackError(503, "provider_unreachable", "Transfer not confirmed yet.")
        return "transfer"
    if name in ("refund.processed", "refund.failed"):
        rid = str(data.get("id") or data.get("refund_id") or "")
        if not rid:
            return "no refund id"
        status = paystack.refund_status(rid)
        if status in ("processed", "failed"):
            call("ac-refund-result", {"provider_refund_id": rid, "status": status,
                                      "reason": data.get("refund_reason") or data.get("reason")})
        return "refund"
    return "ignored"


def webhook_key(name: str, data: dict) -> str:
    if name.startswith("refund."):
        return str(data.get("id") or data.get("refund_id") or "")
    return str(data.get("reference") or data.get("transfer_code") or "")
