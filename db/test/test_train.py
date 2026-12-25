#!/usr/bin/env python3
"""
Acts as different people against db/train.sql: a visitor, a free player, a
customer with a bundle, support staff and an admin.

    python3 db/test/test_train.py [postgres-url]

Needs a database with db/test/supabase_shim.sql and every file of db/apply.sh.
"""

from __future__ import annotations

import json
import subprocess
import sys
import uuid

DB = sys.argv[1] if len(sys.argv) > 1 else "postgresql://postgres@127.0.0.1:55434/ocheso_test"
FREE, PAID, TESTER, SUPPORT, ADMIN = (str(uuid.uuid4()) for _ in range(5))
ANON = "anon"
ROOMS = ("shots", "mates", "safe", "replay", "holds", "endings", "blind")
results: list[bool] = []


def sql(statement: str, who: str | None = None) -> tuple[bool, str]:
    prefix = ""
    if who == ANON:
        prefix = "set role anon; set request.jwt.claim.sub = '';"
    elif who:
        prefix = f"set role authenticated; set request.jwt.claim.sub = '{who}';"
    p = subprocess.run(["psql", DB, "-X", "-v", "ON_ERROR_STOP=1", "-tAq", "-c", prefix + statement],
                       capture_output=True, text=True)
    return (True, p.stdout.strip()) if p.returncode == 0 else (False, p.stderr.strip())


def check(name: str, passed: bool, detail: object = "") -> None:
    results.append(bool(passed))
    print(f"{'ok  ' if passed else 'FAIL'}  {name}" + ("" if passed else f"\n      -> {detail}"))


def ask(statement: str, who: str | None = None):
    ok, out = sql(statement, who)
    if not ok:
        check(statement[:90], False, out)
        return {}
    return json.loads(out) if out[:1] in "[{" else out


def denied(name: str, statement: str, who: str, says: str) -> None:
    ok, out = sql(statement, who)
    check(name, not ok and says in out, out)


def answers(room: str, level: int, right: int = 6) -> str:
    rows = json.loads(sql(f"select jsonb_agg(jsonb_build_array(id, key) order by pos) from train_items "
                          f"where room = '{room}' and level = {level}")[1])
    return json.dumps({i: (k if n < right else []) for n, (i, k) in enumerate(rows)})


def finish(who: str, room: str, level: int, right: int = 6, day: str = "null"):
    return f"select train_finish('{room}', {level}, '{answers(room, level, right)}', {day})"


for who, name in ((FREE, "free"), (PAID, "paid"), (TESTER, "tester"), (SUPPORT, "support"), (ADMIN, "admin")):
    ok, out = sql(f"insert into auth.users (id, email) values ('{who}', 'train_{name}@example.com');"
                  f"insert into profiles (id, username, display_name) values ('{who}', 'train_{name}', 'Train {name}')"
                  f" on conflict (id) do update set username = excluded.username, display_name = excluded.display_name")
    if not ok:
        raise SystemExit(out)
sql(f"insert into academy_staff (user_id, role) values ('{SUPPORT}', 'support'), ('{ADMIN}', 'admin')")

# The positions.
check("every level of every room has its six positions",
      sql("select count(*) from train_rooms k, generate_series(1, k.levels) l where "
          "(select count(*) from train_items i where i.room = k.key and i.level = l) <> 6")[1] == "0"
      and sql("select count(*) from train_items")[1] == "480")
check("Blind Board has twenty levels, each other room ten",
      sql("select string_agg(key || levels, ' ' order by position) from train_rooms")[1]
      == "shots10 mates10 safe10 replay10 holds10 endings10 blind20")
check("a slip is one of five moves, and not always the same one",
      sql("select min(key[1]) >= '0' and max(key[1]) <= '4' and count(distinct key[1]) >= 4 from train_items where room = 'replay'")[1] == "t")

# A visitor.
home = ask("select train_home()", ANON)
check("a visitor sees every room with only level 1 open",
      len(home["rooms"]) == 7 and all(r["levels"][0]["locked"] is None and r["levels"][1]["locked"] == "sign_in" for r in home["rooms"]), home)
check("...and no plan, streak or staff", home["today"] is None and home["streak"] == 0 and home["staff"] is False)
check("a visitor plays level 1", len(ask("select train_level('shots', 1)", ANON)["items"]) == 6)
denied("...not level 2", "select train_level('shots', 2)", ANON, "sign_in")
denied("...and keeps nothing", finish(ANON, "shots", 1), ANON, "permission denied")
for t in ("train_items", "train_grants", "train_runs", "train_plans", "train_bundles"):
    for who in (ANON, FREE):
        denied(f"{t} can't be read directly", f"select * from {t}", who, "permission denied")
denied("a player can't give themselves a bundle", f"insert into train_grants (user_id, bundle) values ('{FREE}', 'all')", FREE, "permission denied")
denied("...or call the lock's own functions", f"select private.train_access('{FREE}', 'shots')", FREE, "permission denied")

