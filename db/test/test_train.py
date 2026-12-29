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
    return json.loads(out) if out and out[0] in "[{" else out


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
      and sql("select count(*) from train_items")[1] == "540")
check("Blind Board has thirty levels, each other room ten",
      sql("select string_agg(key || levels, ' ' order by position) from train_rooms")[1]
      == "shots10 mates10 safe10 replay10 holds10 endings10 blind30")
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
for t in ("train_recalls", "train_items", "train_grants", "train_runs", "train_plans", "train_bundles", "train_orders", "train_prices"):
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
denied("Blind Board's level 30 exists, behind its bundle", "select train_level('blind', 30)", FREE, "needs_bundle")
denied("there is no level 11 elsewhere", "select train_level('shots', 11)", FREE, "no_such_level")

# Blind Board's answers, and how many of them may be wrong.
def grade(level: int, ask_kind: str, change) -> str:
    row = json.loads(sql(f"select to_jsonb(i) from train_items i where room = 'blind' and level = {level} "
                         f"and payload #>> '{{asks,0,ask}}' = '{ask_kind}' order by pos limit 1")[1])
    given = json.dumps(change(row["key"]))
    return sql(f"select private.train_right(i, '{given}') from train_items i where id = '{row['id']}'")[1]


check("a full rebuild is right", grade(1, "rebuild", lambda k: k) == "t")
check("...in any order of placing it isn't, on the small ones: the page sorts", grade(1, "rebuild", lambda k: k[::-1]) == "f")
check("a small rebuild allows no slip", grade(1, "rebuild", lambda k: k[:-1] + ["wqa1"]) == "f")
check("a big one allows two", grade(6, "rebuild", lambda k: ["wqa1", "wqa2"] + k[2:]) == "t")
check("...not three", grade(6, "rebuild", lambda k: ["wqa1", "wqa2", "wqa3"] + k[3:]) == "f")
check("...and covering the board doesn't help", grade(6, "rebuild", lambda k: k + ["wqa1"]) == "f")
check("the same piece twice counts once", grade(6, "rebuild", lambda k: [k[0]] * len(k)) == "f")
check("a round of five squares allows one", grade(7, "colour", lambda k: ["none"] + k[1:]) == "t")
check("...not two", grade(7, "colour", lambda k: ["none", "none"] + k[2:]) == "f")
check("...and a missing answer is a wrong one", grade(7, "colour", lambda k: k[:3]) == "f")
check("a question about a position allows none", grade(1, "gone", lambda k: ["none"]) == "f")
check("no answer at all is wrong", grade(6, "rebuild", lambda k: "x") == "f")
ask(finish(FREE, "blind", 1), FREE)
check("Blind Board's levels open like the others", ask(finish(FREE, "blind", 2, right=4), FREE)["next"]["level"] == 3)

# The memory test.
denied("a visitor's test isn't kept", "select train_recall(null, 5)", ANON, "permission denied")
ask("select train_recall(null, 7)", FREE)
r = ask("select train_recall(null, 5)", FREE)
check("the day keeps its best", (r["best"], r["today"], len(r["days"])) == (7, 7, 1), r)
check("everyone has their own", ask("select train_recall()", PAID)["best"] is None)
denied("thirty-three pieces is no board", "select train_recall(null, 33)", FREE, "invalid_pieces")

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

# Buying.
BUYER = str(uuid.uuid4())
sql(f"insert into auth.users (id, email) values ('{BUYER}', 'train_buyer@example.com');"
    f"insert into profiles (id, username, display_name) values ('{BUYER}', 'train_buyer', 'Train buyer')"
    f" on conflict (id) do update set username = excluded.username")


def settle(ref: str, amount: int, fees: int = 2250, currency: str = "NGN", provider: str = "paystack") -> tuple[bool, str]:
    v = json.dumps({"reference": ref, "provider": provider, "verified": {"amount": amount, "currency": currency, "id": "9", "fees": fees,
                                                    "channel": "card", "mode": "live"}})
    return sql(f"select private.ac_settle_payment('{v}')")


def days_left(who: str, bundle: str) -> str:
    return sql(f"select round(extract(epoch from max(ends_at) - now()) / 86400) from train_grants "
               f"where user_id = '{who}' and bundle = '{bundle}' and revoked_at is null")[1]


def books(ref: str) -> dict:
    return ask("select jsonb_object_agg(kind, n) from (select a.kind, sum(e.amount_minor) n from private.ledger_entries e "
               "join private.ledger_accounts a on a.id = e.account_id join payments p on p.id = e.payment_id "
               f"where p.reference = '{ref}' group by 1) x")


shop = ask("select train_shop('NG')", ANON)
check("Nigeria's prices", {(x["bundle"], x["days"]): x["amount_minor"] for x in shop["prices"]} == {
    ("attack", 30): 150000, ("defence", 30): 150000, ("depth", 30): 150000, ("all", 30): 250000, ("all", 365): 2000000}
      and shop["currency"] == "NGN" and not shop["on_sale"], shop)
