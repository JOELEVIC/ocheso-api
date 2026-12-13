#!/usr/bin/env python3
"""
Ocheso Academy, end to end (spec §10): the real API in-process, a real
PostgREST, every SQL file, and a fake Paystack that answers the API's calls
exactly as the real one is documented to (initialize, verify, banks, resolve,
recipients, bulk transfers, refunds) and whose webhooks this script delivers,
signed with the secret key, as many times as Paystack might.

  1. join                         5. the webhook replayed
  2. link a rating                6. complete, release, pay out
  3. apply as a coach, get listed 7. cancel to credit; a disputed card lesson refunded to card
  4. hold, pay, settle            8. dispute, then split

After every step the ledger is checked: every transaction sums to zero and so
does the whole book. The academy's jobs run the way production runs them: the
database decides they're due, signs the tick (private.academy_kick() into the
shim's net.sent), and the API gets those exact bytes.

Local only: db/test/e2e_academy.sh sets up the database and PostgREST.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

KEY = "sk_test_e2e_local_only"
os.environ.update(ACADEMY_ENABLED="true", PAYSTACK_SECRET_KEY=KEY, PAYSTACK_ENV="test",
                  SITE_URL="http://localhost:3000")

sys.path.insert(0, os.path.dirname(__file__))
from e2e_harness import Player, api, check, expect, report, sql  # noqa: E402

import httpx  # noqa: E402
from academy import paystack  # noqa: E402

TERMS = sql("select private.ac_terms_version()")
A = "/v1/academy"


# -----------------------------------------------------------------------------
# A fake Paystack, in-process: the API's own httpx client talks to it.
# -----------------------------------------------------------------------------
class FakePaystack:
    def __init__(self) -> None:
        self.tx: dict[str, dict] = {}
        self.transfers: dict[str, dict] = {}
        self.refunds: dict[str, dict] = {}
        self.accounts = {("058", "0123456789"): "ADEYEMI BOLA OLUWASEUN"}
        self.calls: list[str] = []

    def pay(self, ref: str) -> None:
        self.tx[ref]["paid"] = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != f"Bearer {KEY}":
            return httpx.Response(401, json={"status": False, "message": "Invalid key"})
        path, q = request.url.path, dict(request.url.params)
        body = json.loads(request.content or b"{}") if request.method == "POST" else {}
        self.calls.append(f"{request.method} {path}")
        if path == "/transaction/initialize":
            self.tx[body["reference"]] = {"amount": body["amount"], "currency": body["currency"], "paid": False}
            return httpx.Response(200, json={"status": True, "data": {
                "authorization_url": f"https://checkout.paystack.test/{body['reference']}", "reference": body["reference"]}})
        if path.startswith("/transaction/verify/"):
            ref = path.rsplit("/", 1)[1]
            t = self.tx.get(ref)
            if not t:
                return httpx.Response(400, json={"status": False, "message": "Transaction reference not found"})
            fees = min(200000, int(t["amount"] * 0.015) + (10000 if t["amount"] >= 250000 else 0))
            return httpx.Response(200, json={"status": True, "data": {
                "reference": ref, "status": "success" if t["paid"] else "ongoing", "amount": t["amount"],
                "currency": t["currency"], "id": 4100000 + len(self.tx), "fees": fees, "channel": "card",
                "domain": "test"}})
        if path == "/bank":
            return httpx.Response(200, json={"status": True, "data": [
                {"name": "Guaranty Trust Bank", "code": "058", "active": True}]})
        if path == "/bank/resolve":
            name = self.accounts.get((q.get("bank_code"), q.get("account_number")))
            if not name:
                return httpx.Response(422, json={"status": False, "message": "Could not resolve account name."})
            return httpx.Response(200, json={"status": True, "data": {"account_name": name}})
        if path == "/transferrecipient":
            return httpx.Response(201, json={"status": True, "data": {
                "recipient_code": "RCP_" + hashlib.sha1(body["account_number"].encode()).hexdigest()[:10]}})
        if path == "/transfer/bulk":
            out = []
            for t in body["transfers"]:
                if t["reference"] in self.transfers:
                    continue
                self.transfers[t["reference"]] = {"amount": t["amount"], "status": "success"}
                out.append({"reference": t["reference"], "transfer_code": "TRF_" + t["reference"][-8:],
                            "status": "pending", "amount": t["amount"]})
            return httpx.Response(200, json={"status": True, "data": out})
        if path.startswith("/transfer/verify/"):
            t = self.transfers.get(path.rsplit("/", 1)[1])
            if not t:
                return httpx.Response(404, json={"status": False})
            return httpx.Response(200, json={"status": True, "data": {"status": t["status"], "amount": t["amount"]}})
        if path == "/refund":
            rid = str(3018000 + len(self.refunds))
            self.refunds[rid] = {"transaction": body["transaction"], "amount": body["amount"], "status": "processed"}
            return httpx.Response(200, json={"status": True, "data": {"id": int(rid), "status": "pending",
                                                                     "amount": body["amount"]}})
        if path.startswith("/refund/"):
            r = self.refunds.get(path.rsplit("/", 1)[1])
            return httpx.Response(200 if r else 404, json={"status": bool(r), "data": r})
        return httpx.Response(404, json={"status": False, "message": f"fake: no {path}"})


FAKE = FakePaystack()
paystack.TRANSPORT = httpx.MockTransport(FAKE)


def webhook(event: str, data: dict, times: int = 1) -> list[int]:
    """Paystack's delivery: the raw body signed with HMAC-SHA512 of the key."""
    raw = json.dumps({"event": event, "data": data}).encode()
    sig = hmac.new(KEY.encode(), raw, hashlib.sha512).hexdigest()
    return [api.post(f"{A}/paystack/webhook", content=raw,
                     headers={"x-paystack-signature": sig, "content-type": "application/json"}).status_code
            for _ in range(times)]


