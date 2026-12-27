"""What the newer suites share: acting as someone, and signing as the API."""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import sys
import time
import uuid

DB = sys.argv[1] if len(sys.argv) > 1 else "postgresql://postgres@127.0.0.1:55434/ocheso_test"
ANON = "anon"
results: list[bool] = []


def sql(statement: str, who: str | None = None) -> tuple[bool, str]:
    prefix = ""
    if who == ANON:
        prefix = "set role anon; set request.jwt.claim.sub = '';"
    elif who:
        prefix = f"set role authenticated; set request.jwt.claim.sub = '{who}';"
    p = subprocess.run(["psql", DB, "-X", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=verbose", "-tAq"],
                       input=prefix + statement, capture_output=True, text=True)
    return (True, p.stdout.strip()) if p.returncode == 0 else (False, p.stderr.strip())


def check(name: str, passed: object, detail: object = "") -> None:
    results.append(bool(passed))
    print(f"{'ok  ' if passed else 'FAIL'}  {name}" + ("" if passed else f"\n      -> {detail}"))


def ask(statement: str, who: str | None = None):
    ok, out = sql(statement, who)
    if not ok:
        check(statement[:90], False, out)
        return {}
    return json.loads(out) if out and out[0] in "[{" else out


def denied(name: str, statement: str, who: str | None, says: str) -> None:
    ok, out = sql(statement, who)
    check(name, not ok and says in out, out)


def quote(value) -> str:
    return "'" + (value if isinstance(value, str) else json.dumps(value)).replace("'", "''") + "'"


def person(name: str) -> str:
    who = str(uuid.uuid4())
    ok, out = sql(f"insert into auth.users (id, email) values ('{who}', '{name}@example.com');"
                  f"insert into profiles (id, username, display_name) values ('{who}', '{name}', '{name.title()}')"
                  " on conflict (id) do update set username = excluded.username, display_name = excluded.display_name")
    if not ok:
        raise SystemExit(out)
    return who


def signed(fn: str, kind: str, body: dict, secret: str | None = None):
    key = secret or sql("select secret from private.referee")[1]
    payload = json.dumps({**body, "kind": kind, "exp": int(time.time()) + 60}, separators=(",", ":"), sort_keys=True)
    sig = hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"select {fn}({quote(payload)}, '{sig}')"


def finish() -> None:
    print(f"\n{sum(results)}/{len(results)} passed")
    sys.exit(0 if all(results) else 1)