shop = ask("select train_shop('CM')", ANON)
check("Cameroon's prices are in francs, paid through Fapshi", (shop["currency"], shop["provider"], shop["on_sale"]) == ("XAF", "fapshi", False)
      and [x["amount_minor"] for x in shop["prices"]] == [100000, 100000, 100000, 200000, 1500000], shop)
check("for now everywhere else sees them too", [ask(f"select train_shop({c})", ANON)["country"] for c in ("'FR'", "null", "'*'")] == ["CM"] * 3)
check("staff can look at a shop by name", ask("select train_shop('*', true)", SUPPORT)["currency"] == "USD"
      and ask("select train_shop('*', true)", FREE)["country"] == "CM")
denied("only an admin changes prices", "select train_admin_pricing('CM', null, null, true)", SUPPORT, "staff_only")
shops = {x["country"]: x for x in ask("select train_admin_pricing('*', null, null, true)", ADMIN)["shops"]}
check("dollars can be the default instead", shops["*"]["is_default"] and not shops["CM"]["is_default"])
shop = ask("select train_shop('FR')", ANON)
check("everywhere else sees dollars", shop["currency"] == "USD" and shop["country"] == "*"
      and [x["amount_minor"] for x in shop["prices"]] == [500, 500, 500, 1000, 7200], shop)
ask("select train_admin_pricing('NG', null, false, null)", ADMIN)
check("a shop can be hidden from its own country", ask("select train_shop('NG')", ANON)["country"] == "*")
ask("select train_admin_pricing('NG', null, true, null)", ADMIN)
check("no country at all is everywhere else", ask("select train_shop(null)", ANON)["country"] == "*")
denied("a visitor can't buy", "select train_buy('all', 30, 'NG')", ANON, "permission denied")
denied("nobody buys before it is on sale", "select train_buy('all', 30, 'NG')", BUYER, "not_on_sale")
denied("only an admin puts it on sale", "select train_admin_shop('NG', true)", SUPPORT, "staff_only")
denied("dollars can't be put on sale", "select train_admin_shop('*', true)", ADMIN, "no_such_shop")
check("an admin puts Nigeria on sale", ask("select train_admin_shop('NG', true)", ADMIN)["shops"][1]["on_sale"] is True)
denied("not elsewhere", "select train_buy('all', 30, 'FR')", BUYER, "not_in_your_country")
denied("...nor by naming the star", "select train_buy('all', 30, '*')", BUYER, "not_in_your_country")
denied("a year of one bundle isn't sold", "select train_buy('attack', 365, 'NG')", BUYER, "no_such_offer")

o = ask("select train_buy('attack', 30, 'NG')", BUYER)
ref = o["reference"]
check("an order carries our price", (o["charge_minor"], o["currency"], o["email"]) == (150000, "NGN", "train_buyer@example.com"), o)
check("nothing opens before it is paid", ask(f"select train_payment('{ref}')", BUYER)["status"] == "initialized" and days_left(BUYER, "attack") == "")
check("someone else can't see the order", ask(f"select train_payment('{ref}')", FREE) == "")
ok, out = settle(ref, 100)
check("a short payment is refused", not ok and "amount_mismatch" in out, out)
ok, out = settle(ref, 150000, currency="GHS")
check("so is the wrong currency", not ok and "amount_mismatch" in out, out)
ok, out = settle(ref, 150000)
check("paid: the bundle is theirs for 30 days", ok and days_left(BUYER, "attack") == "30", out)
check("...and settling twice gives it once", json.loads(settle(ref, 150000)[1])["status"] == "already_settled" and days_left(BUYER, "attack") == "30")
check("the books: money in, fee, revenue", books(ref) == {"provider_clearing": 147750, "provider_fees": 2250, "platform_revenue": -150000}, books(ref))
o2 = ask("select train_buy('attack', 30, 'NG')", BUYER)
settle(o2["reference"], 150000)
check("buying early adds to the end", days_left(BUYER, "attack") == "60", days_left(BUYER, "attack"))
sql("update academy_countries set vat_bps = 750 where code = 'NG'")
o3 = ask("select train_buy('all', 365, 'NG')", BUYER)
settle(o3["reference"], 2000000, fees=30000)
sql("update academy_countries set vat_bps = 0 where code = 'NG'")
check("everything for a year, VAT inside the price, and the 60 days of Attack as 36 more", days_left(BUYER, "all") == "401"
      and books(o3["reference"]) == {"provider_clearing": 1970000, "provider_fees": 30000, "platform_revenue": -1860465, "vat_payable": -139535},
      books(o3["reference"]))
denied("nothing to buy when every room is theirs", "select train_buy('depth', 30, 'NG')", BUYER, "already_yours")
check("...but more time is", "reference" in ask("select train_buy('all', 30, 'NG')", BUYER))

c = ask(f"select train_admin_customer('{BUYER}')", SUPPORT)
g = next(x for x in c["grants"] if x["bundle"] == "all")
check("the console shows what was paid", g["source"] == "purchase" and g["paid"]["amount_minor"] == 2000000 and g["paid"]["refund"] is None, g)
check("...and that no paid level was played", g["played"] == {"levels": 0, "first": None}, g)
sql(f"insert into train_runs (user_id, room, level, score, passed, day, at) select '{BUYER}', 'shots', n, 6, true, current_date, now() + make_interval(secs => n)"
    " from generate_series(1, 5) n")
