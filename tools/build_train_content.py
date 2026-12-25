#!/usr/bin/env python3
"""
Builds db/train_content.sql: the positions behind Train's rooms.

    python tools/build_train_content.py --cache /some/scratch/dir --stockfish stockfish

Source: Lichess's open database, released under CC0 (https://database.lichess.org):
puzzles with their solutions and ratings, read through the Hugging Face copy
(Lichess/chess-puzzles), and the games those puzzles came from, with Lichess's
own computer analysis, through lichess.org/api/games/export/_ids. No player
names are kept: a position carries only its Lichess link.

Every room gets LEVELS levels (blind: len(BLIND)) of PER_LEVEL positions, easiest first:

  shots    a winning tactic, several moves deep
  mates    checkmate, in 1 to 4; only lines whose last move is the ONLY mate,
           so an answer is right or wrong with no exceptions to explain
  endings  few pieces left, find the way to win or hold
  holds    in trouble: the one move that saves it
  safe     two moves, one of them the blunder that was really played
  replay   five moves from a real game, one of them the slip
  blind    seeing without looking, 20 levels in five stages (BLIND below)

`safe` and `replay` rest on Lichess's stored analysis, so each is checked again
here with a local Stockfish and dropped when the two disagree.

Requests are cached in --cache; a re-run is offline and gives the same file.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from collections import Counter
from pathlib import Path

import chess
import chess.engine
import httpx

LEVELS, PER_LEVEL = 10, 6
BANDS = [(400, 750), (750, 950), (950, 1100), (1100, 1250), (1250, 1400),
         (1400, 1550), (1550, 1700), (1700, 1900), (1900, 2150), (2150, 2600)]
PAGES = 8
HF = "https://datasets-server.huggingface.co/filter"
GAMES = "https://lichess.org/api/games/export/_ids"
OUT = Path(__file__).resolve().parent.parent / "db" / "train_content.sql"


# Blind Board's climb. Each level turns one dial: what is still shown, and how
# much has to happen in the head before the answer.
#   hold    a few pieces: look, they vanish, play the winning move
#   ahead   the board stays as it was; the moves come in notation
#   carry   look, the pieces vanish, and then the moves come
#   words   no pieces are ever shown, only a list of where they stand
#   dark    a real game from move one, on an empty board
# `lead` is how many half-moves are announced; `men` how many pieces. `short` levels open a
# stage, so they take one-move answers where there are any.
BLIND = [
    dict(short=True, mode="hold", men=(4, 5), rating=(400, 1000)),
    dict(mode="hold", men=(6, 7), rating=(400, 1200)),
    dict(mode="hold", men=(8, 9), rating=(400, 1300)),
    dict(short=True, mode="ahead", lead=(2, 2), men=(12, 32), rating=(400, 900)),
    dict(mode="ahead", lead=(3, 3), men=(12, 32), rating=(500, 1100)),
    dict(mode="ahead", lead=(5, 5), men=(12, 32), rating=(600, 1300)),
    dict(mode="ahead", lead=(7, 7), men=(12, 32), rating=(700, 1500)),
    dict(short=True, mode="carry", lead=(1, 1), men=(5, 9), rating=(400, 1300)),
    dict(mode="carry", lead=(2, 2), men=(7, 11), rating=(400, 1400)),
    dict(mode="carry", lead=(4, 4), men=(8, 13), rating=(400, 1500)),
    dict(mode="carry", lead=(6, 6), men=(10, 16), rating=(400, 1700)),
    dict(short=True, mode="words", men=(5, 6), rating=(400, 1500)),
    dict(mode="words", men=(7, 7), rating=(400, 1600)),
    dict(mode="words", men=(8, 9), rating=(400, 1700)),
    dict(mode="words", men=(10, 12), rating=(500, 1900)),
    dict(short=True, mode="dark", lead=(8, 14), men=(20, 32), rating=(400, 1700)),
    dict(mode="dark", lead=(15, 18), men=(18, 32), rating=(400, 1700)),
    dict(mode="dark", lead=(19, 22), men=(16, 32), rating=(400, 1800)),
    dict(mode="dark", lead=(23, 27), men=(16, 32), rating=(400, 1900)),
    dict(mode="dark", lead=(28, 34), men=(14, 32), rating=(500, 2100)),
]


def page_of(cache: Path, band: int, page: int) -> list[dict]:
    f = cache / f"puzzles-{band}-{page}.json"
    if f.exists():
        return json.loads(f.read_text())
    lo, hi = BANDS[band]
    for attempt in range(8):
        try:
            r = httpx.get(HF, timeout=90, params={
                "dataset": "Lichess/chess-puzzles", "config": "default", "split": "train",
                "where": f'"Rating">={lo} AND "Rating"<{hi} AND "Popularity">=92 AND "NbPlays">=400',
                "offset": page * 100, "length": 100})
            if r.status_code == 200:
                rows = [x["row"] for x in r.json()["rows"]]
                f.write_text(json.dumps(rows))
                return rows
            why = f"{r.status_code} {r.text[:120]}"
        except httpx.TransportError as e:
            why = repr(e)
        print(f"band {band} page {page}: {why}; trying again", flush=True)
        time.sleep(5 * (attempt + 1))
    raise SystemExit("the dataset API isn't answering; run again later, the pages so far are cached")


def puzzles(cache: Path) -> dict[int, list[dict]]:
    return {band: [p for page in range(PAGES) for p in page_of(cache, band, page)] for band in range(len(BANDS))}


def games(cache: Path, ids: list[str], name: str = "games") -> list[dict]:
    f = cache / f"{name}.ndjson"
    if not f.exists():
        text = ""
        for i in range(0, len(ids), 300):
            r = httpx.post(GAMES, timeout=180, content=",".join(ids[i:i + 300]),
                           params={"evals": "true", "moves": "true", "clocks": "false", "opening": "false"},
                           headers={"Accept": "application/x-ndjson"})
            r.raise_for_status()
            text += r.text
            time.sleep(3)
        f.write_text(text)
    return [json.loads(line) for line in f.read_text().splitlines() if line.strip()]


def pieces(fen: str) -> int:
    return sum(c.isalpha() for c in fen.split(" ")[0])


def line_item(p: dict) -> dict | None:
    """A Lichess puzzle: the first move is the opponent's, then it alternates."""
    b = chess.Board(p["FEN"])
    moves = p["Moves"].split()
    b.push_uci(moves[0])
    fen, line = b.fen(), moves[1:]
    sans = []
    for i, m in enumerate(line):
        if i == len(line) - 1 and "mate" in p["Themes"]:
            mates = 0
            for x in b.legal_moves:
                b.push(x)
                mates += b.is_checkmate()
                b.pop()
            if mates != 1:
                return None
        sans.append(b.san(chess.Move.from_uci(m)))
        b.push_uci(m)
    return {"id": p["PuzzleId"], "rating": p["Rating"], "key": line[::2],
            "payload": {"fen": fen, "last": moves[0], "line": line, "san": sans,
                        "url": f"https://lichess.org/training/{p['PuzzleId']}"}}


