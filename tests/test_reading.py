"""
The games reader (agents/reading.py), held to the browser's (ocheso-site
lib/train.ts): agents/golden/reading.json.gz has what both sites answered for
23 real games, every player renamed, and what the browser's reader made of
them with the same Stockfish.
"""

import gzip
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from agents import reading
from agents.engines import STOCKFISH_VERSION, stockfish_path
from agents_main import app
from tokens import TRAIN_TICK_LABEL, tick_signature

G = json.loads(gzip.open(Path(__file__).parent.parent / "agents/golden/reading.json.gz").read())


def sites(status=200):
    asked = []

    def answer(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        asked.append(request)
        if status != 200:
            return httpx.Response(status)
        return httpx.Response(200, text=G["sites"]["lichess"]) if "lichess.org" in url else httpx.Response(200, json=G["sites"]["chesscom"][url])
    client = httpx.Client(transport=httpx.MockTransport(answer))
    client.asked = asked
    return client


@pytest.mark.parametrize("source", ["lichess", "chesscom"])
def test_the_same_as_the_browser(source):
    batch = reading.find(source, "playerone", 50, "all", [], sites())
    want = G["expected"][source]
    records, puzzles = {}, {}
    for f in batch.games:
        record, found = reading.take(f.game, f.reading or G["readings"][f.game["id"]], f.reading is None)
        records[record["id"]] = record
        puzzles.update({p["id"]: p for p in found})
    assert batch.name == want["username"]
    assert records == {g["id"]: g for g in want["games"]}
    assert puzzles == want["puzzles"]


@pytest.mark.skipif(not stockfish_path(), reason="no Stockfish on this machine")
def test_the_engine_reads_a_game_the_same_way():
    reader = reading.Reader()
    try:
        if not reader.engine.name.startswith(STOCKFISH_VERSION):
            pytest.skip(f"another engine: {reader.engine.name}")
        shortest = min(G["readings"], key=lambda k: len(G["readings"][k]["evals"]))
        game = next(g for s in G["expected"].values() for g in s["games"] if g["id"] == shortest)
        assert reading.read(reader, game["sans"].split(" "), game["side"]) == G["readings"][shortest]
    finally:
        reader.close()


def test_only_what_is_new_and_no_more_than_asked():
    everything = [f.game["id"] for f in reading.find("chesscom", "PlayerOne", 50, "all", [], sites()).games]
    assert [f.game["id"] for f in reading.find("chesscom", "PlayerOne", 3, "all", [], sites()).games] == everything[:3]
    assert [f.game["id"] for f in reading.find("chesscom", "PlayerOne", 3, "all", everything[:1], sites()).games] == everything[1:3]
    assert {f.game["pace"] for f in reading.find("chesscom", "PlayerOne", 50, "daily", [], sites()).games} == {"daily"}


def test_chesscom_is_asked_for_no_more_months_than_needed():
    client = sites()
    reading.find("chesscom", "PlayerOne", 2, "all", [], client)
    assert len(client.asked) == 2  # the list of months, and the newest


@pytest.mark.parametrize("status, code, final", [(404, "not_found", True), (429, "busy", False), (500, "unreachable", False)])
def test_why_there_is_nothing(status, code, final):
    with pytest.raises(reading.ReadError) as e:
        reading.find("lichess", "nobody", 20, "all", [], sites(status=status))
    assert (e.value.code, e.value.final) == (code, final)


def test_all_read_already():
    ids = [json.loads(x)["id"] for x in G["sites"]["lichess"].split("\n")]
    with pytest.raises(reading.ReadError) as e:
        reading.find("lichess", "playerone", 50, "all", ids, sites())
    assert (e.value.code, e.value.final) == ("nothing_new", True)


class FakeReader:
    closed = 0

    def cpu_ms(self):
        self.t = getattr(self, "t", 0) + 500
        return self.t

    def close(self):
        FakeReader.closed += 1


def worker(monkeypatch, work, broken=(), budget=100.0, step=1.0):
    """Runs the worker against a scripted queue; returns the calls it made."""
    calls, t = [], [0.0]

    def call(kind, body):
        calls.append((kind, body))
        return work.pop(0) if kind == "tr-next" and work else {"work": None} if kind == "tr-next" else {"ok": True}

    def clock():
        t[0] += step
        return t[0]

    def read(_reader, sans, _side):
        if sans[0] in broken:
            raise RuntimeError("Stockfish exited")
        return {"evals": [50] * (len(sans) + 1), "faults": []}
    monkeypatch.setattr(reading, "read", read)
    out = reading.run(call, budget, clock, FakeReader, lambda s, u, n, p, have: reading.find(s, u, n, p, have, sites()))
    return out, calls


GAME = {k: v for k, v in G["expected"]["chesscom"]["games"][0].items() if k not in ("evals", "endgame")} | {"link": ["https://x/", 0]}
READ = {"work": "read", "lease": "L", "game": GAME}


def test_the_worker_finds_then_reads(monkeypatch):
    out, calls = worker(monkeypatch, [{"work": "find", "lease": "L", "source": "lichess", "username": "playerone", "want": 50, "pace": "all", "have": []},
                                      READ, {"work": None, "finished": True}])
    assert [k for k, _ in calls] == ["tr-next", "tr-found", "tr-next", "tr-done", "tr-next", "tr-next"]
    found, done = calls[1][1], calls[3][1]
    assert len(found["games"]) + len(found["waiting"]) == 14 and found["puzzles"]
    assert all("link" in g and "evals" not in g for g in found["waiting"])  # still to read
    assert done["cpu_ms"] == 500 and "link" not in done["game"] and len(done["game"]["evals"]) == len(GAME["sans"].split(" ")) + 1
    assert calls[4][1] == {"lease": "L"} and calls[5][1] == {}  # done with that player: is there another?
    assert out["read"] == 1


def test_out_of_time_it_hands_the_rest_back(monkeypatch):
    _, calls = worker(monkeypatch, [READ] * 50, budget=5)
    assert calls[-1] == ("tr-pause", {"lease": "L"}) and len(calls) < 12


def test_an_engine_that_dies_costs_one_game_not_the_run(monkeypatch):
    FakeReader.closed = 0
    broken = {**READ, "game": {**GAME, "sans": "xx e5"}}
    _, calls = worker(monkeypatch, [broken, READ], broken=("xx",))
    assert ("tr-failed", {"lease": "L", "problem": "engine"}) in calls and any(k == "tr-done" for k, _ in calls)
    assert FakeReader.closed == 2


def test_only_the_database_can_knock(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "REFEREE_SECRET", "s")
    monkeypatch.setattr(reading, "run", lambda *a: {"read": 0})
    import time
    body = json.dumps({"kind": "train-tick", "ts": int(time.time())}).encode()
    client = TestClient(app)

    def knock(label):
        return client.post("/v1/agents/train-tick", content=body, headers={"X-Ocheso-Tick": tick_signature(body, "s", label)})
    assert client.post("/v1/agents/train-tick", content=body).status_code == 401
    assert knock("ocheso:v1:academy-tick").status_code == 401
    assert knock(TRAIN_TICK_LABEL).json() == {"read": 0}
