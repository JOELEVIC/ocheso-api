"""
Fapshi payment links: pages made by hand in Fapshi's dashboard, with a set
price. No key is needed, and Fapshi tells us nothing when one is paid (its docs
only promise webhooks for payments its API started). What it does have is the
link's own public page, which lists every payment: the name typed, the amount,
what arrived and when. So we read that page.

Each order has a code the payer types as their name (db/train.sql), and the
database decides whose payment it is. Only pay.fapshi.com is ever fetched, and
only a link's number is kept.

The page's data isn't a documented API and may change shape. Then nothing is
opened, the reason is kept on the link, and /train/admin says so.

FAPSHI_LINK_BASE_URL exists for tests and the local end-to-end run.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx

from academy.paystack import PaystackError as ProviderError
from db import academy_call

log = logging.getLogger("ocheso.academy.paylinks")

Call = Callable[[str, dict], Any]
TIMEOUT = httpx.Timeout(12.0, connect=5.0)
TRANSPORT: Optional[httpx.BaseTransport] = None
LINK = re.compile(r"^(?:https?://)?pay\.fapshi\.com/(?:(?:en|fr)/)?([0-9]{6,12})/?(?:[?#].*)?$", re.I)
CHUNK = re.compile(r"self\.__next_f\.push\((\[1,\s*\".*?\"\])\)</script>", re.S)
MAX_BYTES = 4_000_000


@dataclass
class Page:
    link_id: str
    title: str
    fixed_minor: Optional[int]  # None: the payer chooses
    min_minor: int
    payments: list[dict]

    def body(self) -> dict:
        return {"link_id": self.link_id, "title": self.title, "fixed_minor": self.fixed_minor, "payments": self.payments}


def link_id(text: str) -> str:
    found = LINK.match(text.strip())
    if not found:
        raise ProviderError(400, "bad_link", "Paste a Fapshi payment link, like https://pay.fapshi.com/12345678. "
                                             "Only those can be checked automatically.")
    return found.group(1)


def _whole(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError("not an amount")
    return round(value * 100)


def parse(html: str, wanted: str) -> Page:
    """The link's data out of its page. ValueError when it isn't there."""
    text = "".join(json.loads(m.group(1))[1] for m in CHUNK.finditer(html))
    at = text.find('"donationDetails":')
    if at < 0:
        raise ValueError("no link on the page")
    d, _ = json.JSONDecoder().raw_decode(text[at + len('"donationDetails":'):].lstrip())
    if not isinstance(d, dict) or str(d.get("donationId")) != wanted or not isinstance(d.get("donationList"), list):
        raise ValueError("another shape")
    payments = []
    for x in d["donationList"]:
        # `received` is what Fapshi credited; without it nothing has arrived.
        if not isinstance(x, dict) or not isinstance(x.get("payerName"), str) or not isinstance(x.get("dateInitiated"), str):
            raise ValueError("another shape")
        amount, received = _whole(x.get("amount")), _whole(x.get("received"))
        if amount and received and x.get("dateConfirmed"):
            payments.append({"name": x["payerName"][:200], "amount_minor": amount, "received_minor": received,
                             "at": x["dateInitiated"][:60]})
    if len(payments) < len(d["donationList"]):
        log.info("link %s lists %d payments not finished", wanted, len(d["donationList"]) - len(payments))
    return Page(wanted, str(d.get("organisation") or "")[:200], _whole(d["fixAmt"]) if d.get("fixAmt") else None,
                _whole(d.get("minAmt") or 0), payments)


def read(wanted: str) -> Page:
    base = os.environ.get("FAPSHI_LINK_BASE_URL", "https://pay.fapshi.com").rstrip("/")
    try:
        with httpx.Client(base_url=base, timeout=TIMEOUT, transport=TRANSPORT, follow_redirects=False,
                          headers={"User-Agent": "Mozilla/5.0 (compatible; payment-check)"}) as client:
            resp = client.get(f"/{wanted}")
    except httpx.HTTPError:
        raise ProviderError(502, "provider_unreachable", "Fapshi's page didn't answer. Try again in a minute.")
    if resp.status_code != 200 or len(resp.content) > MAX_BYTES:
        raise ProviderError(502, "provider_refused", "Fapshi's page didn't open. Try again in a minute.")
    try:
        return parse(resp.text, wanted)
    except (ValueError, KeyError, IndexError, TypeError):
        raise ProviderError(409, "link_unreadable", "Fapshi has no such link, or its page has changed. Check the number.")


def check_for(page: Page, amount_minor: int) -> None:
    """Can this link take exactly this price?"""
    if page.fixed_minor is not None and page.fixed_minor != amount_minor:
        raise ProviderError(409, "wrong_amount", f"That link charges {page.fixed_minor // 100:,} FCFA, but this price is "
                                                 f"{amount_minor // 100:,} FCFA. Make a link for that amount in Fapshi.")
    if page.fixed_minor is None and page.min_minor > amount_minor:
        raise ProviderError(409, "wrong_amount", f"That link takes {page.min_minor // 100:,} FCFA or more.")


def look(call: Call = academy_call, only: Optional[str] = None) -> dict:
    """Read the links that are due and give new payments to their orders.
    `only`: someone is waiting on this one (still at most every few seconds)."""
    out = {"read": 0, "failed": 0, "opened": [], "loose": 0}
    for wanted in (call("ac-paylink-due", {"link_id": only} if only else {}) or {}).get("links") or []:
        try:
            page = read(wanted)
        except ProviderError as e:
            log.warning("payment link %s not read: %s", wanted, e.code)
            call("ac-paylink-seen", {"link_id": wanted, "problem": e.code})
            out["failed"] += 1
            continue
        seen = call("ac-paylink-seen", page.body()) or {}
        out["read"] += 1
        out["opened"] += seen.get("opened") or []
        out["loose"] += seen.get("loose") or 0
    return out
