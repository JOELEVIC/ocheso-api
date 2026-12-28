#!/usr/bin/env python3
"""
Acts as different people against db/academy.sql and asserts what each can do:
an adult joining, someone under 18, a stranger, an anonymous visitor, support
staff for one country, and an admin. Every check runs as a real Postgres role
with a JWT subject set, as a request through PostgREST does.

    python3 db/test/test_academy.py [postgres-url]

Needs a database with db/test/supabase_shim.sql and every file of db/apply.sh.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time
import uuid

DB = sys.argv[1] if len(sys.argv) > 1 else "postgresql://postgres@127.0.0.1:55434/ocheso_test"

ADULT, MINOR, EDGE, STRANGER, ADMIN, SUPPORT_NG, SUPPORT_GH, ADMIN2 = (str(uuid.uuid4()) for _ in range(8))
ANON = "anon"
TERMS = "academy-2027-01"

results: list[tuple[bool, str, str]] = []


def sql(statement: str, who: str | None = None) -> tuple[bool, str]:
    prefix = ""
    if who == ANON:
        prefix = "set role anon; set request.jwt.claim.sub = '';"
    elif who is not None:
        prefix = f"set role authenticated; set request.jwt.claim.sub = '{who}';"
    proc = subprocess.run(["psql", DB, "-X", "-v", "ON_ERROR_STOP=1", "-tAq", "-c", prefix + statement],
                          capture_output=True, text=True)
    if proc.returncode == 0:
        return True, proc.stdout.strip()
    return False, proc.stderr.strip()


def report() -> int:
    failed = [r for r in results if not r[0]]
    for passed, name, detail in results:
        print(f"{'ok  ' if passed else 'FAIL'}  {name}" + ("" if passed else f"\n      -> {detail}"))
    print(f"\n{len(results) - len(failed)}/{len(results)} passed")
    return len(failed)


def value(statement: str) -> str:
    ok, out = sql(statement)
    if not ok:
        report()
        raise SystemExit(f"\nsetup query failed: {statement}\n{out}")
    return out


def check(name: str, passed: bool, detail: str = "") -> None:
    results.append((passed, name, detail))


def allowed(name: str, statement: str, who: str, expect: str | None = None) -> str:
    ok, out = sql(statement, who)
    passed = ok and (expect is None or out == expect)
    check(name, passed, out if not passed else "")
    return out


def denied(name: str, statement: str, who: str, says: str | None = None) -> None:
    """Refused outright. `says`: a word the error must contain (an academy code
    arrives as the HINT, which psql prints on its own line)."""
    ok, out = sql(statement, who)
    passed = not ok and (says is None or says in out)
    check(name, passed, f"was allowed: {out!r}" if ok else ("" if passed else f"wrong refusal: {out!r}"))


def q(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def join(who: str, year: int, month: int, country: str = "NG", tz: str = "Africa/Lagos",
         terms: str = TERMS, langs: str = "'{en}'") -> str:
    return (f"select academy_join({year}, {month}, '{country}', {q(tz)}, {langs}::text[], {q(terms)}, null)")


SECRET = value("select secret from private.referee")


def signed(kind: str, body: dict, ttl: int = 60) -> str:
    payload = json.dumps({**body, "kind": kind, "exp": int(time.time()) + ttl}, separators=(",", ":"), sort_keys=True)
    sig = hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{q(payload)}, '{sig}'"


# -----------------------------------------------------------------------------
# Setup: accounts (the auth trigger gives each a profile) and the first admin.
# -----------------------------------------------------------------------------
for uid, email in [(ADULT, "ada@academy.test"), (MINOR, "kid@academy.test"), (EDGE, "edge@academy.test"),
                   (STRANGER, "sam@academy.test"), (ADMIN, "root@academy.test"),
                   (SUPPORT_NG, "ngozi@academy.test"), (SUPPORT_GH, "kofi@academy.test"),
                   (ADMIN2, "second@academy.test")]:
    value(f"insert into auth.users (id, email) values ('{uid}', '{email}')")
value(f"insert into public.academy_staff (user_id, role) values ('{ADMIN}', 'admin')")

today = dt.date.today()
adult_year = today.year - 30
minor_year = today.year - 17
# Turning 18 this very month is in; next month is not.
edge_year, edge_month = today.year - 18, today.month
next_year, next_month = (today.year - 18, today.month + 1) if today.month < 12 else (today.year - 17, 1)

# -----------------------------------------------------------------------------
# The switchboard
# -----------------------------------------------------------------------------
allowed("anyone may read the switchboard",
        "select code || ':' || payments_on || ':' || coalesce(provider, '-') from academy_countries where code = 'NG'",
        ANON, "NG:false:paystack")
allowed("Nigeria is seeded with ₦5,000 an hour minimum and payout floor",
        "select min_price_minor || ':' || payout_min_minor from academy_countries where code = 'NG'", ANON,
        "500000:500000")
denied("nobody switches payments on by writing the table", "update academy_countries set payments_on = true",
       ADULT)
denied("anon can't add a country",
       "insert into academy_countries (code, name, currency, timezone) values ('XX', 'Nowhere', 'XXX', 'UTC')", ANON)
denied("a member can't use the admin function",
       "select academy_set_country('NG', '{\"vat_bps\": 750}'::jsonb, null)", ADULT, "staff_only")

# -----------------------------------------------------------------------------
# Joining
# -----------------------------------------------------------------------------
denied("an anonymous visitor can't join", join(ANON, adult_year, 1), ANON)
denied("someone aged 17 is refused", join(MINOR, minor_year, 1), MINOR, "adults_only")
denied("turning 18 next month is still too young", join(MINOR, next_year, next_month), MINOR, "adults_only")
allowed("turning 18 this month is old enough", join(EDGE, edge_year, edge_month) + " is not null", EDGE, "t")
denied("old terms are refused", join(ADULT, adult_year, 3, terms="academy-2026-01"), ADULT, "terms_outdated")
denied("a made-up time zone is refused", join(ADULT, adult_year, 3, tz="Mars/Olympus"), ADULT, "invalid_timezone")
denied("a malformed language is refused", join(ADULT, adult_year, 3, langs="'{English}'"), ADULT)
denied("a lower-case country is refused", join(ADULT, adult_year, 3, country="ng"), ADULT, "invalid_country")
out = allowed("an adult joins", join(ADULT, adult_year, 3, langs="'{en,yo}'"), ADULT)
check("the answer leaves out the birth date",
      out.startswith("{") and "birth" not in out and '"country": "NG"' in out, out)
denied("joining twice is refused", join(ADULT, adult_year, 3), ADULT, "already_joined")
allowed("joining set the profile's flag", f"select country from profiles where id = '{ADULT}'", ADULT, "NG")
denied("a minor can't get in by inserting a row",
       f"insert into academy_members (profile_id, birth_year, birth_month, country, timezone, terms_version) "
       f"values ('{MINOR}', {minor_year}, 1, 'NG', 'Africa/Lagos', '{TERMS}')", MINOR)
denied("not even the owner of the table can add a minor",
       f"insert into academy_members (profile_id, birth_year, birth_month, country, timezone, terms_version) "
       f"values ('{MINOR}', {minor_year}, 1, 'NG', 'Africa/Lagos', '{TERMS}')", None, "adults_only")

# -----------------------------------------------------------------------------
# Who sees a member, and what they may change
# -----------------------------------------------------------------------------
allowed("a member reads their own row", f"select count(*) from academy_members where profile_id = '{ADULT}'",
        ADULT, "1")
allowed("a stranger can't read it", f"select count(*) from academy_members where profile_id = '{ADULT}'",
        STRANGER, "0")
denied("anon has no access to the members table", "select count(*) from academy_members", ANON)
value(f"insert into academy_staff (user_id, role, country) values ('{SUPPORT_NG}', 'support', 'NG'), "
      f"('{SUPPORT_GH}', 'support', 'GH')")
allowed("support staff for Nigeria see Nigerian members",
        f"select count(*) from academy_members where profile_id = '{ADULT}'", SUPPORT_NG, "1")
allowed("support staff for Ghana don't", f"select count(*) from academy_members where profile_id = '{ADULT}'",
        SUPPORT_GH, "0")

allowed("a member changes their time zone",
        f"update academy_members set timezone = 'Europe/London' where profile_id = '{ADULT}' returning timezone",
        ADULT, "Europe/London")
denied("a member can't give themselves the coach role",
       f"update academy_members set roles = '{{player,coach}}' where profile_id = '{ADULT}'", ADULT)
denied("a member can't change who invited them",
       f"update academy_members set invited_by = '{STRANGER}' where profile_id = '{ADULT}'", ADULT)
denied("a member can't change their birth date",
       f"update academy_members set birth_year = 1950 where profile_id = '{ADULT}'", ADULT)
denied("an unknown visibility field is refused",
       f"update academy_members set visibility = '{{\"email\": \"public\"}}' where profile_id = '{ADULT}'",
       ADULT, "invalid_visibility")
before = value(f"select timezone from academy_members where profile_id = '{ADULT}'")
sql(f"update academy_members set timezone = 'Asia/Tokyo' where profile_id = '{ADULT}'", STRANGER)
check("a stranger's update changes nothing",
      value(f"select timezone from academy_members where profile_id = '{ADULT}'") == before)

allowed("a member adds the Aspiring professional profile",
        "select array_to_string(academy_set_roles(true, false), ',')", ADULT, "player,pro")
allowed("asking for the official profile too keeps player first",
        "select array_to_string(academy_set_roles(true, true), ',')", ADULT, "player,pro,official")
denied("someone who hasn't joined has no roles to set", "select academy_set_roles(true, false)", STRANGER,
       "not_joined")

username = value(f"select username from profiles where id = '{ADULT}'")
allowed("anyone may see a member's public profile",
        f"select academy_profile('{username}') ->> 'country'", ANON, "NG")
value(f"update academy_members set visibility = '{{\"country\": \"private\"}}' where profile_id = '{ADULT}'")
allowed("a private field is left out of the public profile",
        f"select coalesce(academy_profile('{username}') ->> 'country', 'hidden')", ANON, "hidden")
allowed("someone who isn't a member has no academy profile",
        f"select academy_profile((select username from profiles where id = '{STRANGER}')) is null", ANON, "t")

me = json.loads(allowed("academy_me answers in one read", "select academy_me()", ADULT) or "{}")
check("academy_me has the member, the country and the terms, but no birth date",
      bool(me.get("member")) and me.get("country", {}).get("code") == "NG"
      and me.get("terms_version") == TERMS and "birth_year" not in json.dumps(me), json.dumps(me)[:200])
denied("anon can't call academy_me", "select academy_me()", ANON)

# -----------------------------------------------------------------------------
# Waitlists
# -----------------------------------------------------------------------------
allowed("a person joins the wallet waitlist",
        "insert into academy_waitlist (kind, country) values ('wallet', 'NG') returning kind", STRANGER, "wallet")
denied("nobody joins a waitlist in someone else's name",
       f"insert into academy_waitlist (profile_id, kind, country) values ('{ADULT}', 'payments', 'NG')", STRANGER)
allowed("people see only their own waitlists", "select count(*) from academy_waitlist", ADULT, "0")
denied("waitlist sizes are for staff", "select academy_waitlist_counts()", STRANGER, "staff_only")
allowed("staff see waitlist sizes", "select academy_waitlist_counts() -> 0 ->> 'n'", SUPPORT_NG, "1")

# -----------------------------------------------------------------------------
# The admin's switchboard, staff list and audit log
# -----------------------------------------------------------------------------
denied("support staff can't change a country",
       "select academy_set_country('NG', '{\"vat_bps\": 750}'::jsonb, null)", SUPPORT_NG, "staff_only")
allowed("an admin changes a setting",
        "select academy_set_country('NG', '{\"vat_bps\": 750}'::jsonb, null) ->> 'vat_bps'", ADMIN, "750")
denied("switching payments on needs the code typed again",
       "select academy_set_country('NG', '{\"payments_on\": true}'::jsonb, null)", ADMIN, "confirm_required")
denied("the wrong confirmation is refused too",
       "select academy_set_country('NG', '{\"payments_on\": true}'::jsonb, 'GH')", ADMIN, "confirm_required")
allowed("with the code typed again, payments switch on",
        "select academy_set_country('NG', '{\"payments_on\": true}'::jsonb, 'NG') ->> 'payments_on'", ADMIN, "true")
denied("money can't be switched on where there's no provider",
       "select academy_set_country('GH', '{\"payments_on\": true}'::jsonb, 'GH')", ADMIN)
denied("an unknown setting is refused",
       "select academy_set_country('NG', '{\"commission\": 0}'::jsonb, null)", ADMIN, "unknown_field")
denied("commission isn't changed through the country's settings",
       "select academy_set_country('NG', '{\"services\": {\"news\": true, \"commission\": {\"tiers\": [[0, 0]]}}}'::jsonb, null)",
       ADMIN, "commission_elsewhere")
allowed("and saving other services keeps it",
        "select academy_set_country('GH', '{\"services\": {\"guides\": true}}'::jsonb, null) -> 'services' ->> 'guides'",
        ADMIN, "true")
allowed("an admin adds a country",
        "select academy_set_country('KE', '{\"name\": \"Kenya\", \"currency\": \"KES\", \"timezone\": "
        "\"Africa/Nairobi\"}'::jsonb, null) ->> 'payments_on'", ADMIN, "false")
denied("a new country needs a name, a currency and a time zone",
       "select academy_set_country('ZA', '{\"name\": \"South Africa\"}'::jsonb, null)", ADMIN, "country_incomplete")

allowed("every switch is in the audit log",
        "select count(*) from private.academy_audit where action = 'country.set' and subject_id = 'NG'", None, "2")
allowed("the log records who did it and what it was before",
        "select (actor = '" + ADMIN + "')::text || ':' || (before ->> 'payments_on') from private.academy_audit "
        "where action = 'country.set' and after ->> 'payments_on' = 'true'", None, "true:false")
denied("the audit log can't be edited, even by its owner", "update private.academy_audit set action = 'x'", None,
       "append-only")
denied("the audit log can't be deleted from, even by its owner", "delete from private.academy_audit", None,
       "append-only")
denied("the audit log is for admins", "select academy_audit_log(10, null)", SUPPORT_NG, "staff_only")
allowed("an admin reads the audit log, newest first",
        "select academy_audit_log(1, null) -> 0 ->> 'subject_id'", ADMIN, "KE")
denied("nobody reads the audit table directly", "select count(*) from private.academy_audit", ADMIN)

denied("support staff can't grant roles",
       f"select academy_set_staff('{STRANGER}', 'admin', null, true)", SUPPORT_NG, "staff_only")
allowed("an admin grants a role",
        f"select academy_set_staff('{ADMIN2}', 'reviewer', 'NG', true) ->> 'role'", ADMIN, "reviewer")
allowed("granting it again changes nothing",
        f"select count(*) from academy_staff where user_id = '{ADMIN2}'", None, "1")
allowed("staff see their own grants", "select count(*) from academy_staff", ADMIN2, "1")
allowed("admins see everyone's", "select count(*) from academy_staff", ADMIN, "4")
denied("the only admin can't remove themselves",
       f"select academy_set_staff('{ADMIN}', 'admin', null, false)", ADMIN, "last_admin")
denied("staff can't write the staff table directly",
       f"insert into academy_staff (user_id, role) values ('{SUPPORT_NG}', 'admin')", SUPPORT_NG)

# -----------------------------------------------------------------------------
# The dispatcher
# -----------------------------------------------------------------------------
allowed("a signed ac-ping is answered", f"select academy_call({signed('ac-ping', {})}) ->> 'ok'", ANON, "true")
denied("an unsigned request is refused",
       "select academy_call('{\"kind\":\"ac-ping\",\"exp\":9999999999}', 'nope')", ANON)
denied("an expired request is refused", f"select academy_call({signed('ac-ping', {}, ttl=-5)})", ANON)
denied("a kind signed for the autopilot is refused here",
       f"select academy_call({signed('sys-work', {})})", ANON)
denied("an academy kind is refused by the autopilot's dispatcher",
       f"select system_call({signed('ac-ping', {})})", ANON)
denied("an academy kind is refused by the embed dispatcher",
       f"select embed_call({signed('ac-ping', {})})", ANON)


# =============================================================================
# Week 2: ratings, the Index and levels
# =============================================================================
sys.path[:0] = [str(__import__("pathlib").Path(__file__).resolve().parents[2] / "core")]
import random  # noqa: E402

from academy import glicko2 as g2  # noqa: E402
from academy import index as ix  # noqa: E402

# Glicko-2: the SQL copy against the Python reference, 1,000 random games.
rnd = random.Random(2027)
cases = [(rnd.uniform(400, 2800), rnd.uniform(30, 350), rnd.uniform(0.03, 0.09), rnd.uniform(400, 2800),
          rnd.uniform(30, 350), rnd.choice([0, 0.5, 1]), rnd.choice([0, 0, rnd.uniform(0, 400)]))
         for _ in range(1000)]
vals = ",".join(f"({i},{a!r},{b!r},{c!r},{d!r},{e!r},{f!r},{g!r})" for i, (a, b, c, d, e, f, g) in enumerate(cases))
out = value("select string_agg(n || ':' || u.rating || ':' || u.rd || ':' || u.vol, ';' order by n) from (values "
            + vals + ") v(n, r, rd, vol, o, ord, s, d), private.glicko2_update(r, rd, vol, o, ord, s, d) u")
worst = 0.0
for row, case in zip(out.split(";"), cases):
    _, r, rd, vol = row.split(":")
    ref = g2.update(*case)
    worst = max(worst, abs(float(r) - ref.rating), abs(float(rd) - ref.rd), abs(float(vol) - ref.vol) * 1000)
check("Glicko-2 in SQL matches the Python reference to 0.01 over 1,000 games", worst < 0.01, f"worst {worst}")
check("players can't call the Glicko function", not sql("select private.glicko2_update(1500,350,0.06,1500,350,1)",
                                                        ADULT)[0])

levels = value("select string_agg(private.level_of(v)::text, ',' order by v) from unnest(array[0,799,800,999,1000,"
               "1599,1600,2199,2200,2399,2400,2900]) v")
check("levels follow the bands", levels == ",".join(str(ix.level_of(v)) for v in
                                                    [0, 799, 800, 999, 1000, 1599, 1600, 2199, 2200, 2399, 2400, 2900]),
      levels)
check("pools follow the estimated duration",
      value("select string_agg(private.pool_of(b, i), ',') from (values (60,0),(120,2),(600,0),(900,15)) v(b, i)")
      == "bullet,blitz,rapid,classical")

# Linking Lichess and Chess.com: a proof code, then the API's signed answer.
link = json.loads(allowed("a member starts linking Lichess", "select academy_link_start('lichess', 'Ada_Plays')",
                          ADULT) or "{}")
check("the claim has a proof code and the username in lower case",
      str(link.get("proof_code", "")).startswith("OCH-") and link.get("external_id") == "ada_plays", json.dumps(link))
denied("someone not in the academy can't link", "select academy_link_start('lichess', 'sam')", STRANGER, "not_joined")
denied("a nonsense username is refused", "select academy_link_start('lichess', 'a b;c')", ADULT, "invalid_username")
allowed("the owner may check their claim", f"select academy_link_check('{link.get('id')}') ->> 'proof_code'", ADULT,
        link.get("proof_code"))
denied("nobody else may", f"select academy_link_check('{link.get('id')}')", EDGE, "not_found")
denied("a verification signed for someone else is refused",
       f"select academy_call({signed('ac-link-verify', {'by': EDGE, 'link': link.get('id'), 'ratings': {}})})", ANON,
       "not_found")
lichess = {"rapid": {"r": 2000, "games": 300}, "blitz": {"r": 2100, "games": 12}}
allowed("the API's signed check verifies the link",
        f"select academy_call({signed('ac-link-verify', {'by': ADULT, 'link': link.get('id'), 'ratings': lichess})})"
        " ->> 'status'", ANON, "verified")
idx = json.loads(allowed("the Index follows at once", "select academy_ratings() -> 'index'", ADULT) or "{}")
ref = ix.compute([ix.Source("lichess", "rapid", 2000, games=300), ix.Source("lichess", "blitz", 2100, games=12)])
check("the SQL Index matches the Python one (blitz with 12 games doesn't count)",
      idx.get("value") == ref.value and idx.get("confidence") == ref.confidence and idx.get("level") == ref.level
      and len(idx.get("sources", [])) == 1, json.dumps(idx))
check("version 1 is marked provisional", idx.get("provisional") is True)
denied("a player can't write their own Index", f"update ocheso_index set value = 2800 where profile_id = '{ADULT}'",
       ADULT)
denied("a player can't verify their own link by writing the table",
       f"update linked_ratings set status = 'verified' where profile_id = '{ADULT}'", ADULT)

denied("another member can't claim an account someone has proved",
       "select academy_link_start('lichess', 'ada_plays')", EDGE, "already_linked")

cc = json.loads(allowed("linking Chess.com too", "select academy_link_start('chesscom', 'adachess')", ADULT) or "{}")
allowed("verified the same way",
        f"select academy_call({signed('ac-link-verify', {'by': ADULT, 'link': cc.get('id'), 'ratings': {'rapid': {'r': 1600, 'games': 50}}})})"
        " ->> 'status'", ANON, "verified")
two = ix.compute([ix.Source("lichess", "rapid", 2000, games=300), ix.Source("chesscom", "rapid", 1600, games=50)])
allowed("two online sources: medium confidence, the weighted mean",
        "select (academy_ratings() -> 'index' ->> 'value') || ':' || (academy_ratings() -> 'index' ->> 'confidence')",
        ADULT, f"{two.value}:{two.confidence}")
allowed("the daily refresh updates a verified link",
        f"select academy_call({signed('ac-link-refresh', {'link': cc.get('id'), 'ratings': {'rapid': {'r': 1700, 'games': 60}}})})"
        " ->> 'refreshed'", ANON, "true")
allowed("removing a link recomputes the Index", f"select academy_link_remove('{cc.get('id')}')", ADULT)
allowed("back to the Lichess-only Index", "select academy_ratings() -> 'index' ->> 'value'", ADULT, str(ref.value))

# FIDE: the list, the name and birth-year match, the reviewer.
value(f"update profiles set display_name = 'Adaeze Okafor' where id = '{ADULT}'")
denied("an ID not on the list is refused", "select academy_link_start('fide', '8500999')", ADULT, "fide_not_found")
allowed("the API adds a player from Lichess's FIDE mirror",
        f"select academy_call({signed('ac-fide-upsert', {'player': {'fide_id': '8500123', 'name': 'Okafor, Adaeze', 'fed': 'NGR', 'b_year': adult_year, 'standard': 1750, 'rapid': 1700}})}) ->> 'ok'",
        ANON, "true")
value("insert into private.fide_players (fide_id, name, b_year, standard) values (8500777, 'Someone, Else', 1980, 2100)"
      " on conflict do nothing")
denied("someone else's FIDE ID is refused", "select academy_link_start('fide', '8500777')", ADULT, "fide_mismatch")
fide = json.loads(allowed("a matching FIDE ID is claimed", "select academy_link_start('fide', '8500123')", ADULT)
                  or "{}")
check("a claimed FIDE rating carries the list's numbers but no proof code",
      fide.get("status") == "claimed" and fide.get("proof_code") is None
      and fide.get("ratings", {}).get("classical", {}).get("r") == 1750, json.dumps(fide))
allowed("a claimed FIDE rating doesn't count toward the Index", "select academy_ratings() -> 'index' ->> 'value'",
        ADULT, str(ref.value))
denied("a FIDE claim can't be checked automatically", f"select academy_link_check('{fide.get('id')}')", ADULT,
       "not_checkable")
denied("members can't see the review queue", "select academy_link_queue('claimed')", ADULT, "staff_only")
allowed("a Nigeria reviewer sees the claim with the list's row beside it",
        "select academy_link_queue('claimed') -> 0 -> 'fide' ->> 'name'", ADMIN2, "Okafor, Adaeze")
denied("a reviewer for another country can't decide it", f"select academy_verify_link('{fide.get('id')}', true)",
       SUPPORT_GH, "staff_only")
denied("a FIDE claim isn't verified before the player sends an ID document",
       f"select academy_verify_link('{fide.get('id')}', true)", ADMIN2, "id_proof_missing")
denied("an ID document that wasn't uploaded is refused",
       f"select academy_link_id_proof('{fide.get('id')}', '{ADULT}/id/missing.jpg')", ADULT, "invalid_upload")
denied("someone else's path is refused",
       f"select academy_link_id_proof('{fide.get('id')}', '{EDGE}/id/fide.jpg')", ADULT, "invalid_upload")
allowed("the player uploads an ID document for the claim",
        f"insert into storage.objects (bucket_id, name) values ('academy-private', '{ADULT}/id/fide.jpg')", ADULT)
allowed("and sends it", f"select academy_link_id_proof('{fide.get('id')}', '{ADULT}/id/fide.jpg') ->> 'id_proof_sent'",
        ADULT, "true")
denied("nobody else can send it", f"select academy_link_id_proof('{fide.get('id')}', '{ADULT}/id/fide.jpg')", EDGE,
       "not_found")
allowed("the player sees it was sent",
        "select bool_or((x ->> 'id_proof_sent')::boolean) from jsonb_array_elements(academy_ratings() -> 'links') x",
        ADULT, "t")
allowed("the reviewer sees the document's path in the queue",
        "select academy_link_queue('claimed') -> 0 ->> 'id_proof_path'", ADMIN2, f"{ADULT}/id/fide.jpg")
allowed("the reviewer verifies it", f"select academy_verify_link('{fide.get('id')}', true, 'ID checked') ->> 'status'",
        ADMIN2, "verified")
three = ix.compute([ix.Source("lichess", "rapid", 2000, games=300), ix.Source("fide", "classical", 1750),
                    ix.Source("fide", "rapid", 1700)])
allowed("a verified FIDE rating makes the Index high confidence",
        "select (academy_ratings() -> 'index' ->> 'value') || ':' || (academy_ratings() -> 'index' ->> 'confidence')",
        ADULT, f"{three.value}:high")
allowed("the decision is in the audit log",
        f"select count(*) from private.academy_audit where action = 'link.verify' and subject_id = '{fide.get('id')}'",
        None, "1")
allowed("the title tracker counts down from the verified standard rating",
        "select academy_ratings() -> 'titles' -> 'thresholds' -> 0 ->> 'to_go'", ADULT, "250")
allowed("the public profile shows the Index and verified ratings only",
        "select (academy_profile((select username from profiles where id = '" + ADULT + "')) -> 'index' ->> 'level')"
        " || ':' || jsonb_array_length(academy_profile((select username from profiles where id = '" + ADULT
        + "')) -> 'ratings')", ANON, f"{three.level}:2")

# The rating hook: a rated chess game between two members moves both Glicko ratings.
B1, B2, OUT = (str(uuid.uuid4()) for _ in range(3))
for uid, email in [(B1, "b1@academy.test"), (B2, "b2@academy.test"), (OUT, "out@academy.test")]:
    value(f"insert into auth.users (id, email) values ('{uid}', '{email}')")
allowed("a second player joins", join(B1, adult_year, 5) + " is not null", B1, "t")
allowed("a third player joins", join(B2, adult_year, 6) + " is not null", B2, "t")


def play(white: str, black: str, result: str, base: int = 600, inc: int = 0, rated: bool = True) -> str:
    tid = value(f"insert into tournaments (owner_id, title, game, variant, format, clock_base_s, clock_increment_s, "
                f"starts_at, rounds_count) values ('{white}', 'Academy rated', 'chess', 'standard', 'swiss', {base}, "
                f"{inc}, now(), 1) returning id")
    if not rated:
        value(f"update tournaments set rated = false where id = '{tid}'")
    gid = value(f"insert into games (tournament_id, white_id, black_id, status, position, white_ms, black_ms, ply) "
                f"values ('{tid}', '{white}', '{black}', 'live', 'x', 600000, 600000, 20) returning id")
    value(f"select private.finish_game('{gid}', '{result}', 'checkmate')")
    return gid


play(B1, B2, "white")
allowed("the winner's rapid rating went up",
        f"select rating > 1500 and games = 1 from ocheso_ratings where profile_id = '{B1}' and pool = 'rapid'", B1, "t")
allowed("the loser's went down by the same amount",
        f"select round((select rating from ocheso_ratings where profile_id = '{B1}' and pool = 'rapid') + rating) "
        f"from ocheso_ratings where profile_id = '{B2}' and pool = 'rapid'", None, "3000")
exp = g2.update(1500, 350, 0.06, 1500, 350, 1)
allowed("the database used the reference arithmetic",
        f"select round(rating) from ocheso_ratings where profile_id = '{B1}' and pool = 'rapid'", B1,
        str(round(exp.rating)))
allowed("both games are in the history", f"select count(*) from rating_history where pool = 'rapid'", None, "2")
denied("nobody reads another player's ratings table row",
       f"select 1/count(*) from ocheso_ratings where profile_id = '{B1}'", B2)
play(B1, B2, "draw", base=60)
allowed("bullet isn't rated for the academy",
        f"select count(*) from ocheso_ratings where profile_id = '{B1}' and pool <> 'rapid'", None, "0")
play(B1, B2, "draw", rated=False)
allowed("an unrated tournament changes nothing",
        f"select games from ocheso_ratings where profile_id = '{B1}' and pool = 'rapid'", None, "1")
play(B1, OUT, "white", base=3600)
allowed("a game against someone outside the academy changes nothing",
        f"select count(*) from ocheso_ratings where profile_id = '{B1}' and pool = 'classical'", None, "0")
allowed("the Elo rating still moves as before (Platforms untouched)",
        f"select chess_rating <> 1500 from profiles where id = '{B1}'", None, "t")
value(f"update ocheso_ratings set last_at = now() - interval '200 days' where profile_id = '{B2}'")
rd_before = value(f"select rd from ocheso_ratings where profile_id = '{B2}' and pool = 'rapid'")
play(B2, B1, "black")
allowed("idle time widens the deviation before the next game",
        f"select rating_history.rd > 0 from rating_history where profile_id = '{B2}' order by at desc limit 1", None, "t")
check("the idle player's RD was widened before the game counted", rd_before != value(
    f"select rd from ocheso_ratings where profile_id = '{B2}' and pool = 'rapid'"))


# =============================================================================
# Week 3: coaches
# =============================================================================
def coach_field(field: str, who: str = ADULT) -> str:
    return value(f"select private.ac_coach_self('{who}') ->> '{field}'")


denied("someone not in the academy can't apply to coach", "select academy_coach_start()", STRANGER, "not_joined")
allowed("a member starts an application in their country's currency",
        "select (academy_coach_start() ->> 'status') || ':' || (academy_coach_start() ->> 'currency')", ADULT,
        "draft:NGN")
allowed("starting again changes nothing", "select academy_coach_start() ->> 'status'", ADULT, "draft")
denied("below Nigeria's minimum (₦5,000 an hour) is refused",
       "select academy_coach_update('{\"price_minor\": 400000}')", ADULT, "below_min_price")
denied("a trial must be at least half off",
       "select academy_coach_update('{\"price_minor\": 800000, \"trial_price_minor\": 500000}')", ADULT, "trial_too_high")
denied("a trial below half the minimum is refused",
       "select academy_coach_update('{\"price_minor\": 800000, \"trial_price_minor\": 200000}')", ADULT, "below_min_price")
denied("the status isn't the coach's to set", "select academy_coach_update('{\"status\": \"listed\"}')", ADULT,
       "invalid_field")
allowed("the coach sets a profile and prices",
        "select academy_coach_update('{\"headline\": \"FIDE-rated coach for improving adults\", \"bio\": \"Ten years "
        "of teaching in Lagos.\", \"price_minor\": 800000, \"trial_price_minor\": 300000, \"lesson_minutes\": [60, 30, 60]}')"
        " ->> 'lesson_minutes'", ADULT, "[30, 60]")
denied("nobody writes the coaches table directly",
       f"update coaches set status = 'listed', badge = 'verified' where profile_id = '{ADULT}'", ADULT)
denied("availability must not overlap within a day",
       "select academy_coach_set_availability('[{\"weekday\":1,\"start_min\":540,\"end_min\":720},"
       "{\"weekday\":1,\"start_min\":690,\"end_min\":810}]')", ADULT, "availability_overlap")
denied("availability is on a 15-minute grid",
       "select academy_coach_set_availability('[{\"weekday\":1,\"start_min\":541,\"end_min\":720}]')", ADULT,
       "invalid_availability")
week = ",".join(f'{{"weekday":{d},"start_min":540,"end_min":720}}' for d in range(1, 6)) \
    + ',{"weekday":6,"start_min":840,"end_min":1080}'
allowed("weekday mornings and Saturday afternoon",
        f"select jsonb_array_length(academy_coach_set_availability('[{week}]') -> 'availability')", ADULT, "6")
tomorrow = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).date()
off_from, off_to = f"{tomorrow}T00:00:00+01", f"{tomorrow + dt.timedelta(days=1)}T00:00:00+01"
allowed("a day off tomorrow",
        f"select jsonb_array_length(academy_coach_time_off('{off_from}', '{off_to}') -> 'time_off')", ADULT, "1")
denied("time off can't end before it starts", f"select academy_coach_time_off('{off_to}', '{off_from}')", ADULT,
       "invalid_time_off")

# Uploads: the private bucket, each person in their own folder.
allowed("a member uploads their ID into their own folder",
        f"insert into storage.objects (bucket_id, name) values ('academy-private', '{ADULT}/id/passport.jpg')", ADULT)
denied("nobody uploads into someone else's folder",
       f"insert into storage.objects (bucket_id, name) values ('academy-private', '{ADULT}/id/fake.jpg')", EDGE)
denied("only id/ and sample/ folders",
       f"insert into storage.objects (bucket_id, name) values ('academy-private', '{EDGE}/other/x.jpg')", EDGE)
allowed("another member can't see the ID",
        f"select count(*) from storage.objects where name like '{ADULT}/%'", EDGE, "0")
allowed("a reviewer for the coach's country can",
        f"select count(*) from storage.objects where name like '{ADULT}/id/passport%'", ADMIN2, "1")
allowed("support for another country can't",
        f"select count(*) from storage.objects where name like '{ADULT}/%'", SUPPORT_GH, "0")

denied("submitting without an ID is refused", "select academy_coach_submit(null, null, 'https://youtu.be/abc')",
       ADULT, "id_required")
denied("a file that was never uploaded is refused",
       f"select academy_coach_submit('{ADULT}/id/missing.jpg', null, 'https://youtu.be/abc')", ADULT, "id_required")
denied("someone else's upload can't be named",
       f"select academy_coach_submit('{ADULT}/id/passport.jpg', null, 'https://youtu.be/abc')", EDGE, "not_coach")
denied("a sample is needed", f"select academy_coach_submit('{ADULT}/id/passport.jpg', null, null)", ADULT,
       "sample_required")
allowed("the coach submits an ID and a sample link",
        f"select academy_coach_submit('{ADULT}/id/passport.jpg', null, 'https://youtu.be/abc') ->> 'status'",
        ADULT, "submitted")
denied("submitting twice is refused", "select academy_coach_submit(null, null, 'https://youtu.be/abc')", ADULT,
       "already_submitted")

denied("members can't see the coach queue", "select academy_coach_queue('submitted')", EDGE, "staff_only")
denied("support can't either", "select academy_coach_queue('submitted')", SUPPORT_NG, "staff_only")
allowed("the Nigeria reviewer sees the application with the Index beside it",
        "select (academy_coach_queue('submitted') -> 0 -> 'member' ->> 'id') || ':' "
        "|| (academy_coach_queue('submitted') -> 0 -> 'index' ->> 'confidence')", ADMIN2, f"{ADULT}:high")
denied("a reviewer for another country can't decide it", f"select academy_review_coach('{ADULT}', true)",
       SUPPORT_GH, "staff_only")
denied("a refusal needs a note", f"select academy_review_coach('{ADULT}', true, false)", ADMIN2, "note_required")
allowed("ID passed, sample refused: back to draft with the note",
        f"select academy_review_coach('{ADULT}', true, false, 'The video has no sound.') ->> 'status'", ADMIN2,
        "draft")
allowed("the coach reads the note", "select academy_coach() ->> 'review_note'", ADULT, "The video has no sound.")
allowed("the resubmission sends only the sample; the ID stays passed",
        "select (r ->> 'status') || ':' || (r ->> 'id_check') "
        "from academy_coach_submit(null, null, 'https://youtu.be/xyz') r", ADULT, "sample_review:passed")
allowed("the sample is approved",
        f"select academy_review_coach('{ADULT}', null, true) ->> 'sample_check'", ADMIN2, "approved")
allowed("what is left: a payout account, and payouts in Nigeria",
        "select academy_coach() -> 'missing'", ADULT, '["payout_account", "payouts_off"]')
denied("listing is refused while anything is missing", f"select academy_list_coach('{ADULT}')", ADMIN2,
       "listing_requirements")
value(f"insert into coach_payout_accounts (profile_id, bank_code, bank_name, account_last4, account_name, "
      f"recipient_code, verified_at) values ('{ADULT}', '058', 'GTBank', '4321', 'ADAEZE OKAFOR', 'RCP_secret', now())")
denied("the coach never reads the payout recipient code",
       f"select recipient_code from coach_payout_accounts where profile_id = '{ADULT}'", ADULT)
allowed("the coach sees the masked account", "select academy_coach() -> 'payout_account' ->> 'account_last4'",
        ADULT, "4321")
denied("still refused: payouts are off in Nigeria", f"select academy_list_coach('{ADULT}')", ADMIN2, "payouts_off")
value("update academy_countries set payouts_on = true where code = 'NG'")
allowed("the reviewer lists the coach",
        f"select (r ->> 'status') || ':' || (r ->> 'badge') from academy_list_coach('{ADULT}') r", ADMIN2,
        "listed:verified")
allowed("a verified FIDE rating gave the badge", "select academy_coach() ->> 'badge'", ADULT, "verified")
allowed("the member now has the coach role", f"select 'coach' = any(roles) from academy_members "
        f"where profile_id = '{ADULT}'", ADULT, "t")
allowed("review and listing are in the audit log",
        f"select count(*) from private.academy_audit where subject_id = '{ADULT}' and action like 'coach.%'",
        None, "3")

# Search and the storefront, as an anonymous visitor.
def search(filters: str) -> str:
    return f"select jsonb_array_length(coach_search('{filters}') -> 'coaches')"


allowed("search finds the listed coach", search("{}"), ANON, "1")
allowed("by language", search('{"language": "en"}'), ANON, "1")
allowed("a language they don't teach in", search('{"language": "fr"}'), ANON, "0")
allowed("under their price", search('{"max_price": 500000}'), ANON, "0")
allowed("by level", search('{"level_min": 9}'), ANON, "0")
allowed("offers a trial", search('{"trial": true}'), ANON, "1")
allowed("weekday mornings in Lagos", search('{"tz": "Africa/Lagos", "part": "morning", "days": "weekdays"}'),
        ANON, "1")
allowed("weekday evenings: none", search('{"tz": "Africa/Lagos", "part": "evening", "days": "weekdays"}'), ANON, "0")
allowed("evenings any day: Saturday until 6 pm", search('{"tz": "Africa/Lagos", "part": "evening"}'), ANON, "1")
allowed("by name", search('{"q": "adaeze"}'), ANON, "1")
denied("a nonsense time zone is refused", search('{"tz": "Mars/Base"}'), ANON, "invalid_timezone")

username = value(f"select username from profiles where id = '{ADULT}'")
page = json.loads(allowed("the storefront is public", f"select academy_coach_page('{username}')", ANON) or "{}")
check("the storefront shows the price, the trial and the bio, never the ID or payout",
      page.get("price_minor") == 800000 and page.get("trial_price_minor") == 300000 and page.get("bio")
      and "id_document_path" not in page and "payout_account" not in page, json.dumps(page)[:300])
coach_tz = coach_field("timezone")
allowed("open time starts 12 hours ahead, inside the weekly pattern in the coach's zone, never on the day off",
        f"select bool_and(lower(w) >= now() + interval '12 hours'"
        f"  and (lower(w) at time zone '{coach_tz}')::time >= '09:00'"
        f"  and (upper(w) at time zone '{coach_tz}')::time <= '18:00'"
        f"  and not w && tstzrange('{off_from}', '{off_to}')) and count(*) > 3"
        f" from private.ac_open_windows('{ADULT}', now() + interval '12 hours', now() + interval '14 days') w", None, "t")
check("the storefront lists those windows", len(page.get("windows", [])) > 3, str(len(page.get("windows", []))))

# Invite links: a member who joins through the link is the coach's for good.
C3 = str(uuid.uuid4())
value(f"insert into auth.users (id, email) values ('{C3}', 'c3@academy.test')")
code = coach_field("invite_code")
allowed("the invite link names its coach", f"select academy_invite('{code.lower()}') ->> 'username'", ANON, username)
allowed("joining through it records the coach",
        f"select academy_join({adult_year}, 3, 'NG', 'Africa/Lagos', '{{en}}'::text[], '{TERMS}', '{code}') ->> 'invited_by'",
        C3, ADULT)

# Ranking: a newer coach gets the new-coach boost.
C2 = str(uuid.uuid4())
value(f"insert into auth.users (id, email) values ('{C2}', 'c2@academy.test')")
allowed("a second coach joins", join(C2, adult_year, 4) + " is not null", C2, "t")
value(f"insert into coaches (profile_id, currency, status, headline, bio, price_minor, listed_at) values "
      f"('{C2}', 'NGN', 'listed', 'Openings', 'Bio', 600000, now())")
value(f"update coaches set listed_at = now() - interval '20 days' where profile_id = '{ADULT}'")
allowed("the newer coach ranks first while everything else is equal",
        "select coach_search('{}') -> 'coaches' -> 0 ->> 'id'", ANON, C2)
allowed("a draft coach has no public storefront", f"select academy_coach_page((select username from profiles "
        f"where id = '{EDGE}')) is null", ANON, "t")

# Pausing and removing.
allowed("the coach pauses", "select academy_coach_pause(true) ->> 'status'", ADULT, "paused")
allowed("a paused coach is out of search", search('{"q": "adaeze"}'), ANON, "0")
allowed("and comes back", "select academy_coach_pause(false) ->> 'status'", ADULT, "listed")
allowed("staff pause a coach", f"select academy_coach_set_status('{ADULT}', 'paused', 'Three cancellations') ->> 'status'",
        ADMIN2, "paused")
denied("a coach can't undo a staff pause", "select academy_coach_pause(false)", ADULT, "not_paused_by_you")
allowed("staff relist", f"select academy_list_coach('{ADULT}') ->> 'status'", ADMIN2, "listed")
allowed("staff remove a coach", f"select academy_coach_set_status('{ADULT}', 'removed', 'Fake ID') ->> 'status'",
        ADMIN2, "removed")
allowed("the coach role goes with it", f"select 'coach' = any(roles) from academy_members where profile_id = '{ADULT}'",
        ADULT, "f")
denied("a removed coach can't be listed again", f"select academy_list_coach('{ADULT}')", ADMIN2, "not_in_review")
allowed("their invite link stops working", f"select academy_invite('{code}') is null", ANON, "t")

# -----------------------------------------------------------------------------
# Week 4: lessons and money
# -----------------------------------------------------------------------------
COACH, PUPIL, PUPIL2 = C2, EDGE, C3


def at(days: int, hour: float) -> str:
    """A time `days` from today at `hour` o'clock in Lagos (the coach's zone)."""
    return (f"((date_trunc('day', now() at time zone 'Africa/Lagos') + interval '{days} days'"
            f" + make_interval(mins => {int(hour * 60)})) at time zone 'Africa/Lagos')")


def hold(who: str, days: int, hour: float, minutes: int = 60, kind: str = "regular") -> str:
    return f"select academy_hold_lesson('{COACH}', {at(days, hour)}, {minutes}, '{kind}')"


def balance(kind: str, owner: str | None) -> str:
    own = f"'{owner}'" if owner else "null"
    return value(f"select -private.ac_balance('{kind}', {own}, 'NGN')")


def books_balance() -> bool:
    return value("select count(*) from (select txn_id from private.ledger_entries group by txn_id, currency "
                 "having sum(amount_minor) <> 0) x") == "0" and \
        value("select coalesce(sum(amount_minor), 0) from private.ledger_entries") == "0"


def settle(ref: str, amount: int, fees: int = 0) -> str:
    return (f"select academy_call({signed('ac-settle', {'reference': ref, 'verified': {'amount': amount, 'currency': 'NGN', 'id': 'tx-' + ref, 'fees': fees, 'channel': 'card'}})})")


value("update academy_countries set payments_on = true, vat_bps = 750 where code = 'NG'")
value(f"update coaches set lesson_minutes = '{{30,60}}', trial_price_minor = 300000 where profile_id = '{COACH}'")
value(f"insert into coach_availability (coach_id, weekday, start_min, end_min) "
      f"select '{COACH}', d, 0, 1440 from generate_series(0, 6) d on conflict do nothing")

denied("anon can't hold a lesson", hold(ANON, 3, 10), ANON)
lesson = json.loads(allowed("a student holds an hour", hold(PUPIL, 3, 10), PUPIL) or "{}")
L1 = lesson.get("id", "")
check("the hold is priced from the hourly rate", lesson.get("price_minor") == 600000 and lesson.get("status") == "held",
      str(lesson))
denied("the same time can't be held twice", hold(PUPIL2, 3, 10), PUPIL2, "slot_unavailable")
denied("nor an overlapping half hour", hold(PUPIL2, 3, 10.5, 30), PUPIL2, "slot_unavailable")
denied("a length the coach doesn't teach", hold(PUPIL2, 3, 14, 45), PUPIL2, "invalid_length")
denied("less than 12 hours ahead", f"select academy_hold_lesson('{COACH}', now() + interval '2 hours', 60)", PUPIL2,
       "too_soon")
denied("a coach can't book themselves", hold(COACH, 3, 16), COACH, "own_lesson")
ok, out = sql(f"insert into lessons (coach_id, student_id, kind, during, minutes, price_minor, currency, country, status)"
              f" select coach_id, '{PUPIL2}', kind, during, minutes, price_minor, currency, country, 'booked' "
              f"from lessons where id = '{L1}'")
check("the database itself refuses a double booking", not ok and "no_double_booking" in out, out)

denied("someone else can't pay for my lesson", f"select academy_payment_start('{L1}')", PUPIL2, "not_found")
start = json.loads(allowed("the student starts paying", f"select academy_payment_start('{L1}')", PUPIL) or "{}")
REF = start.get("reference", "")
check("a payment reference is made", REF.startswith("OCH-") and start.get("charge_minor") == 600000, str(start))
check("the checkout knows the payer's email", start.get("email") == "edge@academy.test", str(start))
denied("a settle that doesn't match the amount is refused", settle(REF, 500000), ANON, "amount_mismatch")
denied("the settler can't be called directly",
       f"select private.ac_settle_payment('{{\"reference\": \"{REF}\"}}'::jsonb)", PUPIL)
allowed("a verified payment settles and books", settle(REF, 600000, 9000) + " ->> 'outcome'", ANON, "booked")
allowed("settling again changes nothing", settle(REF, 600000, 9000) + " ->> 'status'", ANON, "already_settled")
allowed("the lesson is booked", f"select status from lessons where id = '{L1}'", PUPIL, "booked")
check("escrow holds the whole price", balance("escrow", L1) == "600000", balance("escrow", L1))
check("Paystack's fee is our cost", value("select private.ac_balance('provider_fees', null, 'NGN')") == "9000")
check("the books balance after a payment", books_balance())
allowed("the payer reads the payment", f"select academy_payment('{REF}') ->> 'status'", PUPIL, "success")
allowed("nobody else does", f"select academy_payment('{REF}') is null", PUPIL2, "t")
allowed("the coach sees the lesson as theirs", "select academy_lessons() -> 0 ->> 'role'", COACH, "coach")
allowed("another student can't read it", f"select count(*) from lessons where id = '{L1}'", PUPIL2, "0")
allowed("nor its payment", f"select count(*) from payments where reference = '{REF}'", PUPIL2, "0")
denied("nobody reads the ledger directly", "select count(*) from private.ledger_entries", PUPIL)

# Cancelling in time puts the money back as credit; the time opens again.
L2 = json.loads(allowed("the student holds another hour", hold(PUPIL, 4, 10), PUPIL) or "{}").get("id", "")
denied("credit can't pay what it doesn't cover", f"select academy_pay_by_credit('{L2}')", PUPIL, "not_enough_credit")
allowed("the student cancels a day ahead", f"select academy_cancel_lesson('{L1}') ->> 'refund'", PUPIL, "credit")
check("the price is now the student's credit", balance("student_credit", PUPIL) == "600000",
      balance("student_credit", PUPIL))
allowed("the time is free again", hold(PUPIL2, 3, 10) + " ->> 'status'", PUPIL2, "held")
allowed("credit pays for a lesson", f"select academy_pay_by_credit('{L2}') ->> 'status'", PUPIL, "booked")
check("and is spent", balance("student_credit", PUPIL) == "0", balance("student_credit", PUPIL))
check("the books balance after credit", books_balance())

# Trials: half price, once per coach.
trial = json.loads(allowed("a trial is held", hold(PUPIL, 5, 10, 60, "trial"), PUPIL) or "{}")
check("at the trial price", trial.get("price_minor") == 300000, str(trial))
denied("a second trial with the same coach", hold(PUPIL, 6, 10, 60, "trial"), PUPIL, "trial_used")
allowed("an unpaid hold is simply let go", f"select academy_cancel_lesson('{trial.get('id')}') ->> 'status'",
        PUPIL, "let_go")

# A hold nobody paid for in time: the tick asks for a last verify, then lets it go;
# money that arrives after that becomes credit.
L3 = value(f"select id from lessons where student_id = '{PUPIL2}' and status = 'held'")
REF3 = json.loads(allowed("the second student starts paying", f"select academy_payment_start('{L3}')", PUPIL2) or "{}") \
    .get("reference", "")
value(f"update lessons set hold_until = now() - interval '1 minute' where id = '{L3}'")
denied("an expired hold can't start a payment", f"select academy_payment_start('{L3}')", PUPIL2, "hold_expired")
allowed("the tick asks to verify open payments first",
        f"select academy_call({signed('ac-tick-holds', {})}) -> 'verify_first' ->> 0", ANON, REF3)
allowed("then lets the hold go", f"select academy_call({signed('ac-tick-holds', {'verified': True})}) ->> 'released_holds'",
        ANON, "1")
allowed("a payment that lands later becomes credit", settle(REF3, 600000, 9000) + " ->> 'outcome'", ANON,
        "slot_lost_credited")
check("as the student's credit", balance("student_credit", PUPIL2) == "600000", balance("student_credit", PUPIL2))
allowed("the student is told", f"select academy_payment('{REF3}') ->> 'outcome'", PUPIL2, "slot_lost_credited")

# The lesson happens: completed, then released 24 hours later, less commission.
value(f"update lessons set during = tstzrange(now() - interval '80 minutes', now() - interval '20 minutes') "
      f"where id = '{L2}'")
allowed("the tick completes a finished lesson", f"select academy_call({signed('ac-tick-complete', {})}) ->> 'completed'",
        ANON, "1")
allowed("too early to release", f"select academy_call({signed('ac-tick-release', {})}) ->> 'released'", ANON, "0")
value(f"update lessons set during = tstzrange(now() - interval '26 hours', now() - interval '25 hours') where id = '{L2}'")
allowed("released a day after", f"select academy_call({signed('ac-tick-release', {})}) ->> 'released'", ANON, "1")
check("a new coach keeps 75%", balance("coach_payable", COACH) == "450000", balance("coach_payable", COACH))
check("VAT is carved out of the commission", balance("vat_payable", None) == "10465", balance("vat_payable", None))
check("the rest is revenue", balance("platform_revenue", None) == "139535", balance("platform_revenue", None))
allowed("the commission is kept on the lesson", f"select commission_bps from lessons where id = '{L2}'", COACH, "2500")
check("the hour counts toward the coach's tier",
      value(f"select hours_taught from coaches where profile_id = '{COACH}'") in ("1", "1.0", "1.00"))
check("the books balance after a release", books_balance())
allowed("the coach sees what they're owed",
        "select (select x ->> 'amount_minor' from jsonb_array_elements(academy_balances()) x "
        "where x ->> 'kind' = 'coach_payable')", COACH, "450000")

# Commission tiers, and the invited rate.
value(f"update coaches set hours_taught = 20 where profile_id = '{COACH}'")
check("20 hours taught: 20%", value(f"select private.ac_commission_bps('{L2}')") == "2000")
value(f"update coaches set hours_taught = 100 where profile_id = '{COACH}'")
check("100 hours taught: 15%", value(f"select private.ac_commission_bps('{L2}')") == "1500")
value(f"set session_replication_role = replica; update academy_members set invited_by = '{COACH}' where profile_id = '{PUPIL}'")
check("a student the coach brought in: 10%", value(f"select private.ac_commission_bps('{L2}')") == "1000")
value(f"set session_replication_role = replica; update academy_members set invited_by = null where profile_id = '{PUPIL}'")
value(f"update coaches set hours_taught = 1 where profile_id = '{COACH}'")

# The commission page: admins only, checked, confirmed, logged; booked lessons keep theirs.
def commission(tiers, invited="1000", confirm="'NG'", code="NG"):
    return f"select academy_set_commission('{code}', '{tiers}'::jsonb, {invited}, {confirm})"


NEW = "[[0, 3000], [10, 2200]]"
denied("support can't change commission", commission(NEW), SUPPORT_NG, "staff_only")
denied("nor can a coach", commission(NEW), COACH, "staff_only")
denied("nor a visitor", commission(NEW), ANON)
denied("it needs the country code typed again", commission(NEW, confirm="null"), ADMIN, "confirm_required")
denied("the wrong code is refused", commission(NEW, confirm="'GH'"), ADMIN, "confirm_required")
denied("a country we don't have", commission(NEW, code="ZZ", confirm="'ZZ'"), ADMIN, "not_found")
for what, tiers, code in [
    ("no rates at all", "[]", "invalid_tiers"), ("not a list", '{"a": 1}', "invalid_tiers"),
    ("a rate that isn't a pair", "[[0, 2500, 1]]", "invalid_tiers"), ("a rate that isn't a list", "[5]", "invalid_tiers"),
    ("a word for a rate", '[[0, "x"]]', "invalid_tiers"), ("a table that doesn't start at 0", "[[5, 2500]]", "invalid_tiers"),
    ("hours out of order", "[[0, 2500], [50, 2000], [20, 1500]]", "invalid_tiers"),
    ("the same hours twice", "[[0, 2500], [0, 2000]]", "invalid_tiers"),
    ("seven rates", "[[0,9],[1,8],[2,7],[3,6],[4,5],[5,4],[6,3]]", "invalid_tiers"),
    ("a rate over 50%", "[[0, 5001]]", "invalid_rate"), ("a rate below zero", "[[0, -1]]", "invalid_rate"),
    ("a rate that rises with hours", "[[0, 2000], [20, 2500]]", "rate_rises"),
]:
    denied(f"refused: {what}", commission(tiers), ADMIN, code)
denied("refused: no invited rate", commission(NEW, invited="null"), ADMIN, "invalid_rate")
denied("saving the same table again is nothing", commission("[[0, 2500], [20, 2000], [100, 1500]]"), ADMIN,
       "nothing_to_change")
LB = json.loads(allowed("a lesson held before the change", hold(PUPIL, 20, 10), PUPIL) or "{}").get("id", "")
allowed("an admin changes it", commission(NEW, "800") + " -> 'services' -> 'commission' ->> 'invited_bps'", ADMIN, "800")
allowed("the other services are untouched", "select (services ? 'news')::text || (services ? 'payout_weekday')::text "
        "from academy_countries where code = 'NG'", ADMIN, "truetrue")
LA = json.loads(allowed("a lesson held after it", hold(PUPIL, 21, 10), PUPIL) or "{}").get("id", "")


def bps(lid):
    return value(f"select private.ac_commission_bps('{lid}')")


check("the lesson already held keeps 25%", bps(LB) == "2500", bps(LB))
check("the new one is at 30%", bps(LA) == "3000", bps(LA))
value(f"update coaches set hours_taught = 20 where profile_id = '{COACH}'")
check("hours taught since still earn the old table's better rate", bps(LB) == "2000", bps(LB))
check("and the new table's", bps(LA) == "2200", bps(LA))
value(f"set session_replication_role = replica; update academy_members set invited_by = '{COACH}' where profile_id = '{PUPIL}'")
check("the invited rate is kept too", (bps(LB), bps(LA)) == ("1000", "800"), f"{bps(LB)} {bps(LA)}")
value(f"set session_replication_role = replica; update academy_members set invited_by = null where profile_id = '{PUPIL}'")
value(f"update coaches set hours_taught = 1 where profile_id = '{COACH}'")
allowed("the change is in the audit log, with both tables",
        "select count(*) from private.academy_audit where action = 'commission.set' and subject_id = 'NG' "
        f"and actor = '{ADMIN}' and before ->> 'invited_bps' = '1000' and after ->> 'invited_bps' = '800'", None, "1")
allowed("a country with no table of its own can be given one",
        commission("[[0, 2000]]", code="GH", confirm="'GH'") + " -> 'services' -> 'commission' -> 'tiers' -> 0 ->> 1",
        ADMIN, "2000")
allowed("and put back", commission("[[0, 2500], [20, 2000], [100, 1500]]") + " ->> 'code'", ADMIN, "NG")
for lid in (LB, LA):
    allowed("the hold is let go", f"select academy_cancel_lesson('{lid}') ->> 'status'", PUPIL, "let_go")

# A no-show, disputed, then split by support.
L4 = json.loads(allowed("the second student books with credit", hold(PUPIL2, 7, 10), PUPIL2) or "{}").get("id", "")
allowed("and pays from it", f"select academy_pay_by_credit('{L4}') ->> 'status'", PUPIL2, "booked")
denied("a no-show can't be reported before the lesson", f"select academy_report_no_show('{L4}')", COACH,
       "report_window_closed")
denied("nor can a lesson be disputed", f"select academy_dispute_lesson('{L4}', 'x')", PUPIL2, "dispute_window_closed")
value(f"update lessons set during = tstzrange(now() - interval '90 minutes', now() - interval '30 minutes') "
      f"where id = '{L4}'")
denied("a stranger can't report it", f"select academy_report_no_show('{L4}')", PUPIL, "not_found")
allowed("the coach reports the student didn't come", f"select academy_report_no_show('{L4}') ->> 'status'", COACH,
        "no_show_student")
denied("a dispute needs a reason", f"select academy_dispute_lesson('{L4}', ' ')", PUPIL2, "reason_required")
allowed("the student disputes it", f"select academy_dispute_lesson('{L4}', 'I was there, the coach was not') ->> 'status'",
        PUPIL2, "disputed")
allowed("the release tick leaves a disputed lesson alone",
        f"select academy_call({signed('ac-tick-release', {})}) ->> 'released'", ANON, "0")
allowed("Nigeria's support sees it", "select jsonb_array_length(academy_lesson_queue())", SUPPORT_NG, "1")
denied("Ghana's support can't decide it", f"select academy_decide_dispute('{L4}', 'refund')", SUPPORT_GH, "staff_only")
denied("students can't open the queue", "select academy_lesson_queue()", PUPIL2, "staff_only")
denied("a split needs a share", f"select academy_decide_dispute('{L4}', 'split')", SUPPORT_NG, "invalid_split")
allowed("support splits it half and half", f"select academy_decide_dispute('{L4}', 'split', 5000) ->> 'status'",
        SUPPORT_NG, "released")
check("half back to the student", balance("student_credit", PUPIL2) == "300000", balance("student_credit", PUPIL2))
check("the coach gets the rest less commission", balance("coach_payable", COACH) == "675000",
      balance("coach_payable", COACH))
check("escrow is empty", balance("escrow", L4) == "0", balance("escrow", L4))
check("the books balance after a split", books_balance())

# Three coach cancellations in 30 days pause the listing.
for d in (8, 9, 10):
    lid = json.loads(allowed(f"a lesson on day {d}", hold(PUPIL2, d, 10, 30), PUPIL2) or "{}").get("id", "")
    allowed(f"paid on day {d}", f"select academy_pay_by_credit('{lid}') ->> 'status'", PUPIL2, "booked")
    allowed(f"the coach cancels day {d}", f"select academy_cancel_lesson('{lid}') ->> 'status'", COACH, "cancelled_coach")
allowed("after the third the coach is paused", f"select status from coaches where profile_id = '{COACH}'", COACH, "paused")
check("every cancelled lesson went back to credit", balance("student_credit", PUPIL2) == "300000",
      balance("student_credit", PUPIL2))

# Webhook deliveries are remembered, so a retry is a no-op.
allowed("a delivery not yet seen", f"select academy_call({signed('ac-webhook-seen', {'event': 'charge.success', 'key': REF, 'peek': True})}) ->> 'seen'", ANON, "false")
allowed("is recorded", f"select academy_call({signed('ac-webhook-seen', {'event': 'charge.success', 'key': REF})}) ->> 'first'", ANON, "true")
allowed("and then known", f"select academy_call({signed('ac-webhook-seen', {'event': 'charge.success', 'key': REF, 'peek': True})}) ->> 'seen'", ANON, "true")
allowed("a second record is not the first", f"select academy_call({signed('ac-webhook-seen', {'event': 'charge.success', 'key': REF})}) ->> 'first'", ANON, "false")

# The ledger itself.
ok, out = sql("update private.ledger_entries set amount_minor = amount_minor + 1")
check("ledger entries can't be changed", not ok and "append-only" in out, out)
ok, out = sql("select private.ac_post('NGN', 'bad', '[{\"kind\": \"provider_fees\", \"amount\": 5}]'::jsonb)")
check("an unbalanced transaction is refused", not ok and "does not balance" in out, out)
check("the books balance at the end", books_balance())

# -----------------------------------------------------------------------------
# Week 5: payout accounts, payouts, refunds to card, reminders, the tick
# -----------------------------------------------------------------------------
FINANCE = ADMIN  # admin holds every role, finance included
value("update academy_countries set payouts_on = true where code = 'NG'")
owed = balance("coach_payable", COACH)
check("the coach has earnings waiting", int(owed) > 0, owed)


def acct(match: bool, recipient: str = "RCP_test1234") -> str:
    return (f"select academy_call({signed('ac-payout-account', {'by': COACH, 'bank_code': '058', 'bank_name': 'GTBank', 'last4': '1234', 'account_name': 'BOLA ADE', 'recipient_code': recipient, 'name_match': match})})")


denied("a recipient code that isn't one is refused", acct(True, "nope"), ANON, "invalid_account")
allowed("an account whose name doesn't match is saved unverified",
        acct(False) + " -> 'payout_account' ->> 'verified'", ANON, "false")
allowed("nobody can be paid to an unchecked account",
        f"select academy_call({signed('ac-payout-build', {})}) -> 'built'", ANON, "[]")
denied("the coach can't accept their own account", f"select academy_accept_payout_account('{COACH}')", COACH, "staff_only")
allowed("a reviewer accepts it", f"select academy_accept_payout_account('{COACH}') -> 'payout_account' ->> 'verified'", ADMIN, "true")
denied("nobody reads the recipient code", "select recipient_code from coach_payout_accounts", COACH)

built = json.loads(allowed("the weekly batch is built",
                           f"select academy_call({signed('ac-payout-build', {})}) -> 'built' -> 0", ANON) or "{}")
BATCH = built.get("id", "")
check("waiting for finance, with the whole balance", built.get("status") == "built"
      and str(built.get("total_minor")) == owed, str(built))
allowed("only one open batch per country", f"select academy_call({signed('ac-payout-build', {})}) -> 'built'", ANON, "[]")
allowed("an unconfirmed batch sends nothing",
        f"select academy_call({signed('ac-payout-claim', {'batch': BATCH})}) -> 'transfers'", ANON, "[]")
denied("support can't confirm payouts", f"select academy_payout_confirm('{BATCH}')", SUPPORT_NG, "staff_only")
allowed("finance confirms", f"select academy_payout_confirm('{BATCH}') ->> 'status'", FINANCE, "confirmed")
claim = json.loads(allowed("the batch is claimed to send",
                           f"select academy_call({signed('ac-payout-claim', {'batch': BATCH})})", ANON) or "{}")
transfers = claim.get("transfers", [])
check("one transfer for the balance", len(transfers) == 1 and str(transfers[0]["amount"]) == owed, str(claim))
PREF = transfers[0]["reference"] if transfers else ""
check("the balance leaves the coach's account", balance("coach_payable", COACH) == "0", balance("coach_payable", COACH))
again = json.loads(allowed("a retry gets the same transfer back",
                           f"select academy_call({signed('ac-payout-claim', {'batch': BATCH})})", ANON) or "{}")
check("with the same reference, posted once", [t["reference"] for t in again.get("transfers", [])] == [PREF]
      and balance("coach_payable", COACH) == "0", str(again))
allowed("Paystack's answer is recorded", f"select academy_call({signed('ac-payout-sent', {'batch': BATCH, 'transfers': [{'reference': PREF, 'transfer_code': 'TRF_abc'}]})}) ->> 'ok'", ANON, "true")
allowed("the batch is sent", f"select status from payout_batches where id = '{BATCH}'", FINANCE, "sent")
denied("a sent batch can't be cancelled", f"select academy_payout_cancel('{BATCH}')", FINANCE, "already_sent")
fees_before = int(value("select private.ac_balance('provider_fees', null, 'NGN')"))
allowed("the transfer succeeds", f"select academy_call({signed('ac-payout-result', {'reference': PREF, 'status': 'success', 'fee': 2500})}) ->> 'status'", ANON, "success")
check("the transfer fee is our cost", int(value("select private.ac_balance('provider_fees', null, 'NGN')")) == fees_before + 2500)
allowed("a repeated result changes nothing", f"select academy_call({signed('ac-payout-result', {'reference': PREF, 'status': 'success', 'fee': 2500})}) ->> 'updated'", ANON, "false")
check("the coach is emailed a statement",
      value(f"select count(*) from private.mail_outbox where kind = 'academy-payout' and to_user = '{COACH}'") == "1")
allowed("the coach sees the payout", "select academy_my_payouts() -> 0 ->> 'status'", COACH, "success")
allowed("nobody else does", "select jsonb_array_length(academy_my_payouts())", PUPIL, "0")
denied("nor the transfer code", "select transfer_code from payouts", COACH)
check("the books balance after a payout", books_balance())
allowed("finance sees it in the money view", "select academy_money('NG') -> 'batches' -> 0 ->> 'status'", FINANCE, "sent")
denied("others don't", "select academy_money('NG')", SUPPORT_NG, "staff_only")
allowed("a reversed transfer", f"select academy_call({signed('ac-payout-result', {'reference': PREF, 'status': 'reversed', 'reason': 'Account closed'})}) ->> 'status'", ANON, "reversed")
check("gives the coach their balance back", balance("coach_payable", COACH) == owed, balance("coach_payable", COACH))
check("and returns the fee", int(value("select private.ac_balance('provider_fees', null, 'NGN')")) == fees_before)
check("the books balance after a reversal", books_balance())
built2 = json.loads(value(f"select academy_call({signed('ac-payout-build', {})}) -> 'built' -> 0") or "{}")
allowed("finance can cancel a batch before it goes", f"select academy_payout_cancel('{built2.get('id')}') ->> 'status'",
        FINANCE, "cancelled")
check("cancelling moves no money", balance("coach_payable", COACH) == owed and books_balance())

# Refunds to card: a lesson paid by card, then disputed.
value(f"update coaches set status = 'listed', paused_by = null where profile_id = '{COACH}'")


def card_lesson(who: str, days: int) -> tuple[str, str]:
    lid = json.loads(value(f"set role authenticated; set request.jwt.claim.sub = '{who}'; "
                           f"select {hold(who, days, 10)[7:]}") or "{}").get("id", "")
    ref = json.loads(value(f"set role authenticated; set request.jwt.claim.sub = '{who}'; "
                           f"select academy_payment_start('{lid}')") or "{}").get("reference", "")
    value(settle(ref, 600000, 9000))
    return lid, ref


booked_before = int(value("select count(*) from private.mail_outbox where kind = 'academy-booked'"))
L5, REF5 = card_lesson(PUPIL, 12)
check("booking emails both sides", int(value("select count(*) from private.mail_outbox where kind = 'academy-booked'"))
      == booked_before + 2)

# Reminders: an hour before, to both, once.
value(f"update lessons set during = tstzrange(now() + interval '50 minutes', now() + interval '110 minutes') where id = '{L5}'")
allowed("the reminder tick finds the lesson", f"select academy_call({signed('ac-tick-reminders', {})}) ->> 'reminded'",
        ANON, "1")
check("both sides get a reminder", value(f"select count(*) from private.mail_outbox where kind = 'academy-reminder' "
                                         f"and data ->> 'lead' = '1h'") == "2")
allowed("and only once", f"select academy_call({signed('ac-tick-reminders', {})}) ->> 'reminded'", ANON, "0")

value(f"update lessons set during = tstzrange(now() - interval '3 hours', now() - interval '2 hours'), status = 'completed' "
      f"where id = '{L5}'")
allowed("the student disputes it", f"select academy_dispute_lesson('{L5}', 'The coach left after ten minutes') ->> 'status'",
        PUPIL, "disputed")
denied("a coach can't refund their own lesson", f"select academy_refund_to_card('{L5}')", COACH, "staff_only")
refund = json.loads(allowed("support refunds it to the card", f"select academy_refund_to_card('{L5}')", SUPPORT_NG) or "{}")
check("the whole price, against the original payment", refund.get("amount_minor") == 600000
      and refund.get("reference") == REF5, str(refund))
check("it waits in refunds in flight", balance("refunds_in_flight", None) == "600000", balance("refunds_in_flight", None))
check("escrow is empty", balance("escrow", L5) == "0")
check("the books balance with a refund in flight", books_balance())
allowed("the tick chases a refund nobody sent",
        f"select academy_call({signed('ac-tick-open', {})}) -> 'refunds_to_send'", ANON, "[]")
value(f"update private.academy_refunds set created_at = now() - interval '5 minutes' where id = '{refund.get('refund_id')}'")
allowed("after two minutes", f"select academy_call({signed('ac-tick-open', {})}) -> 'refunds_to_send' -> 0 ->> 'reference'",
        ANON, REF5)
allowed("Paystack takes it", f"select academy_call({signed('ac-refund-started', {'refund_id': refund.get('refund_id'), 'provider_refund_id': '3018284'})}) ->> 'updated'", ANON, "true")
allowed("and confirms it", f"select academy_call({signed('ac-refund-result', {'provider_refund_id': '3018284', 'status': 'processed'})}) ->> 'status'", ANON, "processed")
check("the refund leaves our Paystack balance", balance("refunds_in_flight", None) == "0")
allowed("the payment reads refunded", f"select academy_payment('{REF5}') ->> 'status'", PUPIL, "refunded")
allowed("a second confirmation changes nothing", f"select academy_call({signed('ac-refund-result', {'provider_refund_id': '3018284', 'status': 'processed'})}) ->> 'updated'", ANON, "false")
check("the books balance after a refund", books_balance())

L6, REF6 = card_lesson(PUPIL, 13)
value(f"update lessons set during = tstzrange(now() - interval '3 hours', now() - interval '2 hours'), status = 'completed' "
      f"where id = '{L6}'")
value(f"set role authenticated; set request.jwt.claim.sub = '{PUPIL}'; select academy_dispute_lesson('{L6}', 'No show')")
r6 = json.loads(value(f"set role authenticated; set request.jwt.claim.sub = '{SUPPORT_NG}'; "
                      f"select academy_refund_to_card('{L6}')") or "{}")
credit_before = int(balance("student_credit", PUPIL))
allowed("a refund Paystack refuses", f"select academy_call({signed('ac-refund-result', {'refund_id': r6.get('refund_id'), 'status': 'failed', 'reason': 'Card closed'})}) ->> 'status'", ANON, "failed")
check("becomes the student's credit", int(balance("student_credit", PUPIL)) == credit_before + 600000)
check("the books balance after a failed refund", books_balance())
denied("a lesson paid by credit can't go to a card",
       f"select academy_refund_to_card('{L4}')", SUPPORT_NG, "not_disputed")

# Payments left open: verified after 2 minutes, abandoned after an hour.
L7 = json.loads(value(f"set role authenticated; set request.jwt.claim.sub = '{PUPIL2}'; select {hold(PUPIL2, 14, 10)[7:]}")
                or "{}").get("id", "")
REF7 = json.loads(value(f"set role authenticated; set request.jwt.claim.sub = '{PUPIL2}'; "
                        f"select academy_payment_start('{L7}')") or "{}").get("reference", "")
value(f"update payments set created_at = now() - interval '10 minutes' where reference = '{REF7}'")
allowed("an open payment is verified by the tick",
        f"select academy_call({signed('ac-tick-pending', {})}) -> 'verify' ->> 0", ANON, REF7)
value(f"update payments set created_at = now() - interval '2 hours' where reference = '{REF7}'")
allowed("an old one is abandoned", f"select academy_call({signed('ac-tick-pending', {})}) ->> 'abandoned'", ANON, "1")
allowed("and a late success still settles", settle(REF7, 600000) + " ->> 'status'", ANON, "settled")

# The schedule.
due = json.loads(allowed("the first tick runs every job", f"select academy_call({signed('ac-tick-due', {})}) -> 'due'",
                         ANON) or "[]")
check("including this week's payouts", {"holds", "release", "audit", "payouts:NG"} <= set(due), str(due))
check("completing before releasing, payouts last", due.index("complete") < due.index("release") < due.index("payouts:NG"),
      str(due))
allowed("a second tick a moment later runs none",
        f"select academy_call({signed('ac-tick-due', {})}) -> 'due'", ANON, "[]")
audit = json.loads(allowed("the daily audit", f"select academy_call({signed('ac-tick-audit', {})})", ANON) or "{}")
check("finds no drift", audit.get("unbalanced_txns") == 0 and audit.get("total") == 0, str(audit))
allowed("the kick does nothing while the tick is off", "select private.academy_kick() is null", None, "t")
denied("a payload signed for the autopilot's tick isn't an academy request",
       f"select academy_call({signed('sys-mail-batch', {})})", ANON)

# -----------------------------------------------------------------------------
# Week 6: the lesson room, homework, chat, reviews, goals, content
# -----------------------------------------------------------------------------
L8, REF8 = card_lesson(PUPIL, 16)
room = json.loads(allowed("the student opens the room", f"select academy_lesson_room('{L8}')", PUPIL) or "{}")
TOPIC = room.get("topic") or ""
check("with a lesson topic of its own", bool(re.match(r"^live:l:[0-9a-f]{32}$", TOPIC)), TOPIC)
allowed("the coach gets the same topic", f"select academy_lesson_room('{L8}') ->> 'topic'", COACH, TOPIC)
denied("nobody else gets into the room", f"select academy_lesson_room('{L8}')", PUPIL2, "not_found")
START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
AFTER = "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq e3 0 1"
denied("the student can't move the pieces", f"select academy_board_set('{L8}', {q(AFTER)}, 'e2e4')", PUPIL, "coach_only")
denied("a broken position is refused", f"select academy_board_set('{L8}', 'rnbqkbnr/ppp/8 w - - 0 1')", COACH, "invalid_fen")
denied("so are unreadable moves", f"select academy_board_set('{L8}', {q(AFTER)}, 'e4 e5')", COACH, "invalid_moves")
allowed("the coach plays e4", f"select academy_board_set('{L8}', {q(AFTER)}, 'e2e4', 'white', {q(START)}) ->> 'rev'",
        COACH, "1")
check("and it goes out on the lesson's topic",
      value(f"select count(*) from realtime.sent where topic = '{TOPIC}' and event = 'board' "
            f"and payload ->> 'pgn' = 'e2e4'") == "1")
allowed("a reload reads it back", f"select academy_lesson_room('{L8}') -> 'board' ->> 'fen'", PUPIL, AFTER)
denied("nobody reads the boards table directly", "select 1/count(*) from lesson_boards", PUPIL)
if value("select to_regclass('realtime.messages') is not null") == "t":
    check("Realtime admits lesson topics",
          value("select count(*) from pg_policies where policyname = 'ocheso_academy_live_read'") == "1")

# Homework, three kinds.
denied("the student can't set homework", f"select academy_homework_set('{L8}', 'study', '{{\"text\": \"x\"}}')", PUPIL,
       "not_found")
denied("a link has to be https", f"select academy_homework_set('{L8}', 'study', "
       f"'{{\"text\": \"Read\", \"link\": \"http://x.ng/a\"}}')", COACH, "invalid_homework")
HW1 = json.loads(allowed("the coach sets study homework", f"select academy_homework_set('{L8}', 'study', "
                         f"'{{\"text\": \"Rook endings\", \"items\": [\"Lucena\", \"Philidor\"]}}', now() + interval '3 days')",
                         COACH) or "{}").get("id", "")
HW2 = json.loads(allowed("rated games", f"select academy_homework_set('{L8}', 'play_rated', "
                         f"'{{\"pool\": \"rapid\", \"games\": 1}}')", COACH) or "{}").get("id", "")
HW3 = json.loads(allowed("and a position", f"select academy_homework_set('{L8}', 'position', "
                         f"'{{\"fen\": \"{START}\", \"question\": \"Best first move?\"}}')", COACH) or "{}").get("id", "")
check("the student is emailed", value(f"select count(*) from private.mail_outbox where kind = 'academy-homework' "
                                      f"and to_user = '{PUPIL}'") == "3")
allowed("one step ticked isn't done", f"select academy_homework_submit('{HW1}', '{{\"items_done\": [0, 7]}}') ->> 'done_at'",
        PUPIL, None)
check("a step that doesn't exist is ignored",
      value(f"select answer -> 'items_done' from homework where id = '{HW1}'") == "[0]")
allowed("both steps ticked is done", f"select academy_homework_submit('{HW1}', '{{\"items_done\": [0, 1]}}') ->> 'done_at' is not null",
        PUPIL, "t")
denied("rated games can't be ticked by hand", f"select academy_homework_submit('{HW2}', '{{}}')", PUPIL, "automatic")
denied("an answer is a move", f"select academy_homework_submit('{HW3}', '{{\"move\": \"Nf3\"}}')", PUPIL, "invalid_answer")
allowed("the student answers the position", f"select academy_homework_submit('{HW3}', '{{\"move\": \"g1f3\"}}') -> 'answer' ->> 'move'",
        PUPIL, "g1f3")
allowed("the coach asks again", f"select academy_homework_check('{HW3}', false, 'Look at the centre') ->> 'coach_check'",
        COACH, "redo")
check("which opens it again", value(f"select done_at is null from homework where id = '{HW3}'") == "t")
denied("nobody else sees the homework", f"select 1/count(*) from homework where id = '{HW1}'", PUPIL2)

# Goals, and a rated game that ticks both off.
denied("a goal needs a sensible target", "select academy_goal_set('ocheso_rating', 100, current_date + 60, 'rapid')",
       PUPIL, "invalid_goal")
denied("and a date at least a week away", "select academy_goal_set('index', 1800, current_date + 2)", PUPIL,
       "invalid_deadline")
GOAL = json.loads(allowed("the student aims for 1520 rapid", "select academy_goal_set('ocheso_rating', 1520, "
                          "current_date + 60, 'rapid')", PUPIL) or "{}")
check("starting from nothing, at 0%", (GOAL.get("progress") or {}).get("percent") == 0, str(GOAL))
allowed("a second goal", "select academy_goal_set('first_fide_rating', 0, current_date + 365) ->> 'target'", PUPIL, "1")
denied("levels stop at ten", "select academy_goal_set('level', 11, current_date + 200)", PUPIL, "invalid_goal")
allowed("a third", "select academy_goal_set('level', 10, current_date + 200) ->> 'status'", PUPIL, "active")
denied("but not a fourth", "select academy_goal_set('index', 2500, current_date + 300)", PUPIL, "too_many_goals")
play(PUPIL, B2, "white")
allowed("a rated win ticks the goal off", f"select status from goals where id = '{GOAL.get('id')}'", PUPIL, "achieved")
check("with an email", value(f"select count(*) from private.mail_outbox where kind = 'academy-goal' and to_user = '{PUPIL}'") == "1")
allowed("and the rated-games homework", f"select done_at is not null from homework where id = '{HW2}'", PUPIL, "t")
allowed("Today shows the goal reached", "select academy_today() -> 'goal_reached' ->> 'status'", PUPIL, "achieved")
allowed("and the next lesson", "select academy_today() -> 'next_lesson' ->> 'id'", PUPIL, L8)
allowed("and the homework still open", "select academy_today() ->> 'homework_open'", PUPIL, "1")
allowed("the coach sees nothing to check yet", "select academy_today() ->> 'to_check'", COACH, "0")
value(f"update goals set deadline = current_date - 1 where profile_id = '{PUPIL}' and metric = 'level'")
allowed("the tick expires a goal past its date",
        f"select academy_call({signed('ac-tick-goals', {})}) ->> 'expired'", ANON, "1")
denied("nobody else sees my goals", f"select 1/count(*) from goals where profile_id = '{PUPIL}'", PUPIL2)

# Chat: contacts hidden until the pair's 3rd released lesson.
denied("no chat without a lesson together", f"select academy_message_send('{PUPIL}', 'hello')", PUPIL2, "no_lessons")
allowed("the student writes", f"select academy_message_send('{COACH}', 'Call me on 0803 123 4567 or bola@gmail.com') ->> 'body'",
        PUPIL, "Call me on [hidden until your 3rd lesson] or [hidden until your 3rd lesson]")
check("the number is never stored", value("select count(*) from lesson_messages where body like '%4567%' or body like '%gmail%'")
      == "0")
allowed("ordinary chess talk stays", f"select academy_message_send('{PUPIL}', 'See you 2027-01-11 at 18:00, 1.e4 e5') ->> 'body'",
        COACH, "See you 2027-01-11 at 18:00, 1.e4 e5")
allowed("both see the thread", f"select jsonb_array_length(academy_messages('{COACH}') -> 'messages')", PUPIL, "2")
allowed("still masked", f"select academy_messages('{PUPIL}') ->> 'masked'", COACH, "true")
denied("nobody else reads it", f"select 1/count(*) from lesson_messages where coach_id = '{COACH}' and student_id = '{PUPIL}'",
       PUPIL2)
allowed("the threads list it", "select academy_threads() -> 0 -> 'with' ->> 'id'", PUPIL, COACH)
value(f"update lessons set status = 'released' where coach_id = '{COACH}' and student_id = '{PUPIL}' and kind = 'regular' "
      f"and id in (select id from lessons where coach_id = '{COACH}' and student_id = '{PUPIL}' and kind = 'regular' "
      f"and status in ('refunded', 'released', 'completed') limit 3)")
if value(f"select count(*) from lessons where coach_id = '{COACH}' and student_id = '{PUPIL}' and kind = 'regular' "
         f"and status = 'released'") >= "3":
    allowed("after three released lessons, numbers go through",
            f"select academy_message_send('{COACH}', 'My number: 08031234567') ->> 'body'", PUPIL, "My number: 08031234567")

# Reviews.
denied("a booked lesson can't be reviewed yet", f"select academy_review('{L8}', 5)", PUPIL, "review_closed")
value(f"update lessons set status = 'completed', during = tstzrange(now() - interval '3 hours', now() - interval '2 hours') "
      f"where id = '{L8}'")
denied("the coach can't review their own lesson", f"select academy_review('{L8}', 5)", COACH, "not_found")
denied("stars run 1 to 5", f"select academy_review('{L8}', 6)", PUPIL, "invalid_review")
allowed("the student reviews", f"select academy_review('{L8}', 4, 'Clear and patient') ->> 'rating'", PUPIL, "4")
allowed("it counts for the coach", f"select private.ac_coach_stats('{COACH}') ->> 'reviews_n'", None, "1")
allowed("and shows on the storefront", f"select academy_coach_reviews({q(value(f'select username from profiles where id = {chr(39)}{COACH}{chr(39)}'))}) -> 0 ->> 'text'",
        ANON, "Clear and patient")
denied("only support hides a review", f"select academy_review_hide('{L8}', 'spam')", COACH, "staff_only")
allowed("support hides it", f"select academy_review_hide('{L8}', 'Contact details') ->> 'hidden'", SUPPORT_NG, "true")
allowed("then it stops counting", f"select private.ac_coach_stats('{COACH}') ->> 'reviews_n'", None, "0")
denied("and the student can't overwrite a hidden review", f"select 1/(case when academy_review('{L8}', 5) is null then 0 "
       f"else (select count(*) from lesson_reviews where lesson_id = '{L8}' and rating = 5) end)", PUPIL)

# Content: guides seeded for review; publishing takes a second person.
allowed("the ten guides wait for review", "select count(*) from articles where kind = 'guide' and status = 'review'", None, "10")
allowed("nothing unpublished is public", "select jsonb_array_length(academy_content('guide', 'NG'))", ANON, "0")
allowed("nor readable by slug", "select academy_article('get-your-fide-id') is null", ANON, "t")
EDITOR = SUPPORT_GH
value(f"insert into academy_staff (user_id, role, country) values ('{EDITOR}', 'editor', 'NG') on conflict do nothing")
denied("a player can't write content", "select academy_article_save('{\"kind\": \"news\", \"slug\": \"x-y\", \"title\": \"Hello\", \"summary\": \"s\"}')",
       PUPIL, "staff_only")
NEWS = json.loads(allowed("an editor writes news", "select academy_article_save('{\"kind\": \"news\", \"country\": \"NG\", "
                          "\"slug\": \"academy-opens\", \"title\": \"The academy opens\", \"summary\": \"Lessons from February.\", "
                          "\"body_md\": \"Hello.\"}')", EDITOR) or "{}")
denied("bad steps are refused", "select academy_article_save('{\"kind\": \"guide\", \"slug\": \"g-1\", \"title\": \"Guide\", "
       "\"summary\": \"s\", \"steps\": [{\"id\": \"a\", \"text\": \"x\", \"action\": {\"label\": \"Go\", \"href\": \"javascript:alert(1)\"}}]}')",
       EDITOR, "invalid_article")
allowed("sent for review", f"select academy_article_status('{NEWS.get('id')}', 'review') ->> 'status'", EDITOR, "review")
denied("the author can't publish their own", f"select academy_article_status('{NEWS.get('id')}', 'published')", EDITOR,
       "second_reviewer")
allowed("a second staff member publishes it", f"select academy_article_status('{NEWS.get('id')}', 'published') ->> 'status'",
        ADMIN, "published")
allowed("now it's public", "select academy_content('news', 'NG') -> 0 ->> 'slug'", ANON, "academy-opens")
FIDE_GUIDE = value("select id from articles where slug = 'get-your-fide-id'")
allowed("an admin publishes a seeded guide", f"select academy_article_status('{FIDE_GUIDE}', 'published') ->> 'status'",
        ADMIN, "published")
check("which the audit log marks", value("select count(*) from private.academy_audit where action = 'article.published' "
                                         "and after ->> 'self_approved' = 'false'") == "2")
allowed("a member ticks a step", f"select academy_guide_step('{FIDE_GUIDE}', 'search', true) -> 'steps_done'", PUPIL,
        '["search"]')
denied("only steps that exist", f"select academy_guide_step('{FIDE_GUIDE}', 'nope', true)", PUPIL, "invalid_step")
allowed("and sees it ticked", "select academy_article('get-your-fide-id') -> 'steps_done'", PUPIL, '["search"]')
allowed("changing a published article sends it back to draft",
        f"select academy_article_save('{{\"id\": \"{NEWS.get('id')}\", \"kind\": \"news\", \"country\": \"NG\", "
        f"\"slug\": \"academy-opens\", \"title\": \"The academy opens\", \"summary\": \"Lessons from March.\"}}') ->> 'status'",
        EDITOR, "draft")
denied("a taken slug is refused", "select academy_article_save('{\"kind\": \"news\", \"slug\": \"academy-opens\", "
       "\"title\": \"Again\", \"summary\": \"s\"}')", EDITOR, "slug_taken")
EV = json.loads(allowed("an editor lists an event", "select academy_event_save('{\"name\": \"Lagos Open\", \"city\": \"Lagos\", "
                        "\"starts_on\": \"2027-03-06\", \"ends_on\": \"2027-03-08\", \"fide_rated\": true, \"pool\": \"classical\", "
                        "\"registration_url\": \"https://example.ng/lagos-open\", \"status\": \"published\"}')", EDITOR) or "{}")
denied("an http link is refused", "select academy_event_save('{\"name\": \"Abuja Rapid\", \"starts_on\": \"2027-04-01\", "
       "\"url\": \"http://x.ng\"}')", EDITOR, "invalid_event")
allowed("anyone sees the upcoming events", "select academy_events('NG') -> 0 ->> 'name'", ANON, "Lagos Open")
denied("nobody reads the articles table directly", "select 1/count(*) from articles", ANON)

# -----------------------------------------------------------------------------
# Week 7: fair-play flags, the ratings desk, the ID purge, the security sweep
# -----------------------------------------------------------------------------
B1_PEAK = float(value(f"select max(rating) from rating_history where profile_id = '{B1}' and pool = 'rapid' "
                      f"and at > now() - interval '14 days'"))
value(f"insert into rating_history (profile_id, pool, rating, rd) values ('{B1}', 'rapid', {B1_PEAK - 100}, 80)")
check("a 100-point drop raises nothing",
      value(f"select count(*) from rating_flags where profile_id = '{B1}'") == "0")
value(f"insert into rating_history (profile_id, pool, rating, rd) values ('{B1}', 'rapid', {B1_PEAK - 160}, 80)")
check("a drop of more than 150 in 14 days raises a flag",
      value(f"select count(*) from rating_flags where profile_id = '{B1}' and kind = 'sudden_drop' and status = 'open' "
            f"and (detail ->> 'drop')::int >= 160") == "1")
value(f"insert into rating_history (profile_id, pool, rating, rd) values ('{B1}', 'rapid', {B1_PEAK - 200}, 80)")
value(f"insert into rating_history (profile_id, pool, rating, rd) values ('{B2}', 'rapid', 1000, 300)")
check("an unsettled rating (RD 300) swinging down raises nothing",
      value(f"select count(*) from rating_flags where profile_id = '{B2}'") == "0")
check("a further drop doesn't raise a second one",
      value(f"select count(*) from rating_flags where profile_id = '{B1}'") == "1")
denied("nobody reads the flags table", "select 1/count(*) from rating_flags", B1)
denied("a reviewer can't open the ratings desk", "select academy_ratings_desk()", SUPPORT_NG, "staff_only")
denied("nor the flags", "select academy_rating_flags('open')", SUPPORT_NG, "staff_only")
allowed("an admin opens the desk", "select academy_ratings_desk() ->> 'index_version'", ADMIN, "1")
check("the desk counts open flags",
      json.loads(allowed("with the open flag", "select academy_ratings_desk()", ADMIN) or "{}").get("open_flags") == 1)
FLAGS = json.loads(allowed("an admin lists open flags", "select academy_rating_flags('open')", ADMIN) or "[]")
FLAG = FLAGS[0]["id"] if FLAGS else ""
check("a flag carries the history to judge it", bool(FLAGS) and len(FLAGS[0].get("history", [])) >= 3, str(FLAGS)[:300])
denied("actioning needs a note", f"select academy_flag_decide('{FLAG}', 'actioned')", ADMIN, "note_required")
allowed("an admin clears it", f"select academy_flag_decide('{FLAG}', 'cleared', 'Lost to a stronger player') ->> 'status'",
        ADMIN, "cleared")
denied("a decided flag stays decided", f"select academy_flag_decide('{FLAG}', 'actioned', 'x')", ADMIN, "already_decided")
check("the decision is audited", value(f"select count(*) from private.academy_audit where action = 'flag.cleared' "
                                       f"and subject_id = '{FLAG}'") == "1")
B1_NAME = value(f"select username from profiles where id = '{B1}'")
allowed("an admin raises one by hand", f"select academy_flag_raise('{B1_NAME}', 'rapid', 'Arbiter report') ->> 'kind'",
        ADMIN, "manual")
denied("not twice", f"select academy_flag_raise('{B1_NAME}', 'rapid', 'Again')", ADMIN, "already_open")
check("the reason is kept apart from the decision note",
      value(f"select detail ->> 'reason' from rating_flags where kind = 'manual'") == "Arbiter report")
denied("a member can't recompute the Index", "select academy_recompute_index(10)", PUPIL, "staff_only")
allowed("an admin recomputes stale Indexes", "select (academy_recompute_index(50) ->> 'version')", ADMIN, "1")
check("and is audited", value("select count(*) from private.academy_audit where action = 'index.recompute'") == "1")

ADMIN_NAME = value(f"select username from profiles where id = '{ADMIN}'")
STAFF = json.loads(allowed("an admin grants a role by username",
                           f"select academy_set_staff_named('@{B1_NAME}', 'editor', 'NG', true)", ADMIN) or "[]")
check("the list names people", any(r.get("username") == B1_NAME and r.get("role") == "editor" for r in STAFF), str(STAFF)[:200])
denied("a non-admin can't", f"select academy_set_staff_named('{ADMIN_NAME}', 'admin', null, true)", B1, "staff_only")
denied("an unknown name is refused", "select academy_set_staff_named('nobody_here', 'editor', 'NG', true)", ADMIN,
       "no_such_account")
allowed("and takes it away", f"select jsonb_array_length(academy_set_staff_named('{B1_NAME}', 'editor', 'NG', false)) "
        f"< {len(STAFF)}", ADMIN, "t")

# ID images: deleted 30 days after the decision, through Storage (spec §9).
value(f"update coaches set id_check = 'submitted' where profile_id = '{COACH}'")
value(f"update coaches set id_check = 'passed' where profile_id = '{COACH}'")
check("passing an ID stamps the decision",
      value(f"select id_decided_at > now() - interval '1 minute' from coaches where profile_id = '{COACH}'") == "t")
value(f"update coaches set id_document_path = '{COACH}/id/passport.jpg', id_decided_at = now() - interval '31 days' "
      f"where profile_id = '{COACH}'")
purge = json.loads(allowed("the audit job finds the image due", f"select academy_call({signed('ac-tick-purge', {})})",
                           ANON) or "{}")
check("without the Vault key nothing is deleted, and it says so",
      purge.get("due", 0) >= 1 and purge.get("sent") == 0 and "Vault" in (purge.get("waiting") or ""), str(purge))
check("the path is kept until it can be deleted",
      value(f"select id_document_path from coaches where profile_id = '{COACH}'") == f"{COACH}/id/passport.jpg")
value(f"update coaches set id_document_path = null where profile_id = '{COACH}'")

# Chat: 60 messages an hour (spec §9).
value(f"insert into lesson_messages (coach_id, student_id, sender, body) "
      f"select '{COACH}', '{PUPIL}', '{PUPIL}', 'm' || g from generate_series(1, 60) g")
denied("the 61st message in an hour waits", f"select academy_message_send('{COACH}', 'one more')", PUPIL, "slow_down")
value(f"update lesson_messages set created_at = now() - interval '2 hours' where sender = '{PUPIL}'")

# A signed request replayed word for word (spec §10): it can't double-settle.
REPLAY = settle(REF, 600000, 9000)
LEDGER_BEFORE = value("select count(*) from private.ledger_entries")
allowed("a captured settle replayed is answered", REPLAY + " ->> 'status'", ANON, "already_settled")
allowed("and again", REPLAY + " ->> 'status'", ANON, "already_settled")
check("and the ledger doesn't move", value("select count(*) from private.ledger_entries") == LEDGER_BEFORE)
TAMPERED = REPLAY.replace("600000", "6000000", 1)
denied("a replay with the amount changed fails the signature", TAMPERED, ANON, "did not sign")

# The sweep (spec §10): every academy table, whatever week added it.
SRC = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "academy.sql")).read()
PUBLIC_TABLES = sorted(set(re.findall(r"create table if not exists public\.([a-z_]+)", SRC)))
PRIVATE_TABLES = sorted(set(re.findall(r"create table if not exists private\.([a-z_]+)", SRC)))
check("the sweep found the tables", len(PUBLIC_TABLES) >= 25 and len(PRIVATE_TABLES) >= 5,
      f"{len(PUBLIC_TABLES)} public, {len(PRIVATE_TABLES)} private")
no_rls = value("select coalesce(string_agg(c.relname, ', '), '') from pg_class c join pg_namespace n on n.oid = c.relnamespace "
               f"where n.nspname = 'public' and c.relname in ({', '.join(q(t) for t in PUBLIC_TABLES)}) "
               "and not c.relrowsecurity")
check("row-level security is on for every public academy table", no_rls == "", no_rls)
anon_writes = value("select coalesce(string_agg(table_name || ':' || privilege_type, ', '), '') "
                    "from information_schema.role_table_grants where grantee = 'anon' and table_schema = 'public' "
                    f"and table_name in ({', '.join(q(t) for t in PUBLIC_TABLES)}) "
                    "and privilege_type in ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')")
check("anon can write none of them", anon_writes == "", anon_writes)
private_grants = value("select coalesce(string_agg(distinct table_name || ':' || grantee, ', '), '') "
                       "from information_schema.role_table_grants where table_schema = 'private' "
                       f"and table_name in ({', '.join(q(t) for t in PRIVATE_TABLES)}) "
                       "and grantee in ('anon', 'authenticated', 'public')")
check("nobody but the database reaches the private tables", private_grants == "", private_grants)
for t in PUBLIC_TABLES:
    ok, out = sql(f"set role anon; insert into public.{t} default values", None)
    check(f"anon can't insert into {t}", not ok, out[:120])
for t in PRIVATE_TABLES:
    ok, out = sql(f"set role authenticated; set request.jwt.claim.sub = '{STRANGER}'; select 1 from private.{t} limit 1", None)
    check(f"a member can't read private.{t}", not ok, out[:120])

# -----------------------------------------------------------------------------
# Week 8: the launch checklist, and which mode moved the money
# -----------------------------------------------------------------------------
denied("only an admin sees the launch checklist", "select academy_launch_check('NG')", PUPIL, "staff_only")
LAUNCH = json.loads(allowed("an admin does", "select academy_launch_check('NG')", ADMIN) or "{}")
ITEMS = {i["key"]: i for i in LAUNCH.get("items", [])}
check("every database item is there", set(ITEMS) == {"provider", "vat", "staff", "coaches", "guides", "tick",
                                                     "id_purge", "webhook", "live_lesson", "live_payout", "switches"},
      str(sorted(ITEMS)))
check("the VAT position is a person's call, never ticked", ITEMS.get("vat", {}).get("ok") is None)
check("no live lesson yet: the test-mode ones don't count", ITEMS.get("live_lesson", {}).get("ok") is False,
      str(ITEMS.get("live_lesson")))
check("without Vault the ID purge isn't ready", ITEMS.get("id_purge", {}).get("ok") is False)
LIVE = value("select p.id from payments p join lessons l on l.id = p.lesson_id "
             "where p.status = 'success' and l.status = 'released' and p.country = 'NG' limit 1")
if LIVE:
    value(f"update payments set mode = 'live' where id = '{LIVE}'")
    after = {i["key"]: i for i in json.loads(allowed("checked again", "select academy_launch_check('NG')", ADMIN))["items"]}
    check("a live payment on a released lesson ticks it", after["live_lesson"]["ok"] is True, str(after["live_lesson"]))
    value(f"update payments set mode = null where id = '{LIVE}'")
else:
    check("a released, paid lesson exists to test with", False)
ok_, out_ = sql(f"update payments set mode = 'sandbox' where id = '{LIVE}'")
check("a mode is only test or live", not ok_ and "check constraint" in out_, out_)


# -----------------------------------------------------------------------------
# Week 9: emails nothing sent, the links refresh, support search, reconcile
# -----------------------------------------------------------------------------
def mails(kind: str, to: str, where: str = "true") -> int:
    return int(value(f"select count(*) from private.mail_outbox where kind = '{kind}' and to_user = '{to}' and {where}"))


check("a student's cancellation emails the student", mails("academy-cancelled", PUPIL, "data ->> 'by' = 'student'") >= 1)
check("and the coach", mails("academy-cancelled", COACH, "data ->> 'by' = 'student'") >= 1)
check("a coach's cancellation tells the student it's credit",
      int(value("select count(*) from private.mail_outbox o join lessons l on l.id = (o.data ->> 'lesson')::uuid "
                 "where o.kind = 'academy-cancelled' and o.to_user = l.student_id and o.data ->> 'by' = 'coach' "
                 "and o.data ->> 'refund' = 'credit'")) >= 1)
L4_STUDENT = value(f"select student_id from lessons where id = '{L4}'")
check("a no-show report emails the side said not to have come", mails("academy-noshow", L4_STUDENT) == 1
      and mails("academy-noshow", COACH) == 0)
check("the dispute raised emails both sides", mails("academy-dispute", COACH, "data ->> 'stage' = 'raised'") >= 1
      and mails("academy-dispute", L4_STUDENT, "data ->> 'stage' = 'raised'") >= 1)
check("the decision emails both sides", mails("academy-dispute", L4_STUDENT, "data ->> 'outcome' = 'split:5000'") == 1
      and mails("academy-dispute", COACH, "data ->> 'outcome' = 'split:5000'") == 1)
check("the coach hears they're listed", mails("academy-coach", ADULT, "data ->> 'event' = 'listed'") >= 1)
check("and paused by staff", mails("academy-coach", ADULT, "data ->> 'event' = 'paused'") >= 1)
check("and removed", mails("academy-coach", ADULT, "data ->> 'event' = 'removed'") == 1)
check("the FIDE decision is emailed", mails("academy-fide", ADULT, "(data ->> 'ok')::boolean") == 1)

# A payment that lands after the slot went.
SLOT = value(f"insert into payments (reference, provider, country, payer_id, amount_minor, currency, credit_used_minor, "
             f"charge_minor, status) values ('OCH-{uuid.uuid4().hex[:16].upper()}', 'paystack', 'NG', '{PUPIL}', 100000, "
             f"'NGN', 0, 100000, 'initialized') returning reference")
value(f"update payments set status = 'success', outcome = 'slot_lost_credited' where reference = '{SLOT}'")
check("a payment after the slot went is emailed as credit", mails("academy-slot-lost", PUPIL,
      f"data ->> 'reference' = '{SLOT}'") == 1)

# The daily refresh of linked ratings.
LICH = value(f"select id from linked_ratings where profile_id = '{ADULT}' and system = 'lichess' and status = 'verified'")
if LICH:
    value(f"update linked_ratings set fetched_at = now() - interval '2 days' where id = '{LICH}'")
    todo = allowed("the tick lists links not read for a day",
                   f"select academy_call({signed('ac-tick-links', {'limit': 50})}) -> 'links'", ANON)
    check("including this one", LICH in (todo or ""), todo or "")
    allowed("a failed read keeps the ratings and waits a day",
            f"select academy_call({signed('ac-link-refresh', {'link': LICH, 'failed': 'account_closed'})}) ->> 'noted'",
            ANON, "true")
    check("so it isn't listed again today", LICH not in (value(
        f"select academy_call({signed('ac-tick-links', {'limit': 50})}) -> 'links'") or ""))
else:
    check("a verified Lichess link exists to test with", False)
check("the links job is on the tick's list", value("select count(*) from private.academy_jobs where name = 'links'") == "1")

# Support: search and cancellation counts.
COACH_NAME = value(f"select username from profiles where id = '{COACH}'")
denied("students can't search lessons", "select academy_lesson_search()", PUPIL, "staff_only")
found = json.loads(allowed("support finds a coach's lessons by username",
                           f"select academy_lesson_search('@{COACH_NAME}')", SUPPORT_NG) or "[]")
check("all of them the coach's", bool(found) and all(r["coach"]["id"] == COACH for r in found), str(len(found)))
allowed("and filters by status", f"select bool_and(x ->> 'status' = 'cancelled_coach') from "
        f"jsonb_array_elements(academy_lesson_search(null, 'cancelled_coach')) x", SUPPORT_NG, "t")
allowed("Ghana's support sees none of Nigeria's", "select jsonb_array_length(academy_lesson_search())", SUPPORT_GH, "0")
allowed("cancellation counts name the coach first", "select academy_coach_cancellations() -> 0 -> 'coach' ->> 'id'",
        SUPPORT_NG, COACH)
denied("students can't see them", "select academy_coach_cancellations()", PUPIL, "staff_only")

# Finance: our side of the reconciliation.
rec = json.loads(allowed("finance gets our payments and payouts for a range",
                         "select academy_reconcile_rows('NG', current_date - 30, current_date)", ADMIN) or "{}")
check("with the settled payments in it", any(p.get("status") == "success" for p in rec.get("payments", [])), str(rec)[:200])
denied("support can't", "select academy_reconcile_rows('NG', current_date - 1, current_date)", SUPPORT_NG, "staff_only")
denied("ranges are a month at most", "select academy_reconcile_rows('NG', current_date - 60, current_date)", ADMIN,
       "invalid_range")

# The ID purge counts players' FIDE proofs too.
value(f"update linked_ratings set id_decided_at = now() - interval '31 days' where id_proof_path is not null")
purge = json.loads(value(f"select academy_call({signed('ac-tick-purge', {})})") or "{}")
check("the purge counts a FIDE proof 30 days after the decision", int(purge.get("due") or 0) >= 1, str(purge))

sys.exit(1 if report() else 0)
