#!/usr/bin/env python3
"""
Builds db/train_blind.sql (Blind Board's thirty levels) and the site's
recall.json (positions for the daily memory test).

    python tools/build_blind_board.py --cache /some/scratch/dir [--recall ../ocheso-site/public/train/recall.json]

Same sources and cache as tools/build_train_content.py, which must run first:
no position is used in two rooms.

Six stages. Each level turns one dial: how much is still shown, and how much
has to happen in the head before the answer.
  hold    pieces are shown, then vanish
  board   no pieces at all: the squares themselves
  ahead   the board stays as it was; the moves come in notation
  carry   look, the pieces vanish, and then the moves come
  words   no pieces are ever shown, only a list of where they stand
  dark    a real game from move one, on an empty board

Two kinds of round. A `win` is a puzzle: play the winning move. Every other
round asks about the picture itself (payload.asks), so someone who fails can
tell a faded picture from a missed tactic:
  spot    tap where a piece stands           what    name what stands on a square
  gone    one piece is missing: where?       moved   one piece has moved: which?
  attack  tap every piece that attacks it    loose   tap the piece nobody protects
  colour  is this square light or dark       reach   can this piece get there in one move
  cross   where a line and a file meet       hops    fewest knight moves between two squares
  jumps   tap everywhere a knight can go
  rebuild put every piece back
The key has one answer a question (several squares run together: "c3f6"), or
for `rebuild` one entry a piece ("wkg1"). `allow` answers may be wrong.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import defaultdict
from pathlib import Path

import chess

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_train_content import OUT as CONTENT, PER_LEVEL, game_id, games, line_item, pieces, puzzles, quote  # noqa: E402

OUT = CONTENT.with_name("train_blind.sql")
W = "win"
# rounds: what the six are. "3" is three questions about one position.
LEVELS = [
    dict(mode="hold", men=(4, 5), rounds=["1", "gone", "1", "moved", "rebuild", W], rating=(400, 1000), short=True),
    dict(mode="hold", men=(5, 6), rounds=["2", "gone", "moved", "rebuild", W, W], rating=(400, 1100)),
    dict(mode="hold", men=(7, 8), rounds=["2", "moved", "2", "rebuild", W, W], rating=(400, 1200)),
    dict(mode="hold", men=(9, 10), rounds=["2", "gone", "3", "rebuild", W, W], rating=(400, 1300)),
    dict(mode="hold", men=(11, 13), rounds=["3", "moved", "3", "rebuild", "rebuild", W], rating=(400, 1400), allow=1),
    dict(mode="hold", men=(15, 18), rounds=["3", "gone", "moved", "rebuild", "rebuild", W], rating=(400, 1500), allow=2),
    dict(mode="board", quiz=["colour", "reach"]),
    dict(mode="board", quiz=["reach", "cross", "colour"]),
    dict(mode="board", quiz=["hops", "cross", "jumps"]),
    dict(mode="ahead", lead=(2, 2), men=(12, 32), rounds=["2", "2", "2", W, W, W], rating=(400, 900), short=True),
    dict(mode="ahead", lead=(3, 3), men=(12, 32), rounds=["2", "2", "2", W, W, W], rating=(500, 1100)),
    dict(mode="ahead", lead=(5, 5), men=(12, 32), rounds=["2", "3", "3", W, W, W], rating=(600, 1300)),
    dict(mode="ahead", lead=(7, 7), men=(12, 32), rounds=["3", "3", W, W, W, W], rating=(700, 1500)),
    dict(mode="ahead", lead=(10, 10), men=(12, 32), rounds=["3", "3", W, W, W, W], rating=(700, 1700)),
    dict(mode="carry", lead=(1, 1), men=(5, 9), rounds=["2", "2", "rebuild", W, W, W], rating=(400, 1300), short=True),
    dict(mode="carry", lead=(2, 2), men=(7, 11), rounds=["2", "2", "rebuild", W, W, W], rating=(400, 1400)),
    dict(mode="carry", lead=(4, 4), men=(8, 13), rounds=["3", "3", "rebuild", W, W, W], rating=(400, 1500), allow=1),
    dict(mode="carry", lead=(6, 6), men=(10, 16), rounds=["3", "3", "rebuild", W, W, W], rating=(400, 1700), allow=1),
    dict(mode="carry", lead=(8, 8), men=(11, 20), rounds=["3", "3", "rebuild", W, W, W], rating=(400, 1800), allow=2),
    dict(mode="words", men=(5, 6), rounds=["1", "1", W, W, W, W], rating=(400, 1500), short=True),
    dict(mode="words", men=(7, 7), rounds=["1", "1", W, W, W, W], rating=(400, 1600)),
    dict(mode="words", men=(8, 9), rounds=["2", "2", W, W, W, W], rating=(400, 1700)),
    dict(mode="words", men=(10, 12), rounds=["2", "2", W, W, W, W], rating=(500, 1900)),
    dict(mode="dark", lead=(8, 14), men=(20, 32), rounds=["2", "2", "2", W, W, W], rating=(400, 1700), short=True),
    dict(mode="dark", lead=(15, 18), men=(18, 32), rounds=["3", "3", W, W, W, W], rating=(400, 1700)),
    dict(mode="dark", lead=(19, 22), men=(16, 32), rounds=["3", "3", W, W, W, W], rating=(400, 1800)),
    dict(mode="dark", lead=(23, 27), men=(16, 32), rounds=["3", "3", W, W, W, W], rating=(400, 1900)),
    dict(mode="dark", lead=(28, 34), men=(14, 32), rounds=["3", "3", W, W, W, W], rating=(400, 2100)),
    dict(mode="dark", lead=(35, 44), men=(12, 32), rounds=["3", "3", W, W, W, W], rating=(400, 2300)),
    dict(mode="dark", lead=(45, 64), men=(8, 32), rounds=["3", "3", W, W, W, W], rating=(400, 2600)),
]
QUIZ = 5  # questions a round in `board`

code = lambda p: ("w" if p.color else "b") + p.symbol().lower()  # noqa: E731
sq = chess.square_name


def shuffled(rng: random.Random, xs) -> list:
    out = list(xs)
    rng.shuffle(out)
    return out


def board_only(b: chess.Board) -> str:
    return f"{b.board_fen()} w - - 0 1"


# ---- Questions about a position ----------------------------------------------
def spot(b, start, rng):
    kinds = shuffled(rng, sorted({code(p) for p in b.piece_map().values() if p.piece_type != chess.PAWN or
                                  len(b.pieces(chess.PAWN, p.color)) <= 2}))
    for k in kinds:
        at = sorted(sq(s) for s, p in b.piece_map().items() if code(p) == k)
        was = start and sorted(sq(s) for s, p in start.piece_map().items() if code(p) == k)
        if len(at) <= 2 and at != was:
            return {"ask": "spot", "piece": k, "n": len(at)}, "".join(at)
    return None


def what(b, start, rng):
    # A quarter of the answers are "nothing", so that is never the safe guess.
    # With moves in between, most of the rest are squares the moves changed.
    here = [s for s in chess.SQUARES if b.piece_at(s)]
    left = [s for s in chess.SQUARES if not b.piece_at(s) and (
        start.piece_at(s) if start else any(b.piece_at(t) for t in chess.SquareSet(chess.BB_KING_ATTACKS[s])))]
    came = [s for s in here if start and start.piece_at(s) != b.piece_at(s)]
    roll = rng.random()
    groups = [left, came, here] if roll < 0.25 else [came, here, left] if roll < 0.75 else [here, came, left]
    for s in [s for g in groups for s in shuffled(rng, g)]:
        p = b.piece_at(s)
        right = code(p) if p else "none"
        others = shuffled(rng, sorted({code(x) for x in b.piece_map().values()} - {right}))
        if start is not None and start.piece_at(s) and code(start.piece_at(s)) in others:  # the stale picture is the tempting one
            others.sort(key=lambda c: c != code(start.piece_at(s)))
        options = [right, *others[:2], *([] if right == "none" else ["none"]), *others[2:3]][:4]
        return {"ask": "what", "square": sq(s), "options": sorted(options)}, right
    return None


def attack(b, start, rng):
    for s in shuffled(rng, chess.SQUARES):
        for side in shuffled(rng, (True, False)):
            p = b.piece_at(s)
            if p and p.color == side:
                continue
            by = sorted(sq(a) for a in b.attackers(side, s))
            if not 1 <= len(by) <= 2 or (not p and s not in chess.SquareSet(chess.BB_CENTER | chess.BB_RANK_7 | chess.BB_RANK_2)):
                continue
            if all(b.piece_at(chess.parse_square(a)).piece_type == chess.PAWN for a in by):
                continue
            if start is not None and by == sorted(sq(a) for a in start.attackers(side, s)):
                continue
            return {"ask": "attack", "square": sq(s), "side": "w" if side else "b", "n": len(by)}, "".join(by)
    return None


def loose(b, start, rng):
    for side in shuffled(rng, (True, False)):
        men = [s for s, p in b.piece_map().items() if p.color == side and p.piece_type not in (chess.PAWN, chess.KING)]
        free = [s for s in men if not b.attackers(side, s)]
        if len(men) >= 2 and len(free) == 1:
            return {"ask": "loose", "side": "w" if side else "b", "n": 1}, sq(free[0])
    return None


def differs(b, how, rng):
    for s in shuffled(rng, [s for s, p in b.piece_map().items() if p.piece_type != chess.KING]):
        p, c = b.piece_at(s), b.copy(stack=False)
        c.remove_piece_at(s)
        if how == "gone":
            return {"ask": "gone", "shown": board_only(c), "n": 1}, sq(s)
        # Somewhere this kind of piece could stand, two squares off at most: near enough to doubt.
        near = [t for t in chess.SQUARES if not b.piece_at(t) and chess.square_distance(s, t) <= 2
                and not (p.piece_type == chess.PAWN and chess.square_rank(t) in (0, 7))]
        if near:
            t = rng.choice(near)
            c.set_piece_at(t, p)
            return {"ask": "moved", "shown": board_only(c), "n": 1}, sq(t)
    return None


def questions(b, start, count, mode, rng) -> tuple[list[dict], list[str]] | None:
    """`count` different questions about where everything stands now."""
    if mode == "words":  # the list is on show, so asking where things stand proves nothing
        makers = shuffled(rng, [attack, loose])
    else:
        makers = shuffled(rng, [spot, what]) + shuffled(rng, [attack, loose, spot])
    asks, key, seen = [], [], set()
    for make in makers * 3:
        got = make(b, start, rng)
        if not got:
            continue
        mark = (got[0]["ask"], got[0].get("piece"), got[0].get("square"), got[0].get("side"))
        if mark in seen:
            continue
        seen.add(mark)
        asks.append(got[0])
        key.append(got[1])
        if len(asks) == count:
            return asks, key
    return None


# ---- Questions about the squares ---------------------------------------------
KNIGHT = [[-1] * 64 for _ in range(64)]
for a in range(64):
    KNIGHT[a][a], edge = 0, [a]
    while edge:
        edge = [t for s in edge for t in chess.SquareSet(chess.BB_KNIGHT_ATTACKS[s]) if KNIGHT[a][t] < 0
                and (KNIGHT[a].__setitem__(t, KNIGHT[a][s] + 1) or True)]


def quiz(kind: str, rng: random.Random) -> tuple[dict, str]:
    a = rng.randrange(64)
    if kind == "colour":
        light = bool(chess.BB_LIGHT_SQUARES & chess.BB_SQUARES[a])
        return {"ask": "colour", "square": sq(a), "options": ["light", "dark"]}, "light" if light else "dark"
    if kind == "reach":
        piece = rng.choice("bbnr" if rng.random() < 0.9 else "q")
        t = chess.PIECE_SYMBOLS.index(piece)
        b = chess.Board(None)
        b.set_piece_at(a, chess.Piece(t, True))
        to = set(b.attacks(a))
        yes = rng.random() < 0.5
        far = [s for s in chess.SQUARES if s != a and (s in to) == yes and chess.square_distance(s, a) <= (3 if piece == "n" else 7)
               and (piece == "n" or chess.square_distance(s, a) >= 2)
               # A "no" must be a near miss, or the answer is free.
               and (yes or piece != "b" or abs(abs(chess.square_file(s) - chess.square_file(a)) - abs(chess.square_rank(s) - chess.square_rank(a))) == 1)
               and (yes or piece != "r" or min(abs(chess.square_file(s) - chess.square_file(a)), abs(chess.square_rank(s) - chess.square_rank(a))) == 1)]
        return {"ask": "reach", "piece": piece, "square": sq(a), "to": sq(rng.choice(far)), "options": ["yes", "no"]}, "yes" if yes else "no"
    if kind == "cross":
        while True:
            a, f = rng.randrange(64), rng.randrange(8)
            b = chess.Board(None)
            b.set_piece_at(a, chess.Piece(chess.BISHOP, True))
            on = [s for s in b.attacks(a) if chess.square_file(s) == f]
            if len(on) != 2 and on and chess.square_distance(on[0], a) >= 2:
                right = chess.square_rank(on[0])
                wrong = [r for r in range(8) if r != right and abs(r - right) <= 3]
                options = [sq(chess.square(f, r)) for r in [right, *rng.sample(wrong, 3)]]
                return {"ask": "cross", "square": sq(a), "file": "abcdefgh"[f], "options": sorted(options)}, sq(on[0])
    if kind == "hops":
        want = rng.choice([1, 2, 2, 3, 3, 4])
        while True:
            a, t = rng.randrange(64), rng.randrange(64)
            if KNIGHT[a][t] == want:
                return {"ask": "hops", "square": sq(a), "to": sq(t), "options": ["1", "2", "3", "4"]}, str(want)
    at = sorted(sq(s) for s in chess.SquareSet(chess.BB_KNIGHT_ATTACKS[a]))
    return {"ask": "jumps", "square": sq(a), "n": len(at)}, "".join(at)


def quiz_round(level: int, i: int, kinds: list[str], rng) -> dict:
    asks, key, seen = [], [], set()
    while len(asks) < QUIZ:
        # The last kind closes a round (jumps takes the longest, so once a round).
        kind = kinds[len(asks) % len(kinds)] if "jumps" not in kinds else ("jumps" if len(asks) == QUIZ - 1 else kinds[len(asks) % 2])
        q, a = quiz(kind, rng)
        mark = json.dumps({k: v for k, v in q.items() if k != "options"}, sort_keys=True)
        if mark not in seen:
            seen.add(mark)
            asks.append(q)
            key.append(a)
    return {"id": f"q{level}-{i}", "key": key, "payload": {
        "mode": "board", "fen": "8/8/8/8/8/8/8/8 w - - 0 1", "last": "", "san": [], "asks": asks, "allow": 1}}


# ---- Building ------------------------------------------------------------------
class Pool:
    """Every position a puzzle or its game offers, and what has been used."""

    def __init__(self, cache: Path):
        pool = puzzles(cache)
        taken = set(re.findall(r"^\('(?:sh|ma|en|ho)-(\w+)'", CONTENT.read_text(), re.M))
        self.all = [(p, line_item(p)) for p in sorted((p for band in pool.values() for p in band),
                                                      key=lambda p: (-p["NbPlays"], p["PuzzleId"])) if p["PuzzleId"] not in taken]
        self.all = [(p, i, pieces(i["payload"]["fen"])) for p, i in self.all if i]
        # Winning, short, and nothing to promote: the answer is two squares.
        self.wins = [c for c in self.all if len(c[0]["Moves"].split()) <= 4 and all(len(m) == 4 for m in c[0]["Moves"].split())
                     and set(c[0]["Themes"]) & {"mate", "crushing"}]
        want = {game_id(p) for p, _, men in self.wins}
        have: dict[str, list[str]] = {}
        for f in ("games", "blind", "blind2"):
            if (cache / f"{f}.ndjson").exists() or f == "blind2":
                missing = sorted(want - set(have))
                # A long game is needed for the last levels, and few are cached.
                late = [game_id(p) for p, _, _ in self.wins if int(p["FEN"].split()[5]) >= 17 and game_id(p) in missing]
                for g in games(cache, sorted(set(late))[:900], f):
                    if g.get("variant") == "standard" and not g.get("initialFen"):
                        have[g["id"]] = g["moves"].split()
        self.games, self.used = have, set()

    def path(self, p: dict, item: dict):
        """The real game up to the puzzle: every position, move and name."""
        b, fens, ucis, sans = chess.Board(), [chess.STARTING_FEN], [], []
        goal = item["payload"]["fen"].split(" ")[:2]
        for san in self.games.get(game_id(p), []):
            ucis.append(b.push_san(san).uci())
            sans.append(san)
            fens.append(b.fen())
            if b.fen().split(" ")[:2] == goal:
                return fens, ucis, sans
        return None


def leads(pool: Pool, p, item, spec, is_win: bool) -> dict | None:
    if "lead" not in spec:
        return {"start": item["payload"]["fen"], "lead": [], "leadSan": []}
    dark = spec["mode"] == "dark"
    lo, hi = spec["lead"]
    if dark and not lo - 2 <= int(p["FEN"].split()[5]) * 2 <= hi + 2:
        return None
    path = pool.path(p, item)
    if not path:
        return None
    fens, ucis, sans = path
    n = len(ucis) if dark else lo
    if not lo <= n <= min(hi, len(ucis)):
        return None
    start = fens[len(ucis) - n]
    if is_win and not dark:  # the answer must not be playable already: the moves have to matter
        was, now = chess.Board(start), chess.Board(item["payload"]["fen"])
        was.turn = now.turn
        first = chess.Move.from_uci(item["key"][0])
        if first in was.pseudo_legal_moves and was.piece_at(first.to_square) == now.piece_at(first.to_square):
            return None
    return {"start": start, "lead": ucis[len(ucis) - n:], "leadSan": sans[len(ucis) - n:]}


def fill(pool: Pool, n: int, spec: dict, rng: random.Random) -> list[dict]:
    out: list[dict | None] = [None] * PER_LEVEL
    lo, hi = spec["men"]
    # Wins first: they are scarcer than positions to ask about.
    for i in sorted(range(PER_LEVEL), key=lambda i: spec["rounds"][i] != W):
        kind = spec["rounds"][i]
        cands = pool.wins if kind == W else pool.all
        if kind == W and spec.get("short"):
            cands = sorted(cands, key=lambda c: len(c[1]["key"]))
        for p, item, men in cands:
            if p["PuzzleId"] in pool.used or not lo <= men <= hi or (kind == W and not spec["rating"][0] <= p["Rating"] <= spec["rating"][1]):
                continue
            extra = leads(pool, p, item, spec, kind == W)
            if not extra:
                continue
            base = {"mode": spec["mode"], **extra}
            if kind == W:
                got = {**item, "payload": {**base, **item["payload"]}}
            else:
                b = chess.Board(item["payload"]["fen"])
                start = chess.Board(extra["start"]) if extra["lead"] and spec["mode"] in ("ahead", "carry") else None
                if start is None and spec["mode"] == "dark":
                    start = chess.Board()
                if kind == "rebuild":
                    asks, key = [{"ask": "rebuild", "n": men}], sorted(code(x) + sq(s) for s, x in b.piece_map().items())
                elif kind in ("gone", "moved"):
                    one = differs(b, kind, rng)
                    asks, key = [one[0]], [one[1]]
                else:
                    many = questions(b, start, int(kind), spec["mode"], rng)
                    if not many:
                        continue
                    asks, key = many
                got = {"id": item["id"], "rating": 0, "key": key, "payload": {
                    **base, "fen": item["payload"]["fen"], "last": "", "san": [], "url": item["payload"]["url"], "asks": asks,
                    **({"allow": spec["allow"]} if kind == "rebuild" and spec.get("allow") else {})}}
            pool.used.add(p["PuzzleId"])
            out[i] = got
            break
        if not out[i]:
            raise SystemExit(f"level {n}: nothing left for a {kind} round")
    # Wins easiest first, questions in the order the level lists them.
    wins = iter(sorted((o for o, k in zip(out, spec["rounds"]) if k == W), key=lambda o: (len(o["key"]), o["rating"])))
    return [next(wins) if k == W else o for o, k in zip(out, spec["rounds"])]


def recall(cache: Path, rng: random.Random) -> dict[int, list[str]]:
    """Twelve positions for every number of pieces, each from a different game."""
    out: dict[int, list[str]] = defaultdict(list)
    found = games(cache, [], "games")
    rng.shuffle(found)
    for g in found:
        if g.get("variant") != "standard" or g.get("initialFen"):
            continue
        b, last = chess.Board(), 32
        spots: dict[int, str] = {}
        for san in g["moves"].split():
            b.push_san(san)
            men = len(b.piece_map())
            if men < last and 3 <= men <= 28:
                spots[men] = b.board_fen()
            last = men
        open_ = [m for m in spots if len(out[m]) < 12]
        if open_:
            m = min(open_, key=lambda m: (len(out[m]), m))
            out[m].append(spots[m])
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--recall", type=Path)
    args = ap.parse_args()
    pool = Pool(args.cache)
    print(len(pool.wins), "winning positions,", len(pool.all), "in all,", len(pool.games), "games")
    done: dict[int, list[dict]] = {}
    order = ["dark", "carry", "words", "hold", "ahead", "board"]  # scarcest first
    for n in sorted(range(1, len(LEVELS) + 1), key=lambda n: (order.index(LEVELS[n - 1]["mode"]), -n)):
        spec, rng = LEVELS[n - 1], random.Random(f"ocheso-blind-{n}")
        done[n] = [quiz_round(n, i, spec["quiz"], rng) for i in range(PER_LEVEL)] if spec["mode"] == "board" else fill(pool, n, spec, rng)
    rows = []
    for n in range(1, len(LEVELS) + 1):
        for pos, item in enumerate(done[n], 1):
            payload = json.dumps(item["payload"], separators=(",", ":"))
            rows.append(f"({quote('bl-' + item['id'])},'blind',{n},{pos},{quote(payload)},'{{{','.join(item['key'])}}}')")
        print(n, LEVELS[n - 1]["mode"], [len(i["payload"].get("lead", [])) for i in done[n]],
              [i["payload"].get("asks") and [a["ask"] for a in i["payload"]["asks"]] for i in done[n]][:3])
    OUT.write_text(
        "-- Generated by tools/build_blind_board.py. Do not edit by hand.\n"
        "-- Positions from the Lichess open database (CC0, https://database.lichess.org).\n"
        "-- Idempotent: replaces Blind Board's rounds; people's results are kept (they\n"
        "-- name a level, not a position).\n"
        "delete from public.train_items where room = 'blind';\n"
        "insert into public.train_items (id, room, level, pos, payload, key) values\n" + ",\n".join(rows) + ";\n")
    print("wrote", OUT, len(rows), "rounds,", OUT.stat().st_size // 1024, "KB")
    if args.recall:
        found = recall(args.cache, random.Random("ocheso-recall"))
        short = [m for m in range(3, 29) if len(found[m]) < 12]
        if short:
            raise SystemExit(f"recall: too few positions with {short} pieces")
        args.recall.parent.mkdir(parents=True, exist_ok=True)
        args.recall.write_text(json.dumps({str(m): found[m] for m in sorted(found)}, separators=(",", ":")))
        print("wrote", args.recall, args.recall.stat().st_size // 1024, "KB")


if __name__ == "__main__":
    main()