sql(f"insert into train_runs (user_id, room, level, score, passed, day, at) values ('{BUYER}', 'shots', 6, 6, true, current_date, now() - interval '9 days')")
played = [x for x in ask(f"select train_admin_customer('{BUYER}')", SUPPORT)["grants"] if x["id"] == g["id"]][0]["played"]
check("only paid levels finished since the purchase count", played["levels"] == 2 and played["first"], played)
sql(f"update train_grants set revoked_at = now() - interval '1 second' where id = '{g['id']}'")
check("...and only while the pass was open", [x for x in ask(f"select train_admin_customer('{BUYER}')", SUPPORT)["grants"] if x["id"] == g["id"]][0]["played"]["levels"] == 0)
sql(f"update train_grants set revoked_at = null where id = '{g['id']}'")
sql(f"delete from train_runs where user_id = '{BUYER}' and level < 7 and room = 'shots'")
denied("support can't refund", f"select train_admin_refund('{g['id']}')", SUPPORT, "staff_only")
r = ask(f"select train_admin_refund('{g['id']}')", ADMIN)
check("a refund closes the pass", r["amount_minor"] == 2000000 and days_left(BUYER, "all") == "", r)
check("...and asking again is the same refund", ask(f"select train_admin_refund('{g['id']}')", ADMIN)["refund_id"] == r["refund_id"])
body = json.dumps({"refund_id": r["refund_id"], "provider_refund_id": "77"})
sql(f"select private.ac_refund_started('{body}')")
denied("once it is sent, not twice", f"select train_admin_refund('{g['id']}')", ADMIN, "already_refunded")
sql("select private.ac_refund_result('" + json.dumps({"provider_refund_id": "77", "status": "processed"}) + "')")
b = books(o3["reference"])
check("refunded: the books keep only the fee", sql(f"select status from payments where reference = '{o3['reference']}'")[1] == "refunded"
      and b == {"provider_clearing": -30000, "provider_fees": 30000, "platform_revenue": 0, "vat_payable": 0, "refunds_in_flight": 0}, b)
gift = ask(f"select train_admin_grant('{BUYER}', 'depth')", ADMIN)["grants"]
gift = next(x for x in gift if x["bundle"] == "depth")
denied("a gift can't be refunded", f"select train_admin_refund('{gift['id']}')", ADMIN, "not_bought")
denied("...or sold to its owner", "select train_buy('depth', 30, 'NG')", BUYER, "already_yours")
shops = ask("select train_admin()", SUPPORT)["shops"]
check("sales so far", (shops[1]["sold"], shops[1]["taken_minor"]) == (2, 300000), shops)
for _ in range(6):
    ask("select train_buy('defence', 30, 'NG')", BUYER)
denied("ten tries an hour", "select train_buy('defence', 30, 'NG')", BUYER, "rate_limited")
ask("select train_admin_shop('NG', false)", ADMIN)

# Cameroon, through Fapshi.
CAM = str(uuid.uuid4())
sql(f"insert into auth.users (id, email) values ('{CAM}', 'train_cam@example.com');"
    f"insert into profiles (id, username, display_name) values ('{CAM}', 'train_cam', 'Train Cameroon')"
    f" on conflict (id) do update set username = excluded.username")


def prices(rows) -> str:
    return "'" + json.dumps([{"bundle": b, "days": d, "amount_minor": a} for b, d, a in rows]) + "'::jsonb"


for name, rows in (("a bundle nobody has", [("nope", 30, 100000)]), ("90 days", [("all", 90, 100000)]), ("half a franc", [("all", 30, 100050)]),
                   ("under 100 francs", [("all", 30, 9900)]), ("nothing at all", []), ("a price below zero", [("all", 30, -100000)])):
    denied(f"a price list with {name} is refused", f"select train_admin_pricing('CM', {prices(rows)})", ADMIN, "price")