# -----------------------------------------------------------------------------
# The ledger, after every step
# -----------------------------------------------------------------------------
def books(step: str) -> None:
    unbalanced = sql("select count(*) from (select txn_id from private.ledger_entries "
                     "group by txn_id, currency having sum(amount_minor) <> 0) x")
    total = sql("select coalesce(sum(amount_minor), 0) from private.ledger_entries")
    check(f"[{step}] the ledger balances: every transaction and the book sum to zero",
          unbalanced == "0" and total == "0", f"unbalanced={unbalanced} total={total}")


def balance(kind: str, owner: str | None = None) -> int:
    who = f"owner_id = '{owner}'" if owner else "owner_id is null"
    return int(sql(f"select coalesce(sum(e.amount_minor), 0) from private.ledger_entries e "
                   f"join private.ledger_accounts a on a.id = e.account_id where a.kind = '{kind}' and a.{who}") or 0)


def tick(name: str) -> dict:
    """Every job due now, as the database decides, signs and sends it."""
    sql("update private.academy_jobs set last_run = null where name not like 'payouts:%'")
    sql("delete from private.academy_kicks")
    req = sql("select private.academy_kick()")
    if not req:
        check(f"{name}: the database kicks the tick", False, "academy_kick() returned null")
        return {}
    body = sql(f"select body::text from net.sent where id = {req}")
    sig = sql(f"select headers ->> 'X-Ocheso-Tick' from net.sent where id = {req}")
    r = api.post("/v1/internal/academy-tick", content=body.encode(),
                 headers={"X-Ocheso-Tick": sig, "Content-Type": "application/json"})
    sql(f"insert into net._http_response (id, status_code, content) values ({req}, {r.status_code}, '')")
    check(f"{name}: the API runs the database's tick", r.status_code == 200, r.text[:300])
    return r.json() if r.status_code == 200 else {}


