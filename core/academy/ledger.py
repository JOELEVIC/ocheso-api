"""
The academy's money arithmetic (spec §3.7), the same as db/academy.sql's
private.ac_lesson_price / ac_commission_bps / ac_release. The database is the
one that posts; this copy is for showing a coach what a lesson pays before it
happens, and for tests that hold the two to the same answers.

All amounts are in minor units (kobo) and rounded half away from zero, as
Postgres's round() does on numeric.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

DEFAULT_TIERS: list[tuple[float, int]] = [(0, 2500), (20, 2000), (100, 1500)]
DEFAULT_INVITED_BPS = 1000


def _round(x: Decimal) -> int:
    return int(x.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def lesson_price(hourly_minor: int, minutes: int) -> int:
    return _round(Decimal(hourly_minor) * minutes / 60)


def commission_bps(hours_taught: float, invited_by_coach: bool,
                   tiers: Optional[list[tuple[float, int]]] = None, invited_bps: int = DEFAULT_INVITED_BPS) -> int:
    if invited_by_coach:
        return invited_bps
    rate = 2500
    for floor, bps in sorted(tiers or DEFAULT_TIERS):
        if hours_taught >= floor:
            rate = bps
    return rate


def split(amount_minor: int, bps: int, vat_bps: int = 0) -> dict[str, int]:
    """What a released lesson pays: the coach, our revenue, and the VAT inside
    our commission. The three always add up to the amount."""
    commission = _round(Decimal(amount_minor) * bps / 10000)
    vat = _round(Decimal(commission) * vat_bps / (10000 + vat_bps))
    return {"coach": amount_minor - commission, "revenue": commission - vat, "vat": vat}