# Playing opens the free levels, in order.
denied("level 2 waits for level 1", "select train_level('shots', 2)", FREE, "play_first")
r = ask(finish(FREE, "shots", 1, right=3), FREE)
check("3 of 6 doesn't pass", (r["score"], r["passed"], r["next"]["locked"]) == (3, False, "play"), r)
r = ask(finish(FREE, "shots", 1, right=4), FREE)
check("4 of 6 passes and opens level 2", (r["passed"], r["first_pass"], r["next"]) == (True, True, {"level": 2, "locked": None}), r)
check("passing again isn't a first", ask(finish(FREE, "shots", 1), FREE)["first_pass"] is False)
denied("unanswered positions are refused", "select train_finish('shots', 2, '{}')", FREE, "invalid_answers")
denied("another level's answers are refused", f"select train_finish('shots', 2, '{answers('shots', 1)}')", FREE, "invalid_answers")
ask(finish(FREE, "shots", 2), FREE)
r = ask(finish(FREE, "shots", 3), FREE)
check("after level 3 the bundle is what's missing", r["next"] == {"level": 4, "locked": "bundle"}, r)
denied("level 4 needs a bundle", "select train_level('shots', 4)", FREE, "needs_bundle")
denied("...to finish as well as to open", finish(FREE, "shots", 4), FREE, "needs_bundle")
denied("Blind Board's level 20 exists, behind its bundle", "select train_level('blind', 20)", FREE, "needs_bundle")
denied("there is no level 11 elsewhere", "select train_level('shots', 11)", FREE, "no_such_level")

# The day.
home = ask("select train_home()", FREE)
check("three rooms for today, untried ones first", len(home["today"]) == 3 and "shots" not in [t["room"] for t in home["today"]], home["today"])
check("...the same three when asked again", ask("select train_home()", FREE)["today"] == home["today"])
check("a streak of one", home["streak"] == 1)
ask(finish(FREE, home["today"][0]["room"], 1), FREE)
check("finishing one ticks it off", [t["done"] for t in ask("select train_home()", FREE)["today"]] == [True, False, False])
sql(f"insert into train_runs (user_id, room, level, score, passed, day) select '{FREE}', 'shots', 1, 5, true, (now() at time zone 'utc')::date - n from generate_series(1, 4) n")
check("days in a row count", ask("select train_home()", FREE)["streak"] == 5)
ask(finish(FREE, "shots", 1, day="'2020-01-01'"), FREE)
check("a made-up day is ignored", sql(f"select count(*) from train_runs where user_id = '{FREE}' and day < '2021-01-01'")[1] == "0")

# The console.
denied("a customer can't open the console", "select train_admin()", FREE, "staff_only")
denied("...or grant", f"select train_admin_grant('{FREE}', 'all')", FREE, "staff_only")
denied("a visitor can't either", "select train_admin()", ANON, "permission denied")
check("support finds someone by name", [f["username"] for f in ask("select train_admin('train_pa')", SUPPORT)["found"]] == ["train_paid"])
check("...by @username", ask("select train_admin('@Train_Paid')", SUPPORT)["found"][0]["id"] == PAID)
check("...by whole email", [f["id"] for f in ask("select train_admin('train_paid@example.com')", SUPPORT)["found"]] == [PAID])
check("...not by a piece of the domain", ask("select train_admin('example.com')", SUPPORT)["found"] == [])
check("a % isn't a wildcard", ask("select train_admin('%%')", SUPPORT)["found"] == [])
denied("support can't grant", f"select train_admin_grant('{PAID}', 'attack')", SUPPORT, "staff_only")
denied("an unknown bundle is refused", f"select train_admin_grant('{PAID}', 'gold')", ADMIN, "no_such_bundle")
denied("so is an unknown person", f"select train_admin_grant('{uuid.uuid4()}', 'all')", ADMIN, "no_such_account")

c = ask(f"select train_admin_grant('{PAID}', 'attack', 30, false, 'test')", ADMIN)
check("an admin grants for 30 days", c["grants"][0]["active"] and c["grants"][0]["ends_at"] and c["grants"][0]["granted_by"] == "train_admin", c)
home = ask("select train_home()", PAID)
gates = {r["key"]: r["levels"][3]["locked"] for r in home["rooms"]}
check("the bundle covers its own rooms only", gates == {k: ("play" if k in ("shots", "mates") else "bundle") for k in ROOMS}
      , gates)
for n in range(1, 4):
    ask(finish(PAID, "shots", n), PAID)
check("with it, level 4 opens by playing", len(ask("select train_level('shots', 4)", PAID)["items"]) == 6)
for n in range(4, 11):
    r = ask(finish(PAID, "shots", n), PAID)
check("...all the way to level 10", r["passed"] and r["next"] is None, r)

c = ask(f"select train_admin_grant('{TESTER}', 'all', null, true)", ADMIN)
check("open_all opens every level of every room at once",
      all(l["locked"] is None for r in ask("select train_home()", TESTER)["rooms"] for l in r["levels"]))
c = ask(f"select train_admin_grant('{TESTER}', 'all', 7, false)", ADMIN)
check("granting again replaces the running one", [g["active"] for g in c["grants"]] == [True, False], c["grants"])
c = ask(f"select train_admin_revoke('{c['grants'][0]['id']}')", ADMIN)
check("taking it back closes the paid levels", not any(g["active"] for g in c["grants"])
      and ask("select train_home()", TESTER)["rooms"][0]["levels"][3]["locked"] == "bundle")
denied("support can't take one back", f"select train_admin_revoke('{c['grants'][0]['id']}')", SUPPORT, "staff_only")
sql(f"update train_grants set starts_at = now() - interval '2 days', ends_at = now() - interval '1 day' where user_id = '{PAID}'")
denied("an expired bundle closes too", "select train_level('mates', 4)", PAID, "needs_bundle")
check("every change is in the audit log",
      sql("select count(*) filter (where action = 'train.grant') || ' ' || count(*) filter (where action = 'train.revoke') from private.academy_audit")[1] == "3 1")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
