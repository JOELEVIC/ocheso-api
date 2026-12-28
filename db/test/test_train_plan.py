#!/usr/bin/env python3
"""
A plan kept on the account: two devices, one of them offline; and games read by
our own reader (db/train_plan.sql).

    python3 db/test/test_train_plan.py [postgres-url]
"""

from __future__ import annotations

import pathlib
import subprocess
import sys
import uuid
from datetime import date, datetime, timedelta, timezone

from people import ANON, ask, check, denied, finish, person, quote, signed, sql

ANA, BEN, CAT = person("plan_ana"), person("plan_ben"), person("plan_cat")
TODAY = datetime.now(timezone.utc).date()


def day(n: int = 0) -> str:
    return (TODAY + timedelta(days=n)).isoformat()


def game(i: int, **more) -> dict:
    return {"id": f"game{i:04d}", "at": 1_700_000_000 + i, "url": f"https://lichess.org/game{i:04d}/white", "sans": "e4 e5", **more}


def puzzle(i: int, ply: int = 10) -> dict:
    return {"id": f"game{i:04d}-{ply}", "habit": "hung", "tags": ["hung"], "gameUrl": f"https://lichess.org/game{i:04d}#{ply}"}


def answer(p: str, right: bool, on: int = 0, key: str | None = None) -> dict:
    return {"id": key or str(uuid.uuid4()), "puzzle": p, "right": right, "day": day(on)}


def sync(who: str, book: str | None = None, since: int = 0, **push):
    return ask(f"select train_sync({quote(book) if book else 'null'}, {since}, {quote(push)})", who)


# A plan made before signing in.
denied("a visitor keeps nothing", "select train_sync()", ANON, "permission denied")
check("a new account has no plan", sync(ANA) == {"plan": None})
mine = str(uuid.uuid4())
old = {"reviews": {"game0001-10": {"box": 2, "due": day(3), "seen": 4, "right": 3}}, "days": {day(-1): {"tried": 5, "right": 4}}}
first = sync(ANA, start={"id": mine, "source": "lichess", "username": "Ana_Plays"}, scope={"count": 50, "pace": "all"},
             games=[game(1), game(2)], puzzles=[puzzle(1), puzzle(2)], **old)
check("the plan from the browser goes to the account", first["plan"]["id"] == mine and len(first["games"]) == 2 and len(first["puzzles"]) == 2, first)
check("...with its history", first["reviews"]["game0001-10"]["box"] == 2 and first["days"][day(-1)] == {"tried": 5, "right": 4}, first)
check("...newest game first", [g["id"] for g in first["games"]] == ["game0002", "game0001"])
again = sync(ANA, start={"id": mine, "source": "lichess", "username": "ana_plays"}, games=[game(1)], puzzles=[puzzle(1)], **old)
check("sending it twice counts nothing twice", again["days"][day(-1)]["tried"] == 5 and again["reviews"]["game0001-10"]["seen"] == 4, again)

# The phone signs in, then answers.
phone = sync(ANA)
check("a device that never synced gets the whole plan", phone["whole"] and len(phone["puzzles"]) == 2, phone)
one = answer("game0002-10", True)
r = sync(ANA, mine, phone["rev"], answers=[one])
check("only what changed comes back", not r["whole"] and r["games"] == [] and list(r["reviews"]) == ["game0002-10"], r)
check("a right answer moves it on: back in 3 days", r["reviews"]["game0002-10"] == {"box": 1, "due": day(3), "seen": 1, "right": 1}, r)
check("...and today counts one", r["days"] == {day(): {"tried": 1, "right": 1}}, r)
r2 = sync(ANA, mine, r["rev"], answers=[one])
check("the same answer sent again changes nothing", r2["days"] == {} and r2["reviews"] == {}, r2)

