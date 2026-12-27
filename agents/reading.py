"""
Reading a player's games: find their newest on Lichess or Chess.com, let
Stockfish judge every move, and say what each mistake was.

The same reader runs in the browser for people without an account
(ocheso-site: lib/engine.ts, lib/train.ts, lib/leaks.ts). Records and
puzzles must come out the same from both, whoever read the game, so this is a
port, rounding included, held to it by tests/test_reading.py on real games.
Change one, change the other.

One measure throughout: points of winning chances given away, where a whole
point is a won game turned into a lost one.
"""

from __future__ import annotations

import io
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

import chess
import chess.pgn
import httpx

from agents.engines import Stockfish

QUICK = 20_000  # nodes for every position
SURE = 250_000  # nodes before a move is called a mistake
MISTAKE, BLUNDER = 0.2, 0.3
AS_GOOD = 0.06  # moves this close to the best one count as right too
MATE = 9_000

USER_AGENT = "Ocheso Train (+https://www.ocheso.com/train)"
LICHESS, CHESSCOM = "https://lichess.org", "https://api.chess.com/pub/player"
LICHESS_PACE = {"ultraBullet": "bullet", "bullet": "bullet", "blitz": "blitz", "rapid": "rapid", "classical": "rapid",
                "correspondence": "daily"}


class ReadError(Exception):
    """Why there is nothing to read. `final`: asking again won't help."""

    def __init__(self, code: str, final: bool = False):
        super().__init__(code)
        self.code, self.final = code, final


def js_round(x: float) -> int:
    return math.floor(x + 0.5)


def chances(cp: float) -> float:
    return 2 / (1 + math.exp(-0.00368208 * max(-1000, min(1000, cp)))) - 1


def percent(chance: float) -> int:
    return js_round((1 + chance) * 50)


# -----------------------------------------------------------------------------
# The engine
# -----------------------------------------------------------------------------
_INFO = re.compile(r"^info depth (\d+) .*?multipv (\d+) score (cp|mate) (-?\d+) .*?\bpv (.+)$")


class Reader:
    """One Stockfish, reading one game at a time."""

    def __init__(self, engine: Optional[Stockfish] = None):
        self.engine = engine or Stockfish()

    def new_game(self) -> None:
        self.engine._send("ucinewgame")
        self.engine._ready()

    def look(self, fen: str, nodes: int, lines: int = 1) -> list[dict]:
        """The best lines, best first, for the side to move. Only a block
        searched to one depth counts: a search cut short ends on a mixed one."""
        e = self.engine
        e._send(f"setoption name MultiPV value {lines}")
        e._send(f"position fen {fen}")
        e._send(f"go nodes {nodes}")
        depth, found, best = "", [], []
        assert e.proc.stdout is not None
        while True:
            line = e.proc.stdout.readline()
            if not line:
                raise RuntimeError("Stockfish exited")
            line = line.rstrip("\n")
            if line.startswith("bestmove"):
                return best
            m = _INFO.match(line)
            if not m or "bound" in line:
                continue
            if m[2] == "1":
                depth, found = m[1], []
            if depth != m[1] or int(m[2]) != len(found) + 1:
                continue
            n, pv = int(m[4]), m[5].split()
            found.append({"move": pv[0], "pv": pv, "cp": n if m[3] == "cp" else 10_000 if n > 0 else -10_000})
            if len(found) >= len(best):
                best = list(found)

    def cpu_ms(self) -> int:
        """Processor time the engine has used, all told (Linux; elsewhere 0)."""
        try:
            with open(f"/proc/{self.engine.proc.pid}/stat") as f:
                parts = f.read().rsplit(")", 1)[1].split()
            return int((int(parts[11]) + int(parts[12])) * 10)  # 100 ticks a second
        except (OSError, ValueError, IndexError):
            return 0

    def close(self) -> None:
        self.engine.close()


def _over(b: chess.Board) -> Optional[int]:
    if b.is_checkmate():
        return -10_000
    if b.is_stalemate() or b.is_insufficient_material() or b.halfmove_clock >= 100 or b.is_repetition(3):
        return 0
    return None


