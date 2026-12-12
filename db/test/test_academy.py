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

sys.exit(1 if report() else 0)