# The laptop was offline with two answers from yesterday.
laptop = sync(ANA, mine, first["rev"], answers=[answer("game0001-10", False, -1), answer("game0002-10", True, -1)])
check("answers from an offline laptop add to the phone's", laptop["days"][day(-1)] == {"tried": 7, "right": 5} and laptop["days"][day()]["tried"] == 1, laptop)
check("a miss brings it back the next day", laptop["reviews"]["game0001-10"] == {"box": 0, "due": day(0), "seen": 5, "right": 3}, laptop)
check("a second right answer waits longer", laptop["reviews"]["game0002-10"]["box"] == 2 and laptop["reviews"]["game0002-10"]["due"] == day(6), laptop)
later = sync(ANA, mine, r2["rev"])
check("the phone hears of it", set(later["reviews"]) == {"game0001-10", "game0002-10"} and later["rev"] == laptop["rev"], later)
odd = sync(ANA, mine, later["rev"], answers=[{**answer("game0001-10", True), "day": "2031-01-01"}, answer("gone0000-4", True)])
check("a day that can't be is today, and a mistake we no longer hold still counts as practice", list(odd["days"]) == [day()] and odd["days"][day()]["tried"] == 3, odd)

course = {"leak": "hung", "start": day(), "at": 1, "from": 4.2, "done": []}
check("the seven days are kept", sync(ANA, mine, odd["rev"], course=course)["plan"]["course"] == course)
check("...and can be let go", sync(ANA, mine, odd["rev"], course=None)["plan"]["course"] is None)

# Someone else's games.
other = {"id": str(uuid.uuid4()), "source": "chesscom", "username": "someone"}
clash = sync(ANA, start=other, games=[game(9)])
check("another username's plan is asked about, not mixed in", clash.get("clash", {}).get("username") == "Ana_Plays" and clash["clash"]["games"] == 2, clash)
check("...and nothing was saved", len(sync(ANA)["games"]) == 2)
swapped = sync(ANA, start={**other, "replace": True}, games=[game(9)])
check("replaced when the player says so", swapped["plan"]["username"] == "someone" and len(swapped["games"]) == 1 and swapped["days"] == {}, swapped)
stale = sync(ANA, mine, 99, answers=[answer("game0001-10", True)])
check("a device on the old plan is given the new one, and its answers are dropped", stale["whole"] and stale["plan"]["id"] == other["id"] and stale["days"] == {}, stale)

# Limits.
many = sync(BEN, start={"id": str(uuid.uuid4()), "source": "lichess", "username": "ben"},
            games=[game(i) for i in range(320)], puzzles=[puzzle(i, p) for i in range(320) for p in (10, 12, 14, 16, 18)])
check("the newest 300 games and 1500 mistakes are kept", len(many["games"]) == 300 and many["games"][-1]["id"] == "game0020" and len(many["puzzles"]) == 1500, len(many["games"]))
bid = many["plan"]["id"]
for what, push in (("a link to somewhere else", {"games": [{**game(500), "url": "javascript:alert(1)"}]}), ("a broken id", {"games": [{**game(500), "id": "../x"}]}),
                   ("a day of nonsense", {"days": {"soon": {"tried": 1, "right": 1}}}), ("more right than tried", {"days": {day(): {"tried": 1, "right": 2}}}),
                   ("a huge game", {"games": [game(500, sans="e4 " * 9000)]})):
    denied(f"refused: {what}", f"select train_sync('{bid}', 0, {quote(push)})", BEN, "OA400")
check("nobody reads another's plan", ask("select train_sync()", CAT) == {"plan": None})
for t in ("train_books", "train_games", "train_mistakes", "train_reviews", "train_days", "train_answers", "train_reads", "train_read_games", "train_read_days"):
    denied(f"{t} is closed to everyone", f"select * from {t}", BEN, "permission denied")

# Reading on our server.
start = "select train_read_start('{}', '{}', {}, 'all')"
denied("not open until it has an address", start.format("lichess", "cat", 20), CAT, "not_open")
sql("update private.train_read_settings set tick_url = 'https://api.example.com/v1/agents/train-tick', free_day = 3, bundle_day = 5")
denied("another username needs a yes", start.format("lichess", "notben", 20), BEN, "other_plan")
view = ask(start.format("lichess", "cat", 5), CAT)
check("a read begins, and our reader is told", view["status"] == "finding" and sql("select count(*) from net.sent where url like '%train-tick'")[1] == "1", view)
denied("one at a time", start.format("lichess", "cat", 5), CAT, "reading")
denied("unsigned work is refused", "select train_call('{\"kind\":\"tr-next\"}', 'x')", ANON, "did not sign")
denied("...and so is another dispatcher's", signed("train_call", "ac-ping", {}), ANON, "something else")
denied("...and ours at the academy's", signed("academy_call", "tr-next", {}), ANON, "something else")