def pick_lines(pool: dict[int, list[dict]], used: set[str]) -> dict[str, dict[int, list[dict]]]:
    def want(room: str, level: int, p: dict) -> bool:
        t, n = set(p["Themes"]), len(p["Moves"].split()) // 2
        count = pieces(p["FEN"])
        if room == "mates":
            return "mate" in t and n <= (1 if level < 2 else 2 if level < 5 else 4)
        if room == "endings":
            return "endgame" in t and "mate" not in t and count <= 14
        if room == "holds":
            return bool(t & {"defensiveMove", "equality"}) and "mate" not in t
        return ("mate" not in t and "endgame" not in t and bool(t & {"crushing", "advantage"})
                and bool(t & {"fork", "pin", "skewer", "discoveredAttack", "hangingPiece", "trappedPiece",
                              "deflection", "attraction", "sacrifice", "intermezzo", "capturingDefender"}))

    out: dict[str, dict[int, list[dict]]] = {}
    # Scarcest first, so the common rooms don't use up the rare positions.
    for room in ("holds", "endings", "mates", "shots"):
        out[room] = {}
        for level in range(LEVELS):
            got: list[dict] = []
            # A level short of its own band borrows from the nearest ones.
            for band in sorted(range(LEVELS), key=lambda b: (abs(b - level), b)):
                for p in sorted(pool[band], key=lambda p: -p["NbPlays"]):
                    if len(got) == PER_LEVEL:
                        break
                    if p["PuzzleId"] in used or not want(room, level, p):
                        continue
                    item = line_item(p)
                    if item:
                        used.add(p["PuzzleId"])
                        got.append(item)
            out[room][level] = sorted(got, key=lambda i: i["rating"])
    return out


def game_id(p: dict) -> str:
    return p["GameId"].split("/")[0].split("#")[0]