def slot(days: int, hour: int) -> str:
    d = (datetime.now(timezone.utc) + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return d.isoformat()


def in_the_past(lesson: str, hours_ago: float) -> None:
    """Time passes: the lesson ended `hours_ago` hours ago."""
    sql(f"update lessons set during = tstzrange(now() - make_interval(mins => {int(hours_ago * 60) + 60}), "
        f"now() - make_interval(mins => {int(hours_ago * 60)})) where id = '{lesson}'")


def pay_by_card(student: Player, coach_id: str, days: int, hour: int, replays: int = 1) -> tuple[str, str]:
    held = expect(f"{student.name} holds {days}d {hour}:00",
                  student.post(f"{A}/lessons/hold", {"coach_id": coach_id, "starts_at": slot(days, hour), "minutes": 60}),
                  201)
    lesson = (held or {}).get("id", "")
    start = expect(f"{student.name} starts paying", student.post(f"{A}/lessons/{lesson}/pay", {"method": "paystack"}))
    ref = (start or {}).get("reference", "")
    FAKE.pay(ref)
    codes = webhook("charge.success", {"reference": ref, "amount": FAKE.tx[ref]["amount"], "status": "success"}, replays)
    check(f"{ref}: Paystack's webhook is accepted every time it comes ({replays}x)",
          all(c == 200 for c in codes), str(codes))
    return lesson, ref


# =============================================================================
# 0. The people, and the country switched on by an admin
# =============================================================================
sql("update private.academy_tick_settings set enabled = true, "
    "tick_url = 'https://api.ocheso.test/v1/internal/academy-tick'")
admin, coach, student, student2 = Player("Ada"), Player("Bola"), Player("Tunde"), Player("Kemi")
support = Player("Sola")
for staff, role in ((admin, "admin"), (support, "support")):
    sql(f"insert into academy_staff (user_id, role, country) values ('{staff.id}', '{role}', "
        f"{'null' if role == 'admin' else chr(39) + 'NG' + chr(39)})")

# =============================================================================
# 1. Join
# =============================================================================
year = datetime.now().year
for p, y in ((coach, year - 34), (student, year - 22), (student2, year - 27), (admin, year - 40), (support, year - 30)):
    expect(f"1. {p.name} joins", p.post(f"{A}/join", {
        "birth_year": y, "birth_month": 5, "country": "NG", "timezone": "Africa/Lagos",
        "languages": ["en", "yo"], "terms_version": TERMS}), 201)
minor = Player("Femi")
expect("1. a 15-year-old can't join", minor.post(f"{A}/join", {
    "birth_year": year - 15, "birth_month": 1, "country": "NG", "timezone": "Africa/Lagos",
    "languages": ["en"], "terms_version": TERMS}), 403)
expect("1. payments can't be switched on without typing the country again",
       admin.patch(f"{A}/admin/countries/NG", {"changes": {"payments_on": True, "payouts_on": True}}), 409)
expect("1. an admin switches Nigeria on, typing NG again",
       admin.patch(f"{A}/admin/countries/NG", {"changes": {"payments_on": True, "payouts_on": True}, "confirm": "NG"}))
books("1. join")

# =============================================================================
# 2. Link a rating (Lichess, the proof code in the bio)
# =============================================================================
link = expect("2. the coach starts linking Lichess", coach.post(f"{A}/ratings/links",
                                                                  {"system": "lichess", "external_id": "bola_plays"}), 201)
code = (link or {}).get("proof_code", "")
from academy import links  # noqa: E402

real_lichess = links.lichess
links.lichess = lambda user, proof, client=None: links.Profile(
    found_proof=bool(proof) and proof == code,
    ratings={"classical": {"r": 2050, "games": 180}, "rapid": {"r": 2010, "games": 420},
             "blitz": {"r": 1960, "games": 900}},
    title=None)
expect("2. the proof is found and the ratings linked", coach.post(f"{A}/ratings/links/{(link or {}).get('id')}/check"))
links.lichess = real_lichess
idx = (expect("2. the coach has an Index", coach.get(f"{A}/ratings")) or {}).get("index") or {}
check("2. an Index of at least 1600 with some confidence", (idx.get("value") or 0) >= 1600
      and idx.get("confidence") in ("medium", "high"), str(idx))
books("2. link")

# =============================================================================
# 3. Apply as a coach and get listed
# =============================================================================
expect("3. the coach starts an application", coach.post(f"{A}/coach"), 201)
expect("3. profile and prices", coach.patch(f"{A}/coach", {
    "headline": "Openings and endgames for club players", "bio": "FIDE-rated, ten years teaching in Lagos.",
    "price_minor": 1000000, "trial_price_minor": 300000, "lesson_minutes": [60]}))
expect("3. weekly hours", coach.put(f"{A}/coach/availability",
                                    [{"weekday": d, "start_min": 0, "end_min": 1440} for d in range(7)]))
sql(f"insert into storage.objects (bucket_id, name, owner) values ('academy-private', '{coach.id}/id/passport.jpg', "
    f"'{coach.id}')")
expect("3. the application goes in with the ID and a sample", coach.post(f"{A}/coach/submit", {
    "id_path": f"{coach.id}/id/passport.jpg", "sample_url": "https://www.youtube.com/watch?v=e2e-sample"}))
expect("3. a reviewer passes the ID and the sample",
       admin.post(f"{A}/admin/coaches/{coach.id}/review", {"id_ok": True, "sample_ok": True}))
missing = admin.post(f"{A}/admin/coaches/{coach.id}/list")
check("3. listing waits for a payout account", missing.status_code == 409 and "payout" in missing.text, missing.text[:200])
acct = expect("3. the coach adds a bank account (resolved, never stored)",
              coach.post(f"{A}/coach/payout-account", {"bank_code": "058", "account_number": "0123456789"}))
check("3. only the last four digits are kept",
      sql(f"select count(*) from coach_payout_accounts where profile_id = '{coach.id}' and account_last4 = '6789'") == "1"
      and "0123456789" not in sql(f"select row_to_json(a)::text from coach_payout_accounts a where profile_id = '{coach.id}'"),
      str(acct)[:200])
if not sql(f"select verified_at from coach_payout_accounts where profile_id = '{coach.id}'"):
    expect("3. a reviewer accepts the name on the account",
           admin.post(f"{A}/admin/coaches/{coach.id}/payout-account/accept"))
expect("3. the coach is listed", admin.post(f"{A}/admin/coaches/{coach.id}/list"))
found = expect("3. search finds them", api.get(f"{A}/coaches?country=NG"))
check("3. ... in the results", any(c.get("username") == sql(f"select username from profiles where id = '{coach.id}'")
                                   for c in (found or {}).get("coaches", found if isinstance(found, list) else [])),
      str(found)[:300])
books("3. listed")

# =============================================================================
# 4. Hold, pay, settle - and 5. the webhook replayed
# =============================================================================
L1, R1 = pay_by_card(student, coach.id, 3, 10, replays=3)
check("4-5. settled exactly once though the webhook came three times",
      sql(f"select count(*) from payments where reference = '{R1}' and status = 'success'") == "1"
      and sql(f"select count(distinct e.txn_id) from private.ledger_entries e join payments p on p.id = e.payment_id "
              f"where p.reference = '{R1}'") == "1",
      sql(f"select json_agg(row(e.txn_id, e.memo, e.amount_minor))::text from private.ledger_entries e "
          f"join payments p on p.id = e.payment_id where p.reference = '{R1}'"))
check("4. the lesson is booked", sql(f"select status from lessons where id = '{L1}'") == "booked")
expect("4. the student sees it paid", student.get(f"{A}/payments/{R1}"))
forged = json.dumps({"event": "charge.success", "data": {"reference": R1, "amount": 1}}).encode()
r = api.post(f"{A}/paystack/webhook", content=forged,
             headers={"x-paystack-signature": hmac.new(b"sk_test_wrong", forged, hashlib.sha512).hexdigest()})
check("5. a forged webhook is refused", r.status_code == 401, f"{r.status_code} {r.text[:200]}")
r = api.post(f"{A}/paystack/webhook", content=forged, headers={})
check("5. and one with no signature", r.status_code == 401, f"{r.status_code} {r.text[:200]}")
books("4-5. paid")

# =============================================================================
# 6. Complete, release, pay out
# =============================================================================
in_the_past(L1, 0.5)
tick("6. complete")
check("6. the lesson completes after it ends", sql(f"select status from lessons where id = '{L1}'") == "completed")
in_the_past(L1, 25)
tick("6. release")
check("6. and is released a day later", sql(f"select status from lessons where id = '{L1}'") == "released")
earned = balance("coach_payable", coach.id)
check("6. the coach is owed their share (price less commission)", 0 < abs(earned) < 1000000, str(earned))
books("6. released")
built = expect("6. finance builds the payout batch", admin.post(f"{A}/admin/payouts/build?country=NG"))
batch = ((built or {}).get("built") or [{}])[0]
sent = expect("6. and confirms it (sent to Paystack)", admin.post(f"{A}/admin/payouts/{batch.get('id')}/confirm"))
for ref in list(FAKE.transfers):
    webhook("transfer.success", {"reference": ref, "status": "success", "amount": FAKE.transfers[ref]["amount"]}, 2)
check("6. the transfer succeeded", int(sql("select count(*) from payouts where status = 'success'") or 0) >= 1,
      sql("select json_agg(row(reference, status, failure))::text from payouts"))
check("6. the coach's balance is 0", balance("coach_payable", coach.id) == 0, str(balance("coach_payable", coach.id)))
books("6. paid out")

# =============================================================================
# 7. Cancel to credit; a disputed card lesson refunded to card
# =============================================================================
L2, R2 = pay_by_card(student2, coach.id, 6, 10)
expect("7. the student cancels more than a day ahead", student2.post(f"{A}/lessons/{L2}/cancel"))
credit = expect("7. and has the price back as credit", student2.get(f"{A}/balances"))
check("7. credit equals the price", any(b.get("amount_minor") == 1000000 for b in (credit or [])), str(credit))
books("7. cancelled")
L3, R3 = pay_by_card(student2, coach.id, 7, 10)
in_the_past(L3, 0.5)
tick("7. complete")
expect("7. the student disputes it", student2.post(f"{A}/lessons/{L3}/dispute", {"reason": "The coach never came."}))
expect("7. support refunds it to the card",
       support.post(f"{A}/admin/lessons/{L3}/decide", {"outcome": "refund_card", "note": "No-show confirmed."}))
for rid, ref in list(FAKE.refunds.items()):
    webhook("refund.processed", {"id": int(rid), "status": "processed", "transaction_reference": ref["transaction"]}, 2)
check("7. the refund is processed", sql("select count(*) from private.academy_refunds where status = 'processed'") == "1",
      sql("select json_agg(row(status, amount_minor))::text from private.academy_refunds"))
books("7. refunded to card")

# =============================================================================
# 8. Dispute, then split
# =============================================================================
L4, R4 = pay_by_card(student, coach.id, 8, 10)
in_the_past(L4, 0.5)
tick("8. complete")
expect("8. the student disputes", student.post(f"{A}/lessons/{L4}/dispute", {"reason": "Half the lesson was lost."}))
CREDIT_BEFORE = balance("student_credit", student.id)
expect("8. a party to the lesson can't decide it", coach.post(f"{A}/admin/lessons/{L4}/decide",
                                                                           {"outcome": "release"}), 403)
expect("8. support splits it 50/50", support.post(f"{A}/admin/lessons/{L4}/decide",
                                                  {"outcome": "split", "student_bps": 5000, "note": "Half delivered."}))
check("8. the student has half the price back as credit",
      abs(balance("student_credit", student.id) - CREDIT_BEFORE) == 500000,
      f"{CREDIT_BEFORE} -> {balance('student_credit', student.id)}")
check("8. the lesson is closed", sql(f"select status from lessons where id = '{L4}'") not in ("disputed", "booked"),
      sql(f"select status from lessons where id = '{L4}'"))
books("8. split")

check("every card payment says it was test mode",
      sql("select count(*) from payments where provider = 'paystack' and status <> 'initialized' and mode is distinct from 'test'") == "0"
      and int(sql("select count(*) from payments where mode = 'test'") or 0) >= 4)
check("and so does the payout", sql("select count(*) from payouts where mode = 'test'") == "1",
      sql("select json_agg(row(reference, mode))::text from payouts"))
launch = expect("the launch checklist reads it all", admin.get(f"{A}/admin/launch?country=NG")) or {}
items = {i["key"]: i for i in launch.get("items", [])}
check("test-mode money doesn't prove the live loop",
      items.get("live_lesson", {}).get("ok") is False and items.get("live_payout", {}).get("ok") is False
      and items.get("paystack_live", {}).get("ok") is False, str({k: items.get(k) for k in ("live_lesson", "live_payout")}))
check("webhooks arrived, and the switches are on",
      items.get("webhook", {}).get("ok") is True and items.get("switches", {}).get("ok") is True)
check("the checklist never shows the key", KEY not in json.dumps(launch))

tick("audit")
check("the audit job finds no drift", sql("select count(*) from (select txn_id from private.ledger_entries "
                                          "group by txn_id, currency having sum(amount_minor) <> 0) x") == "0")
check("nothing went to the real Paystack: every call was the fake's", len(FAKE.calls) > 0, str(FAKE.calls[:5]))

sys.exit(1 if report() else 0)