def read(reader: Reader, sans: list[str], side: str) -> dict:
    """{evals, faults}: the player's chance of winning at every position, 0 to
    100, and their mistakes."""
    reader.new_game()
    b = chess.Board()
    at = [(b.fen(), None)]
    played: list[str] = []
    for san in sans:
        m = b.push_san(san)
        played.append(m.uci())
        at.append((b.fen(), _over(b)))
    start = 4  # the first two moves by each side are never why anyone lost
    quick: dict[int, int] = {}

    def score(i: int) -> int:
        if at[i][1] is not None:
            return at[i][1]
        lines = reader.look(at[i][0], QUICK)
        return lines[0]["cp"] if lines else 0

    for i in range(start, len(at)):
        quick[i] = score(i)
    faults = []
    for i in range(start if side == "white" else start + 1, len(sans), 2):
        if chances(quick[i]) + chances(quick[i + 1]) < MISTAKE * 0.7:
            continue
        lines = reader.look(at[i][0], SURE, 3)
        if not lines or lines[0]["move"] == played[i]:
            continue
        answer = (reader.look(at[i + 1][0], SURE) or [None])[0] if at[i + 1][1] is None else None
        after = at[i + 1][1] if at[i + 1][1] is not None else answer["cp"] if answer else 0
        top = chances(lines[0]["cp"])
        lost = top + chances(after)
        if lost < MISTAKE:
            continue
        quick[i], quick[i + 1] = lines[0]["cp"], after
        faults.append({
            "ply": i, "best": lines[0]["move"],
            "also": [x["move"] for x in lines[1:] if x["move"] != played[i] and top - chances(x["cp"]) <= AS_GOOD],
            "judgment": "Blunder" if lost >= BLUNDER else "Mistake", "reply": answer["move"] if answer else None,
            "bestLine": lines[0]["pv"], "replyLine": answer["pv"] if answer else None, "lost": js_round(lost * 50) / 100,
            "mate": lines[0]["cp"] >= MATE, "mated": after >= MATE,
        })
    evals = []
    for i in range(len(at)):
        k = min(max(i, start), len(at) - 1)
        evals.append(percent(chances(quick.get(k, 0)) * (1 if (k % 2 == 0) == (side == "white") else -1)))
    return {"evals": evals, "faults": faults}


# -----------------------------------------------------------------------------
# Where the games come from
# -----------------------------------------------------------------------------
def family(name: str) -> str:
    """'Sicilian Defense: Najdorf Variation' and 'Sicilian-Defense-Najdorf-Variation-6.Be3' are both the Sicilian Defense."""
    words = re.sub(r"\.{3}.*$", "", re.sub(r"\s\d.*$", "", name.split(":")[0].replace("-", " "), count=1), count=1).strip()
    m = re.match(r"^.*?\b(?:Defense|Defence|Game|Opening|Attack|Gambit|System)\b", words)
    return m[0] if m else words


@dataclass
class Found:
    """A game as the site gives it. `game` is what the queue keeps: the record
    without its evaluations, plus `link`, how to point at one of its moves."""
    game: dict
    reading: Optional[dict] = None


@dataclass
class Batch:
    name: str
    games: list[Found] = field(default_factory=list)


def _get(client: httpx.Client, url: str, **kw: Any) -> httpx.Response:
    try:
        r = client.get(url, **kw)
    except httpx.HTTPError:
        raise ReadError("unreachable") from None
    if r.status_code in (404, 410):
        raise ReadError("not_found", final=True)
    if r.status_code == 429:
        raise ReadError("busy")
    if r.status_code >= 400:
        raise ReadError("unreachable")
    return r


def _lichess_reading(g: dict, side: str, plies: int) -> Optional[dict]:
    """Lichess's own analysis, in our terms."""
    an = g.get("analysis")
    if not an or len(an) < plies - 1:
        return None
    us = 1 if side == "white" else -1

    def score(a: dict) -> float:
        mate = a.get("mate")
        return chances((10_000 if mate > 0 else -10_000) if mate is not None else a.get("eval") or 0) * us

    at = [0.0, *map(score, an)]
    while len(at) <= plies:
        at.append((1.0 if g["winner"] == side else -1.0) if g.get("winner") else at[-1])
    faults = []
    for ply, a in enumerate(an):
        j = (a.get("judgment") or {}).get("name")
        if not a.get("best") or j not in ("Mistake", "Blunder") or (ply % 2 == 0) != (side == "white"):
            continue
        mate = an[ply - 1].get("mate") if ply else None
        nxt = an[ply + 1] if ply + 1 < len(an) else {}
        faults.append({
            "ply": ply, "best": a["best"], "also": [], "judgment": j, "reply": nxt.get("best"),
            "bestLine": a["variation"].split(" ") if a.get("variation") else None,
            "replyLine": nxt["variation"].split(" ") if nxt.get("variation") else None,
            "lost": max(0.05, js_round((at[ply] - at[ply + 1]) * 50) / 100),
            "mate": mate is not None and mate * us > 0, "mated": a.get("mate") is not None and a["mate"] * us < 0,
        })
    return {"evals": [percent(x) for x in at[:plies + 1]], "faults": faults}