def pick_blind(pool: dict[int, list[dict]], cache: Path) -> tuple[dict[int, list[dict]], set[str]]:
    """Blind Board's levels, and the puzzles they use up."""
    cands = []
    for p in sorted((p for band in pool.values() for p in band), key=lambda p: (-p["NbPlays"], p["PuzzleId"])):
        # Winning, short, and nothing to promote: the answer is two squares.
        if (len(p["Moves"].split()) > 4 or any(len(m) > 4 for m in p["Moves"].split())
                or not set(p["Themes"]) & {"mate", "crushing"}):
            continue
        item = line_item(p)
        if item:
            cands.append((p, item, pieces(item["payload"]["fen"])))

    def fits(spec: dict, rating: int, men: int) -> bool:
        return spec["rating"][0] <= rating <= spec["rating"][1] and spec["men"][0] <= men <= spec["men"][1]

    led = [spec for spec in BLIND if "lead" in spec]
    need: list[str] = []
    for spec in led:
        fit = [game_id(p) for p, _, men in cands if fits(spec, p["Rating"], men)
               and (spec["mode"] != "dark" or spec["lead"][0] <= int(p["FEN"].split()[5]) * 2 <= spec["lead"][1] + 2)]
        need += fit[:180]
    stored = {g["id"]: g["moves"].split() for g in games(cache, sorted(set(need)), "blind")
              if g.get("variant") == "standard" and not g.get("initialFen")}

    def lead_of(p: dict, item: dict, spec: dict) -> dict | None:
        """The real game's moves up to the puzzle, its last `lead` half-moves."""
        b = chess.Board()
        fens, ucis, sans = [b.fen()], [], []
        for san in stored.get(game_id(p), []):
            ucis.append(b.push_san(san).uci())
            sans.append(san)
            fens.append(b.fen())
            if fens[-1].split(" ")[:2] == item["payload"]["fen"].split(" ")[:2]:
                break
        else:
            return None
        lo, hi = spec["lead"]
        n = len(ucis) if spec["mode"] == "dark" else lo
        if not lo <= n <= min(hi, len(ucis)):
            return None
        start = fens[len(ucis) - n]
        # The answer must not be playable already: the moves have to matter.
        if spec["mode"] != "dark":
            was = chess.Board(start)
            was.turn = chess.Board(item["payload"]["fen"]).turn
            first = chess.Move.from_uci(item["key"][0])
            now = chess.Board(item["payload"]["fen"])
            if first in was.pseudo_legal_moves and was.piece_at(first.to_square) == now.piece_at(first.to_square):
                return None
        return {"start": start, "lead": ucis[len(ucis) - n:], "leadSan": sans[len(ucis) - n:]}

    out: dict[int, list[dict]] = {}
    used: set[str] = set()
    # Scarcest first: the empty-board games, then few pieces.
    for level in sorted(range(len(BLIND)), key=lambda n: (-["ahead", "hold", "carry", "words", "dark"].index(BLIND[n]["mode"]), n)):
        spec = BLIND[level]
        got: list[dict] = []
        order = sorted(cands, key=lambda c: len(c[1]["key"])) if spec.get("short") else cands
        for p, item, men in order:
            if len(got) == PER_LEVEL:
                break
            if p["PuzzleId"] in used or not fits(spec, p["Rating"], men):
                continue
            extra = {"start": item["payload"]["fen"], "lead": [], "leadSan": []}
            if "lead" in spec:
                extra = lead_of(p, item, spec)
                if not extra:
                    continue
            used.add(p["PuzzleId"])
            got.append({**item, "payload": {"mode": spec["mode"], **extra, **item["payload"]}})
        out[level] = sorted(got, key=lambda i: (len(i["payload"]["lead"]), len(i["key"]), i["rating"]))
    return out, used


def cp(a: dict) -> int | None:
    if "eval" in a:
        return max(-1000, min(1000, a["eval"]))
    if "mate" in a:
        return 1000 if a["mate"] > 0 else -1000
    return None


def from_games(found: list[dict]) -> tuple[list[dict], list[dict]]:
    safe, replay = [], []
    for g in found:
        an = g.get("analysis")
        if not an or g.get("variant") != "standard" or g.get("initialFen"):
            continue
        sans = g["moves"].split()
        rating = sum(g["players"][s].get("rating", 1500) for s in ("white", "black")) // 2
        b = chess.Board()
        fens, ucis = [], []
        for s in sans:
            fens.append(b.fen())
            ucis.append(b.push_san(s).uci())
        evals = [cp(a) for a in an]
        # What each move cost the side that played it, in centipawns.
        cost = [None if i == 0 or i >= len(evals) or evals[i] is None or evals[i - 1] is None
                else (evals[i - 1] - evals[i]) * (1 if i % 2 == 0 else -1) for i in range(len(sans))]
        for i in range(12, min(len(sans), len(evals))):
            if cost[i] is None or cost[i] < 250 or not an[i].get("best"):
                continue
            side = 1 if i % 2 == 0 else -1
            if abs(evals[i - 1]) > 350 or evals[i] * side > -120 or an[i]["best"] == ucis[i]:
                continue
            best = an[i]["best"]
            at = chess.Board(fens[i])
            base = {"rating": rating, "cost": cost[i]}
            url = f"https://lichess.org/{g['id']}#{i + 1}"
            safe.append({**base, "id": f"{g['id']}-{i}", "key": [best], "payload": {
                "fen": fens[i], "last": ucis[i - 1], "options": [best, ucis[i]],
                "san": [at.san(chess.Move.from_uci(best)), sans[i]], "cost": cost[i], "url": url}})
            for start in random.sample(range(i - 4, i + 1), 5):
                window = range(start, start + 5)
                if start < 8 or window[-1] >= len(sans):
                    continue
                if any(cost[k] is None or (k != i and cost[k] > 45) for k in window):
                    continue
                replay.append({**base, "id": f"{g['id']}-{start}r", "key": [str(i - start)], "payload": {
                    "fen": fens[start], "last": ucis[start - 1], "line": ucis[start:start + 5],
                    "san": sans[start:start + 5], "best": best, "bestSan": at.san(chess.Move.from_uci(best)),
                    "cost": cost[i], "url": url}})
                break
    return safe, replay


