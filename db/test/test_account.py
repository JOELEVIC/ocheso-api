#!/usr/bin/env python3
"""
Deleting an account (db/account.sql): what stops it, what goes, what stays.

    python3 db/test/test_account.py [postgres-url]
"""

from __future__ import annotations

import json
import uuid

from people import ANON, ask, check, denied, finish, person, quote, sql


def do(statement: str, who: str | None = None) -> str:
    ok, out = sql(statement, who)
    if not ok:
        raise SystemExit(f"setup failed: {statement}\n{out}")
    return out


def count(table: str, where: str) -> int:
    return int(do(f"select count(*) from {table} where {where}"))


GO, RIVAL, COACH, BOSS = person("gogo"), person("rival"), person("coach"), person("boss")
DELETE = "select account_delete('DELETE')"


def blocks(who: str) -> list[str]:
    return [b["code"] for b in ask("select account_deletion()", who)["blocks"]]


def event(owner: str, title: str, status: str) -> str:
    tid = do("insert into tournaments (owner_id, title, game, variant, format, clock_base_s, clock_increment_s, starts_at, rounds_count) "
             f"values ('{owner}', '{title}', 'chess', 'standard', 'swiss', 600, 5, now() + interval '1 day', 3) returning id")
    do(f"alter table tournaments disable trigger user; update tournaments set status = '{status}' where id = '{tid}'; alter table tournaments enable trigger user")
    return tid


def lesson(student: str, status: str) -> str:
    return do("insert into lessons (coach_id, student_id, kind, during, minutes, price_minor, currency, country, status, video_link, coach_notes) values "
              f"('{COACH}', '{student}', 'regular', tstzrange(now() - interval '{lesson.n} hours', now() - interval '{lesson.n - 1} hours'), 60, 500000, 'NGN', 'NG', '{status}', "
              "'https://meet.example.com/abc', 'Works on endings') returning id")


lesson.n = 90

denied("a visitor can't", DELETE, ANON, "permission denied")
denied("the word has to be typed", "select account_delete('delete')", GO, "OA400")
check("nothing in the way of a new account", blocks(GO) == [])

# What stops it, one at a time.
do(f"insert into academy_staff (user_id, role) values ('{GO}', 'support')")
check("staff", blocks(GO) == ["staff"])
denied("...and it is refused, with the reason", DELETE, GO, "staff role")
do(f"delete from academy_staff where user_id = '{GO}'")
org = do("select id from create_organization('go-club', 'Go Club')", GO)
check("an organisation's owner", blocks(GO) == ["owns_org"])
do(f"update org_members set user_id = '{BOSS}', added_by = '{GO}' where org_id = '{org}'")
do(f"insert into org_members (org_id, user_id, role, added_by) values ('{org}', '{GO}', 'staff', '{BOSS}')")
check("...not a member of its team", blocks(GO) == [])
running = event(GO, "Go Open", "registration")
check("an event open for entries", blocks(GO) == ["runs_event"])
do(f"alter table tournaments disable trigger user; update tournaments set status = 'finished' where id = '{running}'; alter table tournaments enable trigger user")
draft = event(GO, "Never held", "draft")
live, soon = event(BOSS, "Live now", "live"), event(BOSS, "Next week", "registration")
for t in (live, soon):
    do(f"insert into participants (tournament_id, user_id, status) values ('{t}', '{GO}', 'approved'), ('{t}', '{RIVAL}', 'approved')")
game = do("insert into games (tournament_id, white_id, black_id, status, position, white_ms, black_ms, ply) "
          f"values ('{live}', '{GO}', '{RIVAL}', 'live', 'x', 1000, 1000, 40) returning id")
check("a game going on", blocks(GO) == ["in_game"] and blocks(RIVAL) == ["in_game"])
do(f"alter table games disable trigger user; update games set status = 'finished', result = 'black' where id = '{game}'; alter table games enable trigger user")