def lichess(client: httpx.Client, username: str, count: int, pace: str, have: set[str]) -> Batch:
    kinds = [k for k, v in LICHESS_PACE.items() if pace in ("all", v)]
    r = _get(client, f"{LICHESS}/api/games/user/{username}", headers={"Accept": "application/x-ndjson"}, timeout=40.0, params={
        "max": str(count), "evals": "true", "clocks": "true", "moves": "true", "opening": "true", "perfType": ",".join(kinds)})
    me, out = username.lower(), Batch(username)
    for line in [x for x in r.text.split("\n") if x.strip()][:count]:
        g = json.loads(line)
        side = next((s for s in ("white", "black") if (g["players"][s].get("user") or {}).get("id") == me), None)
        if not side or not g.get("moves") or g.get("initialFen") or g.get("variant", "standard") != "standard":
            continue
        my, their = g["players"][side], g["players"]["black" if side == "white" else "white"]
        sans = g["moves"].split(" ")
        if len(sans) < 16:
            continue
        out.name = my["user"]["name"]
        if g["id"] in have:
            continue
        winner, status, clocks, clock = g.get("winner"), g["status"], g.get("clocks") or [], g.get("clock") or {}
        url = f"{LICHESS}/{g['id']}/{side}"
        out.games.append(Found({
            "id": g["id"], "at": js_round(g["lastMoveAt"] / 1000), "side": side, "rating": my.get("rating") or 0,
            "opponent": (their.get("user") or {}).get("name") or "Anonymous", "theirs": their.get("rating") or 0,
            "score": 0.5 if not winner else 1 if winner == side else 0,
            "how": "draw" if not winner else {"mate": "mate", "outoftime": "time", "timeout": "left"}.get(status, "resigned"),
            "pace": LICHESS_PACE.get(g["speed"], "blitz"), "opening": family((g.get("opening") or {}).get("name") or "Unknown opening"), "url": url,
            "initial": clock.get("initial") or 0, "inc": clock.get("increment") or 0, "sans": " ".join(sans), "link": [f"{url}#", 1],
            **({"clocks": [js_round(c / 100) for c in clocks[:len(sans)]]} if clocks and len(clocks) >= len(sans) else {}),
        }, _lichess_reading(g, side, len(sans))))
    return out


_CLK = re.compile(r"\[%clk (\d+):(\d+):([\d.]+)\]")