def call(kind: str, **body):
    return ask(signed("train_call", kind, body), ANON)


w = call("tr-next")
check("first the games have to be found", w["work"] == "find" and w["username"] == "cat" and w["have"] == [], w)
check("nobody else gets the same read", call("tr-next") == {"work": None})
ask(start.format("lichess", "ben", 5), BEN)
check("one request at a time to a site", call("tr-next") == {"work": None})
check("a stale reader is ignored", call("tr-found", lease=str(uuid.uuid4()), waiting=[game(1)]) == {"ok": False})
call("tr-found", lease=w["lease"], name="Cat", games=[game(100)], puzzles=[puzzle(100)], waiting=[game(i) for i in (99, 98, 97, 96)])
check("ones the site analysed are there at once", (lambda s: len(s["games"]) == 1 and s["plan"]["username"] == "Cat")(sync(CAT)))
seen = ask("select train_read()", CAT)["read"]
check("the player sees how far it is", (seen["status"], seen["done"], seen["total"], seen["mistakes"]) == ("reading", 1, 5, 1), seen)
rev = sync(CAT)["rev"]
for i in (99, 98):
    n = call("tr-next", lease=w["lease"])
    check(f"next game, newest first ({i})", n["work"] == "read" and n["game"]["id"] == f"game{i:04d}", n)
    call("tr-done", lease=w["lease"], game=game(i), puzzles=[puzzle(i)], cpu_ms=6500)
check("each game reaches the player's devices as it is read", [g["id"] for g in sync(CAT, sync(CAT)["plan"]["id"], rev)["games"]] == ["game0099", "game0098"])
check("a game finished twice counts once", call("tr-done", lease=w["lease"], game=game(98), puzzles=[], cpu_ms=1) == {"ok": False})
call("tr-pause", lease=w["lease"])
check("a reader out of time hands it back and knocks again", sql("select count(*) from net.sent where url like '%train-tick'")[1] == "3")
sql(f"update train_reads set next_at = now() - interval '1 day' where user_id = '{CAT}'")
n = call("tr-next")
check("another reader carries on", n["work"] == "read" and n["game"]["id"] == "game0097", n)
call("tr-done", lease=n["lease"], game=game(97), puzzles=[], cpu_ms=7000)
check("after today's three it rests", call("tr-next", lease=n["lease"]) == {"work": None} and ask("select train_read()", CAT)["read"]["status"] == "resting")
check("without a bundle, only as many as a day's share", ask("select train_read()", CAT)["read"]["want"] == 3 and (lambda v: (v["a_day"], v["most"]))(ask("select train_read()", CAT)) == (3, 3))
check("the engine's time is on record", sql(f"select games, cpu_ms from train_read_days where user_id = '{CAT}'")[1] == "3|20000")
sql(f"update train_read_days set day = day - 1 where user_id = '{CAT}'; update train_reads set next_at = now() - interval '1 day' where user_id = '{CAT}'")
n = call("tr-next")
check("and goes on the next day", n["work"] == "read" and n["game"]["id"] == "game0096", n)
for _ in range(2):
    call("tr-failed", lease=n["lease"], problem="engine")
    sql(f"update train_reads set next_at = now() - interval '1 day' where user_id = '{CAT}'")
    n = call("tr-next")
call("tr-failed", lease=n["lease"], problem="engine")
sql(f"update train_reads set next_at = now() - interval '1 day' where user_id = '{CAT}'")
check("a game that breaks the reader three times is passed over", call("tr-next").get("finished") is True and ask("select train_read()", CAT)["read"]["status"] == "done")