def agrees(engine: chess.engine.SimpleEngine, fen: str, best: str, played: str) -> bool:
    """Stockfish today still thinks `best` is good and `played` throws it away."""
    b = chess.Board(fen)

    def score(uci: str | None) -> int:
        moves = [chess.Move.from_uci(uci)] if uci else None
        info = engine.analyse(b, chess.engine.Limit(nodes=250_000), root_moves=moves)
        return info["score"].pov(b.turn).score(mate_score=2000)

    top, good, bad = score(None), score(best), score(played)
    return top - good <= 60 and good - bad >= 180


def pick_games(cands: list[dict], check, seed: str) -> dict[int, list[dict]]:
    # Easier: a costlier slip, by lower-rated players.
    random.Random(seed).shuffle(cands)
    cands.sort(key=lambda c: c["rating"] * 0.6 - min(c["cost"], 1000))
    out, seen = {}, set()
    size = len(cands) / LEVELS
    for level in range(LEVELS):
        got: list[dict] = []
        slips: Counter = Counter()
        for c in cands[int(level * size):int((level + 1) * size)]:
            game = c["id"].split("-")[0]
            if len(got) == PER_LEVEL:
                break
            # Spread the answers of `replay`, so counting never beats looking.
            if game in seen or slips[c["key"][0]] >= 2 or not check(c):
                continue
            seen.add(game)
            slips[c["key"][0]] += 1
            got.append(c)
        out[level] = got
    return out


def quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", type=Path, required=True)
    ap.add_argument("--stockfish", default="stockfish")
    args = ap.parse_args()
    args.cache.mkdir(parents=True, exist_ok=True)
    random.seed("ocheso-train-1")

    pool = puzzles(args.cache)
    blind, used = pick_blind(pool, args.cache)
    rooms = pick_lines(pool, used)
    rooms["blind"] = blind
    ids = sorted({game_id(p) for band in pool.values() for p in band})
    random.shuffle(ids)
    safe, replay = from_games(games(args.cache, ids[:3000]))
    print("candidates:", len(safe), "safe,", len(replay), "replay")
    with chess.engine.SimpleEngine.popen_uci(args.stockfish) as engine:
        engine.configure({"Hash": 64})
        rooms["safe"] = pick_games(safe, lambda c: agrees(engine, c["payload"]["fen"], *c["payload"]["options"]), "safe")

        def replay_ok(c: dict) -> bool:
            b = chess.Board(c["payload"]["fen"])
            slip = int(c["key"][0])
            for m in c["payload"]["line"][:slip]:
                b.push_uci(m)
            return agrees(engine, b.fen(), c["payload"]["best"], c["payload"]["line"][slip])

        rooms["replay"] = pick_games(replay, replay_ok, "replay")

    rows = []
    for room in ("shots", "mates", "endings", "holds", "safe", "replay", "blind"):
        for level in range(len(rooms[room])):
            items = rooms[room][level]
            if len(items) != PER_LEVEL:
                raise SystemExit(f"{room} level {level + 1}: only {len(items)} positions; raise PAGES")
            for pos, item in enumerate(items, 1):
                payload = json.dumps(item["payload"], separators=(",", ":"))
                key = "{" + ",".join(item["key"]) + "}"
                rows.append(f"({quote(room[:2] + '-' + item['id'])},'{room}',{level + 1},{pos},{quote(payload)},'{key}')")
        print(room, [f"{r['rating']}" for lv in range(len(rooms[room])) for r in rooms[room][lv][:1]])
    OUT.write_text(
        "-- Generated by tools/build_train_content.py. Do not edit by hand.\n"
        "-- Positions from the Lichess open database (CC0, https://database.lichess.org).\n"
        "-- Idempotent: replaces every position; people's results are kept (they name\n"
        "-- a room and a level, not a position).\n"
        "delete from public.train_items;\n"
        "insert into public.train_items (id, room, level, pos, payload, key) values\n"
        + ",\n".join(rows) + ";\n")
    print("wrote", OUT, len(rows), "positions,", OUT.stat().st_size // 1024, "KB")


if __name__ == "__main__":
    main()