def chesscom(client: httpx.Client, username: str, count: int, pace: str, have: set[str]) -> Batch:
    """The newest games, a month at a time: Chess.com asks for one request at a time."""
    me, out, met = username.lower(), Batch(username), 0
    months = list(reversed(_get(client, f"{CHESSCOM}/{me}/games/archives").json()["archives"]))
    # Two years back is far enough: older games say little about today's habits.
    for url in months[:24]:
        # The address comes from their answer, so check it is still their API.
        if not url.startswith(f"{CHESSCOM}/"):
            continue
        for g in reversed(_get(client, url).json()["games"]):
            m = re.search(r"/(\d+)$", g["url"])
            if not m or g["rules"] != "chess" or not g.get("pgn") or g.get("initial_setup", chess.STARTING_FEN) not in ("", chess.STARTING_FEN):
                continue
            if pace not in ("all", g["time_class"]):
                continue
            if m[1] in have:
                met += 1
                if met == count:
                    return out
                continue
            side = "white" if g["white"]["username"].lower() == me else "black"
            my, their = g[side], g["black" if side == "white" else "white"]
            parsed = chess.pgn.read_game(io.StringIO(g["pgn"]))
            if parsed is None or parsed.errors:
                continue
            b, sans = chess.Board(), []
            for mv in parsed.mainline_moves():
                sans.append(b.san_and_push(mv))
            if len(sans) < 16:
                continue
            clocks = [js_round(int(h) * 3600 + int(mn) * 60 + float(s)) for h, mn, s in _CLK.findall(g["pgn"])]
            lost = their["result"] if my["result"] == "win" else my["result"] if their["result"] == "win" else "draw"
            daily, tc = g["time_class"] == "daily", g["time_control"]
            named = re.search(r'\[ECOUrl "[^"]*/openings/([^"]+)"\]', g["pgn"])
            first = re.match(r"\d+", tc)
            out.name = my["username"]
            out.games.append(Found({
                "id": m[1], "at": g["end_time"], "side": side, "rating": my["rating"], "opponent": their["username"], "theirs": their["rating"],
                "score": 1 if my["result"] == "win" else 0 if their["result"] == "win" else 0.5,
                "how": {"draw": "draw", "checkmated": "mate", "timeout": "time", "abandoned": "left"}.get(lost, "resigned"),
                "pace": g["time_class"], "opening": family(named[1] if named else "Unknown opening"), "url": g["url"],
                "initial": 0 if daily else int(first[0]) if first else 0, "inc": int(tc.split("+")[1]) if "+" in tc else 0,
                "sans": " ".join(sans), "link": [f"{g['url'].replace('/game/', '/analysis/game/')}?move=", 0],
                **({"clocks": clocks} if not daily and len(clocks) == len(sans) else {}),
            }))
            met += 1
            if met == count:
                return out
    return out


def find(source: str, username: str, count: int, pace: str, have: Iterable[str], client: Optional[httpx.Client] = None) -> Batch:
    own, have = client is None, set(have)
    client = client or httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0), headers={"User-Agent": USER_AGENT})
    try:
        batch = (chesscom if source == "chesscom" else lichess)(client, username, count, pace, have)
    finally:
        if own:
            client.close()
    if not batch.games:
        raise ReadError("nothing_new" if have else "no_games", final=True)
    return batch


# -----------------------------------------------------------------------------
# What went wrong (lib/leaks.ts)
# -----------------------------------------------------------------------------
WORTH = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 100}
_DIAGONAL, _STRAIGHT = [(1, 1), (1, -1), (-1, 1), (-1, -1)], [(1, 0), (-1, 0), (0, 1), (0, -1)]
LINES = {chess.BISHOP: _DIAGONAL, chess.ROOK: _STRAIGHT, chess.QUEEN: _DIAGONAL + _STRAIGHT}


def _move(b: chess.Board, text: str) -> Optional[chess.Move]:
    """A legal move from UCI or SAN. UCI as chess.js takes it: a promotion has
    to name its piece, and a piece named for nothing is ignored."""
    try:
        if not re.match(r"^[a-h][1-8][a-h][1-8]", text):
            return b.parse_san(text)
        m = chess.Move.from_uci(text[:5])
        if m in b.legal_moves:
            return m
        plain = chess.Move(m.from_square, m.to_square)
        return plain if plain in b.legal_moves else None
    except ValueError:
        return None


def _taken(b: chess.Board, m: chess.Move) -> Optional[int]:
    return chess.PAWN if b.is_en_passant(m) else b.piece_type_at(m.to_square)


def _prey(b: chess.Board, sq: int, us: bool) -> list[int]:
    """Enemy pieces worth attacking from here: the king, something dearer, or something unprotected."""
    mine = WORTH[b.piece_type_at(sq)]
    return [s for s, p in b.piece_map().items()
            if p.color != us and p.piece_type != chess.PAWN and s in b.attacks(sq)
            and (p.piece_type == chess.KING or WORTH[p.piece_type] > mine or not b.is_attacked_by(not us, s))]


