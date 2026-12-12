"""Glicko-2 (core/academy/glicko2.py): Glickman's worked example, the idle
rule, and the bounds. The SQL copy is checked against this file by
db/test/test_academy.py (1,000 random games, to 0.01)."""

from __future__ import annotations

import math
import random

from academy import glicko2 as g2


def test_glickman_worked_example():
    # Glickman, "Example of the Glicko-2 system" (2013), with tau = 0.5.
    old = g2.TAU
    g2.TAU = 0.5
    try:
        out = g2.period(g2.Rating(1500, 200, 0.06), [(1400, 30, 1), (1550, 100, 0), (1700, 300, 0)])
    finally:
        g2.TAU = old
    assert abs(out.rating - 1464.06) < 0.01
    assert abs(out.rd - 151.52) < 0.01
    assert abs(out.vol - 0.05999) < 0.00001


def test_idle_rd_grows_to_a_year():
    assert g2.idle_rd(50, 0) == 50
    assert abs(g2.idle_rd(50, 365) - 350) < 0.01
    assert g2.idle_rd(50, 3000) == 350
    assert g2.idle_rd(100, 30) > 100


def test_win_raises_loss_lowers_draw_between():
    w = g2.update(1500, 200, 0.06, 1500, 200, 1)
    d = g2.update(1500, 200, 0.06, 1500, 200, 0.5)
    lo = g2.update(1500, 200, 0.06, 1500, 200, 0)
    assert w.rating > d.rating > lo.rating
    assert abs(d.rating - 1500) < 0.01
    assert abs((w.rating - 1500) + (lo.rating - 1500)) < 0.01


def test_bounds_and_finite():
    rnd = random.Random(7)
    for _ in range(2000):
        out = g2.update(rnd.uniform(400, 2800), rnd.uniform(30, 350), rnd.uniform(0.03, 0.09),
                        rnd.uniform(400, 2800), rnd.uniform(30, 350), rnd.choice([0, 0.5, 1]),
                        rnd.uniform(0, 400))
        assert g2.MIN_RD <= out.rd <= g2.MAX_RD
        assert math.isfinite(out.rating) and math.isfinite(out.vol) and out.vol > 0


def test_upset_moves_more_than_expected_result():
    upset = g2.update(1400, 80, 0.06, 1900, 80, 1)
    expected = g2.update(1900, 80, 0.06, 1400, 80, 1)
    assert upset.rating - 1400 > expected.rating - 1900
