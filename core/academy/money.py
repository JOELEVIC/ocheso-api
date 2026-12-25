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

from academy import fapshi, paystack
from config import settings
from db import academy_call

log = logging.getLogger("ocheso.academy.money")

Call = Callable[[str, dict], Any]


PROVIDERS = {"paystack": paystack, "fapshi": fapshi}


def enabled() -> bool:
    """Is any payment provider connected?"""
    return any(p.enabled() for p in PROVIDERS.values())


def settle(reference: str, call: Call = academy_call, provider: str = "paystack") -> Optional[dict]:
    """Ask the provider about a charge and settle it if it succeeded."""
    verified = PROVIDERS[provider].verify(reference)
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


def reconcile(ours: dict, theirs_charges: list[dict], theirs_transfers: list[dict]) -> dict:
    """Our payments and payouts against Paystack's listing for the same days
    (spec §7). Pure: the route fetches both sides. Only academy references
    (OCH- charges, OCHP- transfers) are compared; anything else on the
    Paystack account is someone else's business."""
    problems: list[dict] = []
    paid = {p["reference"]: p for p in ours.get("payments") or [] if p.get("status") in ("success", "refunded", "refunded_part")}
    seen = set()
    for t in theirs_charges:
        ref = t.get("reference") or ""
        if not paystack.REFERENCE.match(ref):
            continue
        seen.add(ref)
        p = paid.get(ref)
        if p is None:
            problems.append({"kind": "charge_not_settled", "reference": ref, "amount_minor": t.get("amount"),
                             "detail": "Paystack has a successful charge we never settled."})
        elif int(t.get("amount") or 0) != int(p["charge_minor"]) or t.get("currency") != p["currency"]:
            problems.append({"kind": "charge_amount", "reference": ref, "ours": p["charge_minor"],
                             "theirs": t.get("amount"), "detail": "The amounts differ."})
        elif t.get("fees") is not None and int(t["fees"]) != int(p.get("fee_minor") or 0):
            problems.append({"kind": "charge_fee", "reference": ref, "ours": p.get("fee_minor"), "theirs": t["fees"],
                             "detail": "Paystack's fee differs from the one we booked."})
    for ref, p in paid.items():
        if ref not in seen:
            problems.append({"kind": "charge_missing", "reference": ref, "amount_minor": p["charge_minor"],
                             "detail": "We settled a charge Paystack's listing doesn't show."})
    sent = {o["reference"]: o for o in ours.get("payouts") or [] if o.get("status") in ("pending", "success")}
    tseen = set()
    for t in theirs_transfers:
        ref = t.get("reference") or ""
        if not ref.startswith("OCHP-"):
            continue
        tseen.add(ref)
        o = sent.get(ref)
        if o is None:
            problems.append({"kind": "transfer_unknown", "reference": ref, "amount_minor": t.get("amount"),
                             "detail": f"Paystack shows a transfer ({t.get('status')}) we don't count as sent."})
        elif int(t.get("amount") or 0) != int(o["amount_minor"]):
            problems.append({"kind": "transfer_amount", "reference": ref, "ours": o["amount_minor"],
                             "theirs": t.get("amount"), "detail": "The amounts differ."})
        elif o["status"] == "success" and t.get("status") not in ("success",):
            problems.append({"kind": "transfer_status", "reference": ref, "ours": o["status"],
                             "theirs": t.get("status"), "detail": "We marked it paid; Paystack doesn't."})
    for ref, o in sent.items():
        if ref not in tseen:
            problems.append({"kind": "transfer_missing", "reference": ref, "amount_minor": o["amount_minor"],
                             "detail": "We count this payout as sent; Paystack's listing doesn't show it."})
    return {"charges": {"ours": len(paid), "theirs": len(seen)},
            "transfers": {"ours": len(sent), "theirs": len(tseen)},
            "problems": problems, "ok": not problems}
