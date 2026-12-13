"""
The academy tick (spec §5). The database knocks every minute
(private.academy_kick, signed with its own key); this asks which jobs are due
(ac-tick-due stamps each as run, so two ticks never both run one) and runs
them, each on its own: one failing is logged and the rest go on.

Everything that touches money goes through `academy.money`, the same code the
routes use, so a retry from here and a click in the console can't differ.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable

from academy import money, paystack
from config import settings
from db import academy_call, system_call

log = logging.getLogger("ocheso.academy.tick")

Call = Callable[[str, dict], Any]


def run_tick(call: Call = academy_call, budget_s: float = 40.0, clock: Callable[[], float] = time.monotonic) -> dict:
    began = clock()
    due = (call("ac-tick-due", {}) or {}).get("due") or []
    done: dict[str, Any] = {}
    for job in due:
        if clock() - began > budget_s:
            done[job] = "skipped: out of time"
            continue
        try:
            done[job] = _run(job, call)
        except Exception as e:  # noqa: BLE001 - one job never stops the others
            log.exception("academy job %s failed", job)
            done[job] = f"error: {type(e).__name__}"
    return {"ok": True, "due": due, "done": done, "ms": int((clock() - began) * 1000)}


def _run(job: str, call: Call) -> Any:
    if job == "holds":
        return _holds(call)
    if job == "complete":
        return call("ac-tick-complete", {})
    if job == "release":
        return call("ac-tick-release", {})
    if job == "reminders":
        return call("ac-tick-reminders", {})
    if job == "goals":
        return call("ac-tick-goals", {})
    if job == "pending":
        return _pending(call)
    if job == "open":
        return _open(call)
    if job == "mail":
        return _mail()
    if job == "audit":
        report = call("ac-tick-audit", {}) or {}
        if report.get("unbalanced_txns") or report.get("total"):
            log.error("ACADEMY LEDGER DRIFT: %s", report)
        # ID images 30 days after the decision (spec §9); the database asks
        # Storage itself, with a key that only it holds.
        purge = call("ac-tick-purge", {}) or {}
        if purge.get("waiting") or purge.get("failed"):
            log.warning("ACADEMY ID PURGE: %s", purge)
        return {**report, "purge": purge}
    if job.startswith("payouts:"):
        built = (call("ac-payout-build", {"country": job.split(":", 1)[1]}) or {}).get("built") or []
        sent = [money.send_batch(b["id"], call) for b in built if b.get("status") == "confirmed"]
        return {"built": built, "sent": sent}
    return "unknown job"


def _holds(call: Call) -> dict:
    """Lapsed holds go, after one last verify of any payment still open on them."""
    first = call("ac-tick-holds", {}) or {}
    refs = first.get("verify_first") or []
    if not refs:
        return first
    if paystack.enabled():
        for ref in refs:
            try:
                money.settle(ref, call)
            except Exception:  # noqa: BLE001 - verify again next time; the hold still goes
                log.warning("last verify of %s failed", ref)
    return call("ac-tick-holds", {"verified": True}) or {}


def _pending(call: Call) -> dict:
    work = call("ac-tick-pending", {}) or {}
    settled = 0
    if paystack.enabled():
        for ref in work.get("verify") or []:
            try:
                if money.settle(ref, call):
                    settled += 1
            except Exception:  # noqa: BLE001
                log.warning("verify of %s failed", ref)
    return {"abandoned": work.get("abandoned", 0), "checked": len(work.get("verify") or []), "settled": settled}


def _open(call: Call) -> dict:
    """Refunds and payouts nobody confirmed yet."""
    if not paystack.enabled():
        return {"skipped": "paystack off"}
    work = call("ac-tick-open", {}) or {}
    out = {"refunds_sent": 0, "refunds_checked": 0, "payouts_checked": 0, "batches_sent": 0}
    for r in work.get("refunds_to_send") or []:
        if money.send_refund(r, call):
            out["refunds_sent"] += 1
    for r in work.get("refunds_to_check") or []:
        try:
            status = paystack.refund_status(r["provider_refund_id"])
        except paystack.PaystackError:
            continue
        if status in ("processed", "failed"):
            call("ac-refund-result", {"refund_id": r["refund_id"], "status": status})
            out["refunds_checked"] += 1
    for ref in work.get("payouts_to_check") or []:
        if money.check_payout(ref, call):
            out["payouts_checked"] += 1
    for batch in work.get("batches_to_send") or []:
        money.send_batch(batch, call)
        out["batches_sent"] += 1
    return out


def _mail() -> dict:
    """The outbox (bookings, reminders, statements) through Resend, as the
    autopilot sends it. Off without a Resend key."""
    if not settings.mail_on:
        return {"on": False}
    import autopilot

    return autopilot._mail_step(system_call, None)