ask(f"select train_admin_pricing('CM', {prices([('all', 30, 150000), ('attack', 30, 70000)])})", ADMIN)
check("new prices show at once", [(x["bundle"], x["amount_minor"]) for x in ask("select train_shop('CM')", ANON)["prices"]] == [("attack", 70000), ("all", 150000)])
ask("select train_admin_shop('CM', true)", ADMIN)
denied("what was taken off the list isn't sold", "select train_buy('depth', 30, 'CM')", CAM, "no_such_offer")
m = ask("select train_buy('all', 30, 'CM')", CAM)
check("an order in francs, for Fapshi", (m["provider"], m["charge_minor"], m["currency"]) == ("fapshi", 150000, "XAF"), m)
ok, out = settle(m["reference"], 150000, currency="XAF")
check("Paystack's word can't settle it", not ok and "not_found" in out, out)
ask(f"select train_admin_pricing('CM', {prices([('all', 30, 200000)])})", ADMIN)
ok, out = settle(m["reference"], 150000, fees=4500, currency="XAF", provider="fapshi")
check("paid at the price they were shown", ok and days_left(CAM, "all") == "30", out)
check("the books, in francs", books(m["reference"]) == {"provider_clearing": 145500, "provider_fees": 4500, "platform_revenue": -150000}, books(m["reference"]))
g = ask(f"select train_admin_customer('{CAM}')", SUPPORT)["grants"][0]
denied("no refund to confirm before one is asked for", f"select train_admin_refund_sent('{g['id']}')", ADMIN, "nothing_to_send")
r = ask(f"select train_admin_refund('{g['id']}')", ADMIN)
check("a mobile money refund closes the pass and waits for a person", r["provider"] == "fapshi" and days_left(CAM, "all") == "")
sql(f"update private.academy_refunds set created_at = now() - interval '1 hour' where id = '{r['refund_id']}'")
check("the tick never sends it to Paystack", r["refund_id"] not in sql("select private.ac_tick_open('{}')")[1])
denied("support can't say it was sent", f"select train_admin_refund_sent('{g['id']}')", SUPPORT, "staff_only")
g = ask(f"select train_admin_refund_sent('{g['id']}')", ADMIN)["grants"][0]
check("sent by hand: refunded", g["paid"]["refund"] == "processed" and books(m["reference"])["provider_clearing"] == -4500, g)
denied("...once", f"select train_admin_refund_sent('{g['id']}')", ADMIN, "nothing_to_send")
old = [ask("select train_buy('all', 30, 'CM')", CAM)["reference"] for _ in range(3)]
sql(f"update payments set created_at = now() - interval '10 minutes', status = 'failed' where reference = '{old[0]}';"
    f"update payments set created_at = now() - interval '26 hours' where reference = '{old[1]}'")
t = json.loads(sql("select private.ac_tick_pending('{}')")[1])
check("the tick asks Fapshi about open and failed links, not dead or new ones",
      old[0] in t["fapshi"] and old[1] not in t["fapshi"] and old[2] not in t["fapshi"] and not set(old) & set(t["verify"]), t)
