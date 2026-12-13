"""The academy's money arithmetic (core/academy/ledger.py). The figures are the
ones db/test/test_academy.py proves the database posts, so the two agree."""

from __future__ import annotations

import pytest

from academy import ledger


def test_lesson_prices_are_pro_rated():
    assert ledger.lesson_price(600000, 60) == 600000
    assert ledger.lesson_price(600000, 30) == 300000
    assert ledger.lesson_price(500000, 45) == 375000
    assert ledger.lesson_price(500001, 30) == 250001  # half a kobo rounds up, as Postgres does


@pytest.mark.parametrize("hours,invited,bps", [
    (0, False, 2500), (19.5, False, 2500), (20, False, 2000), (99, False, 2000), (100, False, 1500),
    (0, True, 1000), (500, True, 1000),
])
def test_commission_tiers(hours, invited, bps):
    assert ledger.commission_bps(hours, invited) == bps


def test_tiers_can_come_from_the_country():
    tiers = [(0, 3000), (10, 1000)]
    assert ledger.commission_bps(5, False, tiers) == 3000
    assert ledger.commission_bps(10, False, tiers) == 1000


def test_a_release_matches_the_database():
    # db/test/test_academy.py: ₦6,000 at 25% with 7.5% VAT inside the commission.
    assert ledger.split(600000, 2500, 750) == {"coach": 450000, "revenue": 139535, "vat": 10465}


@pytest.mark.parametrize("amount", [1, 99, 250001, 600000, 987654321])
@pytest.mark.parametrize("bps", [1000, 1500, 2000, 2500])
@pytest.mark.parametrize("vat", [0, 750, 1500])
def test_a_release_always_adds_up(amount, bps, vat):
    parts = ledger.split(amount, bps, vat)
    assert sum(parts.values()) == amount
    assert min(parts.values()) >= 0
