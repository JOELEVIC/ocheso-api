"""The Ocheso Index (core/academy/index.py): weights, evidence, confidence,
levels and pools."""

from __future__ import annotations

from academy.index import Source, coach_eligible, compute, level_of, pool_of, weight_of


def test_levels():
    assert level_of(0) == 1
    assert level_of(799) == 1
    assert level_of(800) == 2
    assert level_of(1599) == 5
    assert level_of(1600) == 6
    assert level_of(2399) == 9
    assert level_of(2400) == 10
    assert level_of(2850) == 10


def test_pools():
    assert pool_of(60, 0) == "bullet"
    assert pool_of(120, 1) == "bullet"      # 160 s
    assert pool_of(120, 2) == "blitz"       # 200 s
    assert pool_of(180, 0) == "blitz"
    assert pool_of(300, 3) == "blitz"       # 420 s
    assert pool_of(600, 0) == "rapid"
    assert pool_of(600, 5) == "rapid"       # 800 s
    assert pool_of(900, 10) == "rapid"      # 1,300 s
    assert pool_of(900, 15) == "classical"  # 1,500 s
    assert pool_of(1500, 0) == "classical"


def test_not_enough_games_doesnt_count():
    assert weight_of(Source("lichess", "rapid", 1800, games=19)) is None
    assert weight_of(Source("lichess", "rapid", 1800, games=20)) == 0.4
    assert weight_of(Source("chesscom", "bullet", 1800, games=500)) is None   # no bullet row
    assert weight_of(Source("ocheso", "rapid", 1700, rd=110)) is None
    assert abs(weight_of(Source("ocheso", "rapid", 1700, rd=70)) - 0.7 * 0.8) < 1e-9


def test_single_lichess_is_low_confidence():
    idx = compute([Source("lichess", "rapid", 2000, games=300)])
    assert idx.value == 1800
    assert idx.confidence == "low"
    assert idx.level == 7


def test_fide_is_high_and_dominates():
    idx = compute([Source("fide", "classical", 1700),
                   Source("lichess", "blitz", 2300, games=900)])
    assert idx.confidence == "high"
    # (1.0*1700 + 0.25*2070) / 1.25 = 1774
    assert idx.value == 1774


def test_two_online_sources_are_medium():
    idx = compute([Source("lichess", "rapid", 1900, games=100),
                   Source("chesscom", "rapid", 1600, games=100)])
    assert idx.confidence == "medium"
    assert idx.value == round((0.4 * 1710 + 0.4 * 1720) / 0.8)


def test_nothing_counts_is_none():
    assert compute([]) is None
    assert compute([Source("lichess", "rapid", 1900, games=3)]) is None


def test_coach_bar():
    assert not coach_eligible(compute([Source("lichess", "rapid", 2000, games=300)]))   # low confidence
    assert coach_eligible(compute([Source("fide", "classical", 1650)]))
    assert not coach_eligible(compute([Source("fide", "classical", 1550)]))