check("a link past its day is abandoned", sql(f"select status from payments where reference = '{old[1]}'")[1] == "abandoned")
check("staff can try it while it is off", "reference" in ask("select train_buy('all', 30, 'NG')", ADMIN))
# Payment links: Fapshi's own pages, watched for payments.
def seen(link: str, *paid, first=False, **over) -> dict:
    body = {"link_id": link, "title": "Ocheso", "fixed_minor": 100000, **over,
            "payments": [{"name": n, "amount_minor": a, "received_minor": a * 97 // 100, "at": t} for n, a, t in paid]}
    return json.loads(sql("select private.train_paylink_seen($j$" + json.dumps(body) + "$j$)")[1])


def person(tag: str, name: str) -> str:
    who = str(uuid.uuid4())
    sql(f"insert into auth.users (id, email) values ('{who}', '{tag}@example.com');"
        f"insert into profiles (id, username, display_name) values ('{who}', '{tag}', '{name}')"
        f" on conflict (id) do update set username = excluded.username, display_name = excluded.display_name")
    return who


def cm() -> dict:
    return next(x for x in ask("select train_admin()", ADMIN)["shops"] if x["country"] == "CM")


def pay(ref: str, who: str) -> dict:
    return ask(f"select train_payment('{ref}')", who)


LK, LK2 = "91816194", "91816195"
JOEL, AMA, AMA2, WALK = person("link_joel", "Joël Egbe"), person("link_ama", "Ama Ngu"), person("link_ama2", "Ngu Ama"), person("link_walk", "Someone Else")
ask(f"select train_admin_pricing('CM', {prices([('attack', 30, 100000), ('defence', 30, 100000), ('all', 30, 200000)])})", ADMIN)
denied("support can't switch how people pay", "select train_admin_pay_by('CM', 'link')", SUPPORT, "staff_only")
denied("nor set a link", f"select train_admin_pay_link('CM', 100000, '{LK}')", SUPPORT, "staff_only")
denied("Paystack's shop has no links", "select train_admin_pay_by('NG', 'link')", ADMIN, "no_such_shop")
denied("a link needs a price", f"select train_admin_pay_link('CM', 123400, '{LK}')", ADMIN, "no_such_price")
denied("only a link's number", "select train_admin_pay_link('CM', 100000, 'https://evil.com')", ADMIN, "bad_link")
ask(f"select train_admin_pay_link('CM', 100000, '{LK}')", ADMIN)
ask("select train_admin_pay_by('CM', 'link')", ADMIN)
shop = ask("select train_shop('CM')", ANON)
check("only prices with a link can be paid", shop["pay_by"] == "link" and {x["bundle"]: x["payable"] for x in shop["prices"]} == {"attack": True, "defence": True, "all": False}, shop)
denied("...and the rest say so", "select train_buy('all', 30, 'CM')", JOEL, "no_link")
r = seen(LK, ("Old Customer", 100000, "t0"), ("Joel Egbe", 100000, "t0"))
check("what was paid before the link was added is nobody's", r == {"opened": [], "loose": 0} and cm()["loose"] == [], r)

o = ask("select train_buy('attack', 30, 'CM')", JOEL)
again = ask("select train_buy('attack', 30, 'CM')", JOEL)
check("asking again gives the same order", o["provider"] == "fapshi_link" and again["reference"] == o["reference"], (o, again))
link = pay(o["reference"], JOEL)["link"]
check("the order says where to pay and what to type", link["url"] == f"https://pay.fapshi.com/{LK}" and len(link["code"]) == 13, link)
check("nobody else can see it", pay(o["reference"], AMA) in ("", {}, None))
check("the old payment under the same name isn't used for it", seen(LK, ("Old Customer", 100000, "t0"), ("Joel Egbe", 100000, "t0"))["opened"] == [])
typed = link["code"].lower().replace(" ", "-")
r = seen(LK, (f"joel {typed}", 100000, "t1"), ("Joel Egbe", 100000, "t0"))
check("the code opens the bundle, however it is typed", r["opened"] == [o["reference"]] and days_left(JOEL, "attack") == "30", r)
check("...and the page has nothing left to show", pay(o["reference"], JOEL)["status"] == "success" and pay(o["reference"], JOEL)["link"] is None)
check("what Fapshi kept is a fee", books(o["reference"]) == {"provider_clearing": 97000, "provider_fees": 3000, "platform_revenue": -100000}, books(o["reference"]))
seen(LK, (f"joel {typed}", 100000, "t1"))
check("reading it again changes nothing", days_left(JOEL, "attack") == "30")
r = seen(LK, (f"joel {typed}", 100000, "t2"))
check("paying twice on one code waits for staff, who see whose it is", r == {"opened": [], "loose": 1} and cm()["loose"][0]["maybe"][0]["username"] == "link_joel", cm()["loose"])
twice = cm()["loose"][0]["id"]
denied("support can't place a payment", f"select train_admin_link_assign({twice}, 'link_joel', 'attack', 30)", SUPPORT, "staff_only")
denied("nobody by that name", f"select train_admin_link_assign({twice}, 'nobody_here', 'attack', 30)", ADMIN, "no_such_account")
ask(f"select train_admin_link_assign({twice}, 'LINK_JOEL@example.com', 'attack', 30)", ADMIN)
check("placed by hand: thirty more days", days_left(JOEL, "attack") == "60" and cm()["loose"] == [], days_left(JOEL, "attack"))
denied("...once", f"select train_admin_link_assign({twice}, 'link_joel', 'attack', 30)", ADMIN, "already_placed")

a1 = ask("select train_buy('attack', 30, 'CM')", AMA)["reference"]
r = seen(LK, ("NGU  Áma", 100000, "t3"))
check("their own name works too, in any order", r["opened"] == [a1], r)
a2 = [ask("select train_buy('defence', 30, 'CM')", w)["reference"] for w in (AMA, AMA2)]
r = seen(LK, ("Ama Ngu", 100000, "t4"))
check("two waiting under one name: nobody guesses", r == {"opened": [], "loose": 1} and len(cm()["loose"][0]["maybe"]) == 2, r)
ask(f"select train_admin_link_assign({cm()['loose'][0]['id']}, 'link_ama2', 'defence', 30)", ADMIN)
check("placing it closes their waiting order", pay(a2[1], AMA2)["status"] == "success" and pay(a2[0], AMA)["status"] == "initialized")

w = ask("select train_buy('attack', 30, 'CM')", WALK)["reference"]
code = pay(w, WALK)["link"]["code"]
r = seen(LK, (code, 50000, "t5"))
check("too little money opens nothing", r == {"opened": [], "loose": 1} and pay(w, WALK)["status"] == "initialized", r)
ask(f"select train_admin_link_dismiss({cm()['loose'][0]['id']})", ADMIN)
check("...and can be taken off the list", cm()["loose"] == [])
ask(f"select train_admin_pay_link('CM', 100000, '{LK2}')", ADMIN)
check("changing the link leaves a waiting order on the old one", pay(w, WALK)["link"]["id"] == LK)
sql(f"update train_pay_pages set checked_at = null; update payments set status = 'abandoned' where reference = '{w}'")
due = json.loads(sql("select private.train_paylink_due('{}')")[1])["links"]
check("both links are read, not at every knock", sorted(due) == [LK, LK2] and json.loads(sql("select private.train_paylink_due('{}')")[1])["links"] == [], due)
check("...nor for each person waiting", json.loads(sql("select private.train_paylink_due('{\"link_id\": \"" + LK + "\"}')")[1])["links"] == [])
json.loads(sql("select private.train_paylink_seen('{\"link_id\": \"" + LK + "\", \"problem\": \"link_unreadable\"}')")[1])
check("trouble reading is told", pay(w, WALK)["link"]["trouble"] is True)
r = seen(LK, (code, 100000, "t6"))
check("paid late on the old link still opens", r["opened"] == [w] and days_left(WALK, "attack") == "30", r)
g = ask(f"select train_admin_customer('{WALK}')", SUPPORT)["grants"][0]
r = ask(f"select train_admin_refund('{g['id']}')", ADMIN)
ask(f"select train_admin_refund_sent('{g['id']}')", ADMIN)
check("a link payment is refunded by hand", r["provider"] == "fapshi_link" and books(w)["provider_clearing"] == -3000, books(w))
denied("customers can't call the settling", "select private.train_link_settle(1, gen_random_uuid())", JOEL, "permission denied")
denied("nor read the payments", "select * from train_link_payments", JOEL, "permission denied")
ask("select train_admin_pay_by('CM', 'checkout')", ADMIN)
check("back to the checkout, the links kept", ask("select train_buy('all', 30, 'CM')", JOEL)["provider"] == "fapshi" and cm()["links"][0]["url"].endswith(LK2))
# Referral codes.
def code_save(code: str, new: bool = True, **change) -> str:
    return f"select train_admin_code('{code}', '{json.dumps(change)}', {str(new).lower()})"


def use(code: str, who: str) -> dict:
    return ask(f"select train_code_use('{code}')", who)


def the_code(code: str) -> dict:
    return next(x for x in ask("select train_admin()", ADMIN)["codes"] if x["code"] == code)


NEW, NEW2, NEW3, OLD, GUESS = (person(t, f"Code {t}") for t in ("cnew", "cnew2", "cnew3", "cold", "cguess"))
sql(f"update profiles set created_at = now() - interval '8 days' where id = '{OLD}'")
denied("support can't write a code", code_save("OPEN30", bundle="all", days=30), SUPPORT, "staff_only")
denied("nor can a customer", code_save("OPEN30", bundle="all", days=30), NEW, "staff_only")
denied("a visitor can't use one", "select train_code_use('OPEN30')", ANON, "permission denied")
denied("nobody reads the table", "select * from train_codes", NEW, "permission denied")
for name, change, says in (("nothing", {}, "gives_nothing"), ("a bundle nobody has", {"bundle": "nope"}, "no_such_bundle"),
                           ("everything free of charge by discount", {"off": 100}, "check"), ("no days at all", {"off": 10, "days": 0}, "check")):
    denied(f"a code that gives {name} is refused", code_save("BAD-1", **change), ADMIN, says)
denied("a code is letters and numbers", code_save("no!", bundle="all"), ADMIN, "bad_code")
ask(code_save("open 30", bundle="all", days=30, open_all=True, new_only=True, max_uses=2, note="Buea club"), ADMIN)
c = the_code("OPEN30")
check("an admin writes a code as they please", (c["bundle"], c["days"], c["open_all"], c["max_uses"], c["used"], c["active"], c["made_by"])
      == ("all", 30, True, 2, 0, True, "train_admin"), c)
denied("the same one can't be written twice", code_save("Open30", bundle="all"), ADMIN, "code_taken")
denied("only one that exists can be changed", code_save("NOPE30", False, active=False), ADMIN, "no_such_code")
g = ask("select train_code(' open30 ')", ANON)
check("a visitor sees what it gives, not who it is for", (g["ok"], g["name"], g["days"], g["open_all"]) == (True, "Everything", 30, True)
      and "note" not in g and "used" not in g, g)
check("an unknown code is an answer, not an error", ask("select train_code('WHAT')", ANON) == {"ok": False, "says": "We don't know that code. Check the spelling."})
g = use("open30", NEW)
check("used: every level is open at once", g["ok"] and not g["again"] and g["ends_at"] and days_left(NEW, "all") == "30"
      and len(ask("select train_level('endings', 10)", NEW)["items"]) == 6, g)
check("...and the games limit goes up", ask("select train_read()", NEW)["a_day"] == 50)
g = use("OPEN30", NEW)
check("the same person again: the same answer, nothing more", g["again"] and days_left(NEW, "all") == "30" and the_code("OPEN30")["used"] == 1, g)
check("an account that isn't new is refused", use("OPEN30", OLD)["says"] == "That code is for new accounts only.")
check("someone else can use it", use("OPEN30", NEW2)["ok"])
check("until it has been used enough", "as many times" in use("OPEN30", NEW3)["says"] and "as many times" in ask("select train_code('OPEN30')", ANON)["says"])
ask(code_save("OPEN30", False, max_uses=None, days=7), ADMIN)
check("a change is for the next people", use("OPEN30", NEW3)["ok"] and days_left(NEW3, "all") == "7" and days_left(NEW, "all") == "30")
ask(code_save("OPEN30", False, active=False), ADMIN)
c = the_code("OPEN30")
check("switched off, nobody new gets in", "don't know" in ask("select train_code('OPEN30')", ANON)["says"] and c["note"] == "Buea club" and c["days"] == 7
      and len(c["people"]) == 3 and days_left(NEW2, "all") == "30", c)
ask(code_save("LATE", bundle="attack", closes_at="2020-01-01T00:00:00Z"), ADMIN)
check("a code past its day has ended", use("LATE", OLD)["says"] == "That code has ended.")

ask(code_save("HALF", off=50, days=60), ADMIN)
check("a code can be a lower price only", use("HALF", OLD)["ok"] and days_left(OLD, "all") == "")
shop = ask("select train_shop('CM')", OLD)
x = next(p for p in shop["prices"] if p["bundle"] == "all")
check("their shop shows it, nobody else's does", (shop["off"], x["amount_minor"], x["full_minor"]) == (50, 100000, 200000)
      and next(p for p in ask("select train_shop('CM')", ANON)["prices"] if p["bundle"] == "all")["amount_minor"] == 200000, shop)
ask("select train_admin_shop('CM', true)", ADMIN)
m = ask("select train_buy('all', 30, 'CM')", OLD)
check("and their order carries it", m["charge_minor"] == 100000, m)
ok, out = settle(m["reference"], 100000, fees=3000, currency="XAF", provider="fapshi")
check("paid at the lower price: open, and the code counts a buyer", ok and days_left(OLD, "all") == "30" and the_code("HALF")["bought"] == 1
      and books(m["reference"])["platform_revenue"] == -100000, out)
ask(code_save("MORE", bundle="all", days=10), ADMIN)
check("a code adds to the end of what they paid for", use("MORE", OLD)["ok"] and days_left(OLD, "all") == "40", days_left(OLD, "all"))
ask("select train_admin_pay_by('CM', 'link')", ADMIN)
check("a payment link has one set price, so none is taken off", ask("select train_shop('CM')", OLD)["off"] == 0)
ask("select train_admin_pay_by('CM', 'checkout')", ADMIN)
sql(f"update train_code_uses set off_until = now() - interval '1 second' where user_id = '{OLD}' and code = 'HALF'")
check("the lower price ends on its day", ask("select train_shop('CM')", OLD)["off"] == 0)
check("whole francs, and never under 100", sql("select private.train_price(100000, 33, 'XAF'), private.train_price(20000, 90, 'XAF'), private.train_price(500, 15, 'USD')")[1]
      == "67000|10000|425")

ask(f"select train_admin_grant('{GUESS}', 'all')", ADMIN)
check("not spent on someone who has it all", "already opens" in use("MORE", GUESS)["says"] and the_code("MORE")["used"] == 1)
ask(code_save("GIFT", bundle="depth"), ADMIN)
use("GIFT", NEW)
g = next(x for x in ask(f"select train_admin_customer('{NEW}')", SUPPORT)["grants"] if x["bundle"] == "depth")
check("no end date, and the console says which code", g["ends_at"] is None and g["code"] == "GIFT", g)
for _ in range(19):
    use("WRONG", GUESS)
ok, out = sql("select train_code_use('WRONG')", GUESS)
check("twenty guesses an hour", not ok and "too many requests" in out, out)

# -- Moving up: what is left of a narrower pass comes along ------------------
def buy(who: str, bundle: str, days: int, amount: int) -> str:
    ref = ask(f"select train_buy('{bundle}', {days}, 'CM')", who)["reference"]
    ok, out = settle(ref, amount, fees=0, currency="XAF", provider="fapshi")
    if not ok:
        check(f"buying {bundle}", False, out)
    return ref


def age(who: str, days: int) -> None:
    sql(f"update train_grants set starts_at = starts_at - interval '{days} days', created_at = created_at - interval '{days} days', "
        f"ends_at = ends_at - interval '{days} days' where user_id = '{who}'")


def mails(who: str, kind: str) -> list:
    return ask(f"select coalesce(jsonb_agg(data order by id), '[]') from private.mail_outbox where to_user = '{who}' and kind = '{kind}'")


# The tests above changed Cameroon's prices: back to 1,000 and 2,000 francs.
sql("delete from train_prices where country = 'CM'; insert into train_prices values ('CM', 'attack', 30, 100000), "
    "('CM', 'defence', 30, 100000), ('CM', 'depth', 30, 100000), ('CM', 'all', 30, 200000), ('CM', 'all', 365, 1500000)")
UP = person("moving_up", "Moving Up")
first = buy(UP, "depth", 30, 100000)
check("a receipt goes out once", [(m["name"], m["days"], m["amount_minor"], m["reference"], m["moved"]) for m in mails(UP, "train-paid")]
      == [("Depth", 30, 100000, first, None)], mails(UP, "train-paid"))
settle(first, 100000, fees=0, currency="XAF", provider="fapshi")
check("...not again when the provider repeats itself", len(mails(UP, "train-paid")) == 1)
age(UP, 10)
shop = ask("select train_shop('CM')", UP)
check("the shop says what 20 days of Depth become", shop["moves"] == [{"to": "all", "bundle": "depth", "name": "Depth", "days": 20, "gives": 10}], shop["moves"])
check("...to nobody else", ask("select train_shop('CM')", ANON)["moves"] == [] and ask("select train_shop('CM')", OLD)["moves"] == [])
up = buy(UP, "all", 30, 200000)
check("Everything runs 40 days, and Depth is closed", days_left(UP, "all") == "40" and days_left(UP, "depth") == "", days_left(UP, "all"))
check("the receipt says so", mails(UP, "train-paid")[1]["moved"] == [{"name": "Depth", "days": 20, "gives": 10}])
check("...and so does the page they come back to", ask(f"select train_payment('{up}')", UP)["moved_days"] == 10)
grants = {g["bundle"]: g for g in ask(f"select train_admin_customer('{UP}')", SUPPORT)["grants"]}
check("the console says where Depth went", grants["depth"]["moved"] == {"days": 10, "name": "Everything"} and grants["all"]["moved"] is None, grants)
age(UP, 5)
sql(f"update train_grants set revoked_at = revoked_at - interval '5 days' where user_id = '{UP}' and revoked_at is not null")
ask(f"select train_admin_refund('{grants['all']['id']}')", ADMIN)
check("refunded: Depth is back with its 20 days", days_left(UP, "depth") == "20" and days_left(UP, "all") == "", days_left(UP, "depth"))

BACK = person("back", "Going Back")
buy(BACK, "attack", 30, 100000)
buy(BACK, "defence", 30, 100000)
ask(f"select train_admin_grant('{BACK}', 'depth', 20)", ADMIN)
buy(BACK, "all", 30, 200000)
check("two passes both come along; a gift runs on", days_left(BACK, "all") == "60" and days_left(BACK, "depth") == "20", days_left(BACK, "all"))
grants = {g["bundle"]: g for g in ask(f"select train_admin_customer('{BACK}')", SUPPORT)["grants"]}
ask(f"select train_admin_refund('{grants['attack']['id']}')", ADMIN)
check("refunding one of them takes its days back out", days_left(BACK, "all") == "45" and days_left(BACK, "attack") == "", days_left(BACK, "all"))

# -- The account page ---------------------------------------------------------
mine = ask("select train_mine()", BACK)
check("one line for each bundle that is open", [(p["bundle"], p["active"]) for p in mine["passes"]] == [("depth", True), ("all", True)], mine)
check("every payment, the refund marked", sorted((p["name"], p["refund"]) for p in mine["payments"])
      == [("Attack", "pending"), ("Defence", None), ("Everything", None)], mine["payments"])
denied("a visitor has none", "select train_mine()", ANON, "permission denied")
who = ask("select train_home()", BACK)["me"]
check("the app hears who it is", who["display_name"] == "Going Back" and set(who) == {"username", "display_name", "country"}, who)
check("...and a visitor is nobody", ask("select train_home()", ANON)["me"] is None)

# -- Before the end, and after ------------------------------------------------
sql("delete from private.mail_outbox")
SOON = person("soon", "Ending Soon")
buy(SOON, "attack", 30, 100000)
tell = lambda: sql("select private.train_pass_mail()")[1]
told = lambda: (len(mails(SOON, "train-ending")), len(mails(SOON, "train-ended")))
tell()
check("thirty days left: nothing to say", told() == (0, 0))
age(SOON, 27)
tell(), tell()
check("three days left: said once", told() == (1, 0) and mails(SOON, "train-ending")[0]["bundle"] == "attack", told())
buy(SOON, "attack", 30, 100000)
age(SOON, 4)
tell()
check("carried on: the old pass ending is not news", told() == (1, 0), told())
age(SOON, 26)
tell()
check("the next end is", told() == (2, 0), told())
age(SOON, 4)
tell(), tell()
check("ended: said once", told() == (2, 1), told())
line = ask("select train_mine()", SOON)["passes"]
check("and the account page still shows it, ended", [(p["bundle"], p["active"]) for p in line] == [("attack", False)] and line[0]["ends_at"], line)
WIDE = person("wide", "Wide Open")
ask(f"select train_admin_grant('{WIDE}', 'attack', 30)", ADMIN)
ask(f"select train_admin_grant('{WIDE}', 'all')", ADMIN)
age(WIDE, 28)
check("nothing is said while a wider one keeps it open", tell() == "0")
WEEK = person("week", "One Week")
ask(f"select train_admin_grant('{WEEK}', 'all', 7)", ADMIN)
age(WEEK, 5)
check("nor about a week's trial", tell() == "0")
check("one that ended long ago is left alone", sql(f"update train_grants set revoked_at = null, told_end_at = null, "
      f"ends_at = now() - interval '9 days', starts_at = now() - interval '39 days', created_at = now() - interval '39 days' "
      f"where user_id = '{SOON}'")[0] and tell() == "0")
denied("customers can't call it", "select private.train_pass_mail()", SOON, "permission denied")

# -- Usernames ----------------------------------------------------------------
def signed_up(email: str, name: str | None) -> list:
    i = str(uuid.uuid4())
    meta = json.dumps({"full_name": name} if name else {}, ensure_ascii=False)
    ok, out = sql(f"insert into auth.users (id, email, raw_user_meta_data) values ('{i}', '{email}', '{meta}')")
    return ask(f"select jsonb_build_array(username, display_name) from profiles where id = '{i}'") if ok else [out, ""]


u, d = signed_up("private.person@example.com", None)
check("a new username says nothing about the email", u.startswith("player_") and d == u and len(u) == 15, (u, d))
u, d = signed_up("x@example.com", "Élodie Ngo-Béa")
check("it comes from the name given", u.startswith("elodiengobea_") and d == "Élodie Ngo-Béa", (u, d))
u, d = signed_up("y@example.com", "Maximiliana Konstantinopolou")
check("...and always fits", len(u) == 24, u)

check("the whole ledger still balances", sql("select coalesce(sum(amount_minor), 0) from private.ledger_entries")[1] == "0")

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