w = call("tr-next")
check("then the next player's", w["work"] == "find" and w["username"].lower() == "ben" and len(w["have"]) == 300, w)
call("tr-failed", lease=w["lease"], problem="nothing_new", final=True)
check("nothing new: said, and the plan stays", ask("select train_read()", BEN)["read"]["problem"] == "nothing_new" and len(sync(BEN)["games"]) == 300)
DAN = person("plan_dan")
ask(start.format("chesscom", "dan", 5), DAN)
w = call("tr-next")
call("tr-failed", lease=w["lease"], problem="not_found", final=True)
check("no such player: no empty plan left behind, and the reason is", sync(DAN) == {"plan": None} and ask("select train_read()", DAN)["read"]["problem"] == "not_found")
ask(start.format("chesscom", "dan", 5), DAN)
w = call("tr-next")
check("stopping it", ask("select train_read_stop()", DAN)["read"]["status"] == "stopped" and call("tr-found", lease=w["lease"], waiting=[game(1)]) == {"ok": False})
EVE = person("plan_eve")
ask(start.format("lichess", "eve", 5), EVE)
w = call("tr-next")
call("tr-found", lease=w["lease"], name="eve", games=[], puzzles=[], waiting=[game(i) for i in (3, 2, 1)])
for i in (3, 2, 1):
    call("tr-next", lease=w["lease"])
    call("tr-done", lease=w["lease"], game=game(i), puzzles=[], cpu_ms=1)
check("finishing on the day's last game is done, not resting", call("tr-next", lease=w["lease"]).get("finished") is True and ask("select train_read()", EVE)["read"]["status"] == "done")
FAY = person("plan_fay")
sql(f"insert into train_grants (user_id, bundle, starts_at, ends_at) select '{FAY}', key, now() - interval '9 days', now() - interval '1 day' from train_bundles limit 1")
check("a bundle that has ended gives nothing extra", ask("select train_read()", FAY)["most"] == 3)
sql(f"insert into train_grants (user_id, bundle, ends_at) select '{FAY}', key, now() + interval '9 days' from train_bundles limit 1")
check("with a bundle, more each day and further back", (lambda v: (v["a_day"], v["most"]))(ask("select train_read()", FAY)) == (5, 200))
check("...and the read asks for them all", ask(start.format("lichess", "fay", 50), FAY)["want"] == 50 and ask("select train_read_stop()", FAY)["read"]["status"] == "stopped")

# One streak, however the day was trained.
GIA = person("plan_gia")
D = "(now() at time zone 'utc')::date"
sql(f"insert into train_runs (user_id, room, level, score, passed, day) select '{GIA}', 'shots', 1, 5, true, {D} - n from unnest(array[0, 2, 5]) n")
sql(f"insert into train_books (user_id, id, source, username) values ('{GIA}', gen_random_uuid(), 'lichess', 'gia')")
sql(f"insert into train_days (user_id, day, tried, solved, rev) values ('{GIA}', {D} - 1, 3, 2, 1), ('{GIA}', {D} - 3, 0, 0, 1)")
home = ask("select train_home()", GIA)
check("a level one day and practice the next is one streak", home["streak"] == 3, home["streak"])
check("...an empty day breaks it, and the week shows both kinds", [(d["runs"], d["tried"]) for d in home["week"]]
      == [(0, 0), (1, 0), (0, 0), (0, 0), (1, 0), (0, 3), (1, 0)], home["week"])
check("the days with a level are listed", home["level_days"] == [day(-5), day(-2), day(0)], home["level_days"])
sql("update private.train_read_settings set all_day = 3")
sql(f"insert into train_read_days (user_id, day, games) values ('{ANA}', (now() at time zone 'utc')::date, 3)")
ask(start.format("chesscom", "dan", 5), DAN)
check("everyone's ceiling holds too", call("tr-next") == {"work": None} and ask("select train_read()", DAN)["read"]["status"] == "resting")
ask("select train_forget()", DAN)
check("letting the plan go stops its read", ask("select train_read()", DAN)["read"]["status"] == "stopped" and sync(DAN) == {"plan": None})

# On 28 Dec 2026 train.sql was applied by itself, and saved plans were refused for two hours.
alone = subprocess.run(["psql", sys.argv[1], "-X", "-q", "-v", "ON_ERROR_STOP=1", "-1", "-f", str(pathlib.Path(__file__).parent.parent / "train.sql")], capture_output=True, text=True)
check("train.sql applied alone leaves the plan's functions open", alone.returncode == 0 and sql(
    "select bool_and(has_function_privilege('authenticated', p.oid, 'execute')) from pg_proc p where p.pronamespace = 'public'::regnamespace"
    " and p.proname in ('train_sync', 'train_forget', 'train_read', 'train_read_start', 'train_read_stop', 'train_call')")[1] == "t", alone.stderr[-300:])

finish()
