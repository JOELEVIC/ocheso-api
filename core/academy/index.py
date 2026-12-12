"""
The Ocheso Index and Levels (spec §3.4): every rating a player has proven,
mapped onto one FIDE-like scale and averaged by how much each one says.

private.compute_index in db/academy.sql is the database's copy; the table
below is seeded there as index_tables version 1, and tests/test_index.py plus
db/test/test_academy.py check that both give the same answers.

Version 1 is PROVISIONAL (decision 7, 2026-12-12): set by staff from public
comparisons of Lichess, Chess.com and FIDE ratings, to be refitted by least
squares once 200 players hold two verified sources (tools/fit_index.py).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

TABLE_VERSION = 1

# (system, pool) -> (a, b, weight): index = a + b * rating.
TABLE_V1: dict[tuple[str, str], tuple[float, float, float]] = {
    ("fide", "classical"): (0.0, 1.0, 1.0),
    ("fide", "rapid"): (0.0, 1.0, 0.6),
    ("fide", "blitz"): (0.0, 1.0, 0.6),
    ("lichess", "classical"): (50.0, 0.9, 0.4),
    ("lichess", "rapid"): (0.0, 0.9, 0.4),
    ("lichess", "blitz"): (0.0, 0.9, 0.25),
    ("chesscom", "rapid"): (600.0, 0.7, 0.4),
    ("chesscom", "blitz"): (800.0, 0.6, 0.25),
    ("ocheso", "classical"): (0.0, 1.0, 0.7),
    ("ocheso", "rapid"): (0.0, 1.0, 0.7),
}

# Enough evidence for a source to count.
MIN_GAMES = {"lichess": 20, "chesscom": 20}
OCHESO_MAX_RD = 110.0

# Levels 1-10: under 800, then 200-point bands, 2400 and above.
LEVEL_FLOORS = [0, 800, 1000, 1200, 1400, 1600, 1800, 2000, 2200, 2400]

COACH_MIN_INDEX = 1600


@dataclass(frozen=True)
class Source:
    system: str            # fide | lichess | chesscom | ocheso
    pool: str              # classical | rapid | blitz
    rating: float
    games: Optional[int] = None   # lichess, chesscom
    rd: Optional[float] = None    # ocheso


@dataclass(frozen=True)
class Index:
    value: int
    confidence: str        # low | medium | high
    level: int
    sources: list[dict]


def level_of(value: float) -> int:
    level = 1
    for i, floor in enumerate(LEVEL_FLOORS):
        if value >= floor:
            level = i + 1
    return level


def weight_of(src: Source, table: dict = TABLE_V1) -> Optional[float]:
    """The weight a source carries, or None if it doesn't count."""
    row = table.get((src.system, src.pool))
    if row is None or src.rating is None or src.rating <= 0:
        return None
    if src.system in MIN_GAMES and (src.games or 0) < MIN_GAMES[src.system]:
        return None
    if src.system == "ocheso":
        if src.rd is None or src.rd >= OCHESO_MAX_RD:
            return None
        return row[2] * (1.0 - src.rd / 350.0)
    return row[2]


def compute(sources: list[Source], table: dict = TABLE_V1) -> Optional[Index]:
    used = []
    total_w = 0.0
    total = 0.0
    fide = False
    for src in sources:
        w = weight_of(src, table)
        if w is None:
            continue
        a, b, _ = table[(src.system, src.pool)]
        mapped = a + b * src.rating
        used.append({"system": src.system, "pool": src.pool, "rating": round(src.rating),
                     "mapped": round(mapped), "weight": round(w, 3)})
        total_w += w
        total += w * mapped
        fide = fide or src.system == "fide"
    if total_w <= 0:
        return None
    value = round(total / total_w)
    if fide or total_w >= 1.2:
        confidence = "high"
    elif total_w >= 0.5:
        confidence = "medium"
    else:
        confidence = "low"
    return Index(value, confidence, level_of(value), used)


def coach_eligible(index: Optional[Index]) -> bool:
    return index is not None and index.value >= COACH_MIN_INDEX and index.confidence in ("medium", "high")


def pool_of(base_s: int, inc_s: int) -> str:
    """A game's pool from its estimated duration (Lichess's boundaries)."""
    est = base_s + 40 * inc_s
    if est < 180:
        return "bullet"
    if est < 480:
        return "blitz"
    if est < 1500:
        return "rapid"
    return "classical"