def motif_of(fen: str, uci: str) -> Optional[str]:
    """What one move does: a rule of thumb, not a full analysis."""
    was, b = chess.Board(fen), chess.Board(fen)
    m = _move(b, uci)
    if m is None:
        return None
    us, piece, captured = b.turn, b.piece_type_at(m.from_square), _taken(b, m)
    b.push(m)
    if b.is_checkmate():
        return "mate"
    if m.promotion:
        return "promotion"
    to, them = m.to_square, not us
    safe = not b.is_attacked_by(them, to)
    if captured and WORTH[captured] >= 3 and (safe or WORTH[captured] > WORTH[piece]):
        return "loose"
    if len(_prey(b, to, us)) >= 2 and (safe or b.is_attacked_by(us, to)):
        return "fork"
    for dx, dy in LINES.get(piece, []):
        met: list[chess.Piece] = []
        f, r = chess.square_file(to) + dx, chess.square_rank(to) + dy
        while 0 <= f < 8 and 0 <= r < 8 and len(met) < 2:
            p = b.piece_at(chess.square(f, r))
            if p:
                met.append(p)
            f, r = f + dx, r + dy
        if len(met) == 2 and safe:
            front, back = met
            if front.color == them and back.color == them and chess.PAWN not in (front.piece_type, back.piece_type) \
                    and front.piece_type != piece and (front.piece_type == chess.KING or WORTH[back.piece_type] > WORTH[front.piece_type]):
                return "line"
    for s, p in b.piece_map().items():
        if p.color != us or s == to or p.piece_type not in LINES:
            continue
        before = set(_prey(was, s, us)) if was.piece_at(s) else set()
        if any(x not in before for x in _prey(b, s, us)):
            return "discovered"
    if captured and safe:
        return "forcing"
    return "forcing" if b.is_check() else None


def gain(fen: str, line: list[str]) -> int:
    """Material the side to move comes out with after a line, in pawns."""
    b = chess.Board(fen)
    us, total, settled = b.turn, 0, None
    for text in line[:11]:
        m = _move(b, text)
        if m is None:
            break
        captured = _taken(b, m)
        got = (WORTH[captured] if captured else 0) + (WORTH[m.promotion] - 1 if m.promotion else 0)
        total += got if b.turn == us else -got
        b.push(m)
        # Halfway through an exchange the count means nothing: wait for a quiet move.
        if not got:
            settled = total
    return (settled if settled is not None else total) if len(line) > 2 else total


def _wins(m: Optional[str]) -> bool:
    return bool(m) and m != "forcing"