do(f"insert into academy_members (profile_id, birth_year, birth_month, country, timezone, terms_version) values "
   f"('{GO}', 1990, 5, 'NG', 'Africa/Lagos', 'academy-2027-01'), ('{COACH}', 1980, 5, 'NG', 'Africa/Lagos', 'academy-2027-01')")
do(f"insert into coaches (profile_id, headline, bio, currency, status) values ('{COACH}', 'Endings', 'I teach', 'NGN', 'listed')")
booked = lesson(GO, "booked")
check("a booked lesson, for both of them", blocks(GO) == ["lessons"] and blocks(COACH) == ["lessons"])
do(f"alter table lessons disable trigger user; update lessons set status = 'released' where id = '{booked}'; alter table lessons enable trigger user")
legs = [{"kind": "student_credit", "owner": GO, "amount": -5000}, {"kind": "provider_clearing", "amount": 5000}]
do(f"select private.ac_post('NGN', 'credit', {quote(legs)}::jsonb)")
check("money on the account", blocks(GO) == ["money"], blocks(GO))
do(f"select private.ac_post('NGN', 'used', {quote([{**l, 'amount': -l['amount']} for l in legs])}::jsonb)")

pay = do(f"insert into payments (reference, provider, country, payer_id, amount_minor, currency, charge_minor, purpose) values "
         f"('oct-{uuid.uuid4().hex[:20]}', 'fapshi', 'CM', '{GO}', 100000, 'XAF', 100000, 'bundle') returning id")
check("a payment still open", blocks(GO) == ["paying"], blocks(GO))
do(f"update payments set status = 'success', paid_at = now() where id = '{pay}'")
bought = do(f"insert into train_grants (user_id, bundle, ends_at, source) values ('{GO}', 'attack', now() + interval '30 days', 'purchase') returning id")
do(f"insert into train_orders (payment_id, user_id, bundle, days, grant_id) values ('{pay}', '{GO}', 'attack', 30, '{bought}')")
do(f"insert into train_grants (user_id, bundle, source, note) values ('{GO}', 'depth', 'staff', 'For Go, from the club')")

# Everything else they have.
day = "(now() at time zone 'utc')::date"
do(f"insert into train_runs (user_id, room, level, score, passed, day) values ('{GO}', 'shots', 1, 6, true, {day})")
do(f"insert into train_recalls (user_id, day, pieces) values ('{GO}', {day}, 9)")
push = {"start": {"id": str(uuid.uuid4()), "source": "lichess", "username": "gogo"}, "days": {"2026-12-01": {"tried": 5, "right": 5}},
        "games": [{"id": "abcd1234", "at": 1, "url": "https://lichess.org/abcd1234"}]}
ask(f"select train_sync(null, 0, {quote(push)})", GO)
do(f"insert into linked_ratings (profile_id, system, external_id) values ('{GO}', 'lichess', 'gogo')")
do(f"insert into lesson_messages (coach_id, student_id, sender, body) values ('{COACH}', '{GO}', '{GO}', 'My number is')")
do(f"insert into lesson_reviews (lesson_id, coach_id, rating, text) values ('{booked}', '{COACH}', 5, 'From Go with thanks')")
do(f"insert into storage.objects (bucket_id, name, owner) values ('academy-private', '{GO}/id/passport.jpg', '{GO}'), ('academy-private', '{COACH}/id/card.jpg', '{COACH}')")
do(f"insert into private.mail_outbox (kind, to_user, data) values ('academy-reminder', '{GO}', '{{}}')")

asked = ask("select account_deletion()", GO)
check("the page can say what will go", (asked["streak_days"], asked["games"], asked["played"], asked["payments"], len(asked["bundles"])) == (1, 1, 1, 1, 2), asked)

