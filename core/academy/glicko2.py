"""
Glicko-2, the reference implementation (spec §3.4).

private.glicko2_update in db/academy.sql does the same arithmetic in SQL, and
tests/test_glicko2.py holds the two together: Glickman's worked example for
this file, then 1,000 random games where both must agree to 0.01.

Ocheso rates one game at a time, as Lichess does: each game is its own rating
period. Between games the deviation grows back with idle time, Glicko-1 style,
by C_PER_DAY, chosen so a player at RD 50 returns to 350 in about a year:
    350² = 50² + c² · 365  →  c ≈ 18.13
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

TAU = 0.75
EPSILON = 1e-6
SCALE = 173.7178
START_RATING = 1500.0
START_RD = 350.0
START_VOL = 0.06
MAX_RD = 350.0
MIN_RD = 30.0
C_PER_DAY = math.sqrt((MAX_RD ** 2 - 50.0 ** 2) / 365.0)


@dataclass(frozen=True)
class Rating:
    rating: float = START_RATING
    rd: float = START_RD
    vol: float = START_VOL


def idle_rd(rd: float, days_idle: float) -> float:
    """The deviation after `days_idle` days without a rated game."""
    if days_idle <= 0:
        return rd
    return min(MAX_RD, math.sqrt(rd * rd + C_PER_DAY * C_PER_DAY * days_idle))


def _g(phi: float) -> float:
    return 1.0 / math.sqrt(1.0 + 3.0 * phi * phi / (math.pi * math.pi))


def _e(mu: float, mu_j: float, phi_j: float) -> float:
    return 1.0 / (1.0 + math.exp(-_g(phi_j) * (mu - mu_j)))


def period(player: Rating, games: Iterable[tuple[float, float, float]]) -> Rating:
    """One rating period (Glickman, "Example of the Glicko-2 system", 2013).
    `games`: (opponent rating, opponent RD, score) with score 1, 0.5 or 0."""
    games = list(games)
    mu = (player.rating - START_RATING) / SCALE
    phi = player.rd / SCALE
    sigma = player.vol
    if not games:
        phi_star = math.sqrt(phi * phi + sigma * sigma)
        return Rating(player.rating, min(MAX_RD, phi_star * SCALE), sigma)

    v_inv = 0.0
    delta_sum = 0.0
    for opp_r, opp_rd, score in games:
        mu_j = (opp_r - START_RATING) / SCALE
        phi_j = opp_rd / SCALE
        g = _g(phi_j)
        e = _e(mu, mu_j, phi_j)
        v_inv += g * g * e * (1.0 - e)
        delta_sum += g * (score - e)
    v = 1.0 / v_inv
    delta = v * delta_sum

    # Step 5: the new volatility, by the Illinois algorithm.
    a = math.log(sigma * sigma)

    def f(x: float) -> float:
        ex = math.exp(x)
        num = ex * (delta * delta - phi * phi - v - ex)
        den = 2.0 * (phi * phi + v + ex) ** 2
        return num / den - (x - a) / (TAU * TAU)

    big_a = a
    if delta * delta > phi * phi + v:
        big_b = math.log(delta * delta - phi * phi - v)
    else:
        k = 1
        while f(a - k * TAU) < 0:
            k += 1
        big_b = a - k * TAU
    f_a = f(big_a)
    f_b = f(big_b)
    while abs(big_b - big_a) > EPSILON:
        big_c = big_a + (big_a - big_b) * f_a / (f_b - f_a)
        f_c = f(big_c)
        if f_c * f_b <= 0:
            big_a, f_a = big_b, f_b
        else:
            f_a = f_a / 2.0
        big_b, f_b = big_c, f_c
    new_sigma = math.exp(big_a / 2.0)

    phi_star = math.sqrt(phi * phi + new_sigma * new_sigma)
    new_phi = 1.0 / math.sqrt(1.0 / (phi_star * phi_star) + 1.0 / v)
    new_mu = mu + new_phi * new_phi * delta_sum
    return Rating(new_mu * SCALE + START_RATING, new_phi * SCALE, new_sigma)


def update(r: float, rd: float, vol: float, opp_r: float, opp_rd: float,
           score: float, days_idle: float = 0.0) -> Rating:
    """One rated game, as private.glicko2_update does it: both deviations first
    grow with their idle days, then one period with one game. The result's RD is
    kept between MIN_RD and MAX_RD."""
    out = period(Rating(r, idle_rd(rd, days_idle), vol), [(opp_r, opp_rd, score)])
    return Rating(out.rating, max(MIN_RD, min(MAX_RD, out.rd)), out.vol)