def _ideas(fen: str, played: str, f: dict, reply: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """What was there to win, and what was let in."""
    def named(at: str, move: str, won: int, long: bool, mate: bool) -> Optional[str]:
        if mate:
            return "mate"
        m = motif_of(at, move)
        if won >= 2:
            return m if _wins(m) else "material"
        # A pretty move that wins nothing is no tactic.
        return ("forcing" if _wins(m) else m) if long and m != "mate" else m

    b = chess.Board(fen)
    m = _move(b, played)
    after = None
    if m:
        b.push(m)
        after = b.fen()
    line = f["bestLine"] or [f["best"]]
    answers = f["replyLine"] or ([reply] if reply else [])
    gave = named(after, reply, -gain(fen, [played, *answers]), len(answers) > 2 or gain(fen, [played]) >= 1, f["mated"]) if after and reply else None
    return named(fen, f["best"], gain(fen, line), len(line) > 2, f["mate"]), gave


def _tags(g: dict, reading: dict, f: dict, before: Optional[dict], fen: str, idea: Optional[str], gave: Optional[str]) -> list[str]:
    """Everything a mistake counts as; the first is what it is filed under."""
    ply, clocks, initial = f["ply"], g.get("clocks"), g["initial"]
    left = clocks[ply] if clocks else None
    pieces = sum(c in "nbrqNBRQ" for c in fen.split(" ")[0])
    tags = []
    if initial > 0 and left is not None and left < max(10, initial * 0.1):
        tags.append("time")
    if gave == "loose":
        tags.append("hung")
    elif _wins(gave):
        tags.append("walked")
    if _wins(idea):
        tags.append("tactics")
    quiet = not any(t != "time" for t in tags)
    if pieces <= 6:
        tags.append("endgame")
    elif ply < 24:
        tags.append("opening")
    elif quiet:
        tags.append("plans")
    if initial >= 180 and left is not None and left > initial * 0.4 \
            and max(0, (initial if ply < 2 else clocks[ply - 2]) + g["inc"] - left) < 3:
        tags.append("fast")
    if reading["evals"][ply] >= 80:
        tags.append("convert")
    if before and ply - before["ply"] <= 6:
        tags.append("spiral")
    return tags


def take(g: dict, reading: dict, ours: bool) -> tuple[dict, list[dict]]:
    """A read game's record, and a puzzle for every mistake."""
    wanted = {f["ply"]: i for i, f in enumerate(reading["faults"])}
    base, step = g["link"]
    sans, puzzles, endgame, b = g["sans"].split(" "), [], -1, chess.Board()
    for ply, san in enumerate(sans):
        fen = b.fen()
        if endgame < 0 and sum(c in "nbrqNBRQ" for c in fen.split(" ")[0]) <= 6:
            endgame = ply
        i = wanted.get(ply)
        best = _move(b, reading["faults"][i]["best"]) if i is not None else None
        best_san = b.san(best) if best else None
        played = b.push_san(san)
        if best_san is None:
            continue
        f = reading["faults"][i]
        # Without a named answer the opponent played the best one (Lichess).
        answer = _move(b, f["reply"]) if f["reply"] else None
        replied = b.san(answer) if answer else None if f["reply"] else sans[ply + 1] if ply + 1 < len(sans) else None
        reply = f["reply"] or (b.parse_san(replied).uci() if replied else None)
        idea, gave = _ideas(fen, played.uci(), f, reply)
        tags = _tags(g, reading, f, reading["faults"][i - 1] if i else None, fen, idea, gave)
        puzzles.append({
            "id": f"{g['id']}-{ply}", "habit": tags[0], "tags": tags, "fen": fen, "best": f["best"], "bestSan": best_san, "playedSan": san,
            "lost": f["lost"], "side": g["side"], "gameUrl": f"{base}{ply + step}", "moveNo": ply // 2 + 1, "opponent": g["opponent"],
            "judgment": f["judgment"], **({"also": f["also"]} if f["also"] else {}), **({"by": "ocheso"} if ours else {}),
            **({"replySan": replied} if replied else {}), **({"idea": idea} if idea else {}), **({"gave": gave} if gave else {}),
        })
    return {**{k: v for k, v in g.items() if k != "link"}, "endgame": endgame, "evals": reading["evals"]}, puzzles


# -----------------------------------------------------------------------------
# The worker (db/train_plan.sql hands out the work)
# -----------------------------------------------------------------------------
def run(call: Callable[[str, dict], Any], budget_s: float, clock: Callable[[], float], reader: Callable[[], Reader] = Reader,
        finder: Callable[..., Batch] = find) -> dict:
    """Reads games until the time is up or there are none, then hands back."""
    began, engine, lease, done = clock(), None, None, 0
    try:
        while clock() - began < budget_s:
            w = call("tr-next", {"lease": lease} if lease else {}) or {}
            if not w.get("work"):
                if lease and w.get("finished"):
                    lease = None
                    continue  # that player is done; is there another?
                lease = None
                break
            lease = w["lease"]
            if w["work"] == "find":
                try:
                    batch = finder(w["source"], w["username"], w["want"], w["pace"], w["have"])
                except ReadError as e:
                    call("tr-failed", {"lease": lease, "problem": e.code, "final": e.final})
                    lease = None
                    continue
                ready = [take(f.game, f.reading, False) for f in batch.games if f.reading]
                call("tr-found", {"lease": lease, "name": batch.name, "games": [r for r, _ in ready], "puzzles": [p for _, ps in ready for p in ps],
                                  "waiting": [f.game for f in batch.games if not f.reading]})
                continue
            try:
                engine = engine or reader()
                before = engine.cpu_ms()
                record, puzzles = take(w["game"], read(engine, w["game"]["sans"].split(" "), w["game"]["side"]), True)
            except (RuntimeError, OSError, ValueError, AssertionError):
                if engine:
                    engine.close()
                    engine = None
                call("tr-failed", {"lease": lease, "problem": "engine"})
                lease = None
                continue
            call("tr-done", {"lease": lease, "game": record, "puzzles": puzzles, "cpu_ms": engine.cpu_ms() - before})
            done += 1
        if lease:
            call("tr-pause", {"lease": lease})
    finally:
        if engine:
            engine.close()
    return {"read": done, "ms": int((clock() - began) * 1000)}