check("deleted", ask(DELETE, GO) == {"deleted": True})
check("the sign-in is gone", count("auth.users", f"id = '{GO}'") == 0)
row = json.loads(do(f"select to_jsonb(p) from profiles p where id = '{GO}'"))
check("the profile is only a placeholder", (row["username"], row["display_name"], row["avatar_url"], row["country"]) == (None, "Deleted player", None, None), row)
check("the game stays, for the other player", count("games", f"id = '{game}' and white_id = '{GO}'") == 1)
check("so does the event that was held", count("tournaments", f"id = '{running}'") == 1 and count("tournaments", f"id = '{draft}'") == 0)
check("out of the event to come, and out of the one going on", count("participants", f"tournament_id = '{soon}' and user_id = '{GO}'") == 0
      and count("participants", f"tournament_id = '{live}' and user_id = '{GO}' and status = 'withdrawn'") == 1)
for table, column in (("train_books", "user_id"), ("train_games", "user_id"), ("train_days", "user_id"), ("train_runs", "user_id"), ("train_recalls", "user_id"),
                      ("linked_ratings", "profile_id"), ("lesson_messages", "student_id"), ("org_members", "user_id"), ("private.mail_outbox", "to_user")):
    check(f"{table}: nothing left", count(table, f"{column} = '{GO}'") == 0)
check("the payment and what it bought stay", count("payments", f"id = '{pay}' and status = 'success'") == 1 and count("train_orders", f"payment_id = '{pay}'") == 1)
check("...but the bundle's time is over", count("train_grants", f"id = '{bought}' and revoked_at is not null") == 1 and count("train_grants", f"user_id = '{GO}'") == 1)
check("the lesson stays in the accounts, without its notes", count("lessons", f"id = '{booked}' and coach_notes is null and video_link is null") == 1)
check("the coach keeps the stars, not the words", count("lesson_reviews", f"lesson_id = '{booked}' and rating = 5 and text is null") == 1)
check("no birth date left", count("academy_members", f"profile_id = '{GO}' and birth_year = 1900 and country = 'NG'") == 1)
check("their files are waiting to be removed, nobody else's", do("select string_agg(path, ',') from private.account_files") == f"{GO}/id/passport.jpg")
check("one email says it's done", do("select string_agg(kind || ' ' || to_email, ',') from private.mail_outbox where to_email is not null") == "account-deleted gogo@example.com")
denied("a token still in somebody's pocket opens nothing", "select account_deletion()", GO, "sign_in")
denied("...saves nothing", f"select train_sync(null, 0, {quote(push)})", GO, "account_closed")
check("...and renames nothing", ask("with u as (update profiles set display_name = 'Back' returning 1) select count(*) from u", GO) == "0")
check("the name can be used again", sql(f"update profiles set username = 'gogo' where id = '{RIVAL}'")[0])

# A coach who taught, then one who never did.
check("a coach can go once all is settled", blocks(COACH) == [] and ask(DELETE, COACH) == {"deleted": True})
check("...off the list, page emptied", count("coaches", f"profile_id = '{COACH}' and status = 'removed' and bio is null and headline is null") == 1)
do(f"insert into academy_members (profile_id, birth_year, birth_month, country, timezone, terms_version) values ('{RIVAL}', 1990, 5, 'NG', 'Africa/Lagos', 'academy-2027-01')")
check("an academy profile with no lessons goes entirely", ask(DELETE, RIVAL) == {"deleted": True} and count("academy_members", f"profile_id = '{RIVAL}'") == 0)

# Storage, once it has a key.
do("create or replace function net.http_delete(url text, params jsonb default '{}', headers jsonb default '{}', body jsonb default null, timeout_milliseconds int default 5000)"
   " returns bigint language sql as $$ insert into net.sent (url, headers) values (url, headers) returning id $$")
do("create or replace function private.ac_secret(p_name text) returns text language sql as $$ select case p_name when 'academy_storage_key' then 'k' else 'https://x.example.com' end $$")
do("select private.account_files_purge()")
check("Storage is asked to remove them", count("net.sent", f"url like '%/academy-private/{GO}/id/passport.jpg'") == 1)
do("insert into net._http_response (id, status_code) select request_id, 200 from private.account_files; select private.account_files_purge()")
check("...and forgotten once it says so", count("private.account_files", "true") == 0)

finish()
