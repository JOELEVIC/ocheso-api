"""
Week 5: payout accounts, payout batches, refunds to card, the webhook's
transfer and refund events, the academy tick and its emails. Paystack is
faked (httpx.MockTransport); what the database does with each step is proven
in db/test/test_academy.py.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from fakedb import install
from main import app

client = TestClient(app)
AUTH = {"Authorization": "Bearer user-jwt"}
KEY = "sk_test_abc123"
REF = "OCH-0123456789ABCDEF"
PREF = "OCHP-0123456789ABCDEF"
COACH = {"profile_id": "c0ac0000-0000-4000-8000-000000000001", "display_name": "Bola Adeyemi", "status": "listed"}


@pytest.fixture
def on(monkeypatch):
    from academy import paystack
    from config import settings

    monkeypatch.setattr(settings, "ACADEMY_ENABLED", True)
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", KEY)
    monkeypatch.setattr(settings, "PAYSTACK_ENV", "test")
    monkeypatch.setitem(paystack._banks, "list", [])


def fake_paystack(monkeypatch, routes: dict):
    seen: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode()
        seen.append((request.method, path, json.loads(request.content) if request.content else None))
        for (method, prefix), answer in routes.items():
            if method == request.method and path.startswith(prefix):
                status, body = answer(request) if callable(answer) else answer
                return httpx.Response(status, json=body)
        return httpx.Response(404, json={"status": False})

    from academy import paystack

    monkeypatch.setattr(paystack, "TRANSPORT", httpx.MockTransport(handler))
    return seen


def signed_calls(log, kind=None):
    out = []
    for _, _, name, params in log:
        if name == "academy_call":
            body = json.loads(params["p_payload"])
            if kind is None or body["kind"] == kind:
                out.append(body)
    return out


BANKS = (200, {"status": True, "data": [{"name": "Guaranty Trust Bank", "code": "058", "active": True},
                                        {"name": "Access Bank", "code": "044", "active": True},
                                        {"name": "Old Bank", "code": "999", "active": False}]})


# --- names -------------------------------------------------------------------------

@pytest.mark.parametrize("account,display,ok", [
    ("ADEYEMI BOLA OLUWASEUN", "Bola Adeyemi", True),
    ("BOLA ADEYEMI", "bola adeyemi", True),
    ("ADEYEMI B.", "Bola Adeyemi", False),
    ("CHESS VENTURES LTD", "Bola Adeyemi", False),
    ("TUNDE", "Tunde", True),
    ("ANY NAME", "", False),
])
def test_names_match(account, display, ok):
    from academy import paystack

    assert paystack.names_match(account, display) is ok


@pytest.mark.parametrize("amount,fee", [(100000, 1000), (500000, 1000), (500001, 2500), (5000000, 2500),
                                        (5000001, 5000)])
def test_transfer_fee_tiers(amount, fee):
    from academy import paystack

    assert paystack.transfer_fee(amount) == fee


# --- payout accounts -----------------------------------------------------------------

def test_payout_account_is_resolved_then_stored_without_the_number(monkeypatch, on):
    log = install(monkeypatch, {"academy_coach": COACH, "academy_call": {"payout_account": {"verified": True}}})
    seen = fake_paystack(monkeypatch, {
        ("GET", "/bank?"): BANKS,
        ("GET", "/bank/resolve"): (200, {"status": True, "data": {"account_name": "ADEYEMI BOLA O"}}),
        ("POST", "/transferrecipient"): (200, {"status": True, "data": {"recipient_code": "RCP_abc123"}}),
    })
    r = client.post("/v1/academy/coach/payout-account", headers=AUTH,
                    json={"bank_code": "058", "account_number": "0123456789"})
    assert r.status_code == 200
    (body,) = signed_calls(log, "ac-payout-account")
    assert body["by"] == COACH["profile_id"] and body["last4"] == "6789" and body["name_match"] is True
    assert body["bank_name"] == "Guaranty Trust Bank" and body["recipient_code"] == "RCP_abc123"
    assert "0123456789" not in json.dumps(body)
    assert seen[-1][2] == {"type": "nuban", "name": "ADEYEMI BOLA O", "account_number": "0123456789",
                           "bank_code": "058", "currency": "NGN"}


def test_an_unknown_account_is_a_clear_error(monkeypatch, on):
    log = install(monkeypatch, {"academy_coach": COACH})
    fake_paystack(monkeypatch, {("GET", "/bank?"): BANKS,
                                ("GET", "/bank/resolve"): (422, {"status": False, "message": "Could not resolve"})})
    r = client.post("/v1/academy/coach/payout-account", headers=AUTH,
                    json={"bank_code": "058", "account_number": "0000000000"})
    assert r.status_code == 400 and r.json()["code"] == "account_not_found"
    assert signed_calls(log) == []


def test_bank_must_be_on_the_list(monkeypatch, on):
    install(monkeypatch, {"academy_coach": COACH})
    fake_paystack(monkeypatch, {("GET", "/bank?"): BANKS})
    r = client.post("/v1/academy/coach/payout-account", headers=AUTH,
                    json={"bank_code": "999", "account_number": "0123456789"})
    assert r.status_code == 400 and r.json()["code"] == "invalid_account"
    assert client.post("/v1/academy/coach/payout-account", headers=AUTH,
                       json={"bank_code": "058", "account_number": "12345"}).status_code == 422


def test_banks_are_cached(monkeypatch, on):
    install(monkeypatch, {"academy_coach": COACH})
    seen = fake_paystack(monkeypatch, {("GET", "/bank?"): BANKS})
    first = client.get("/v1/academy/banks", headers=AUTH).json()
    client.get("/v1/academy/banks", headers=AUTH)
    assert [b["code"] for b in first] == ["044", "058"] and len(seen) == 1


# --- payouts -------------------------------------------------------------------------

def test_confirming_a_batch_sends_it(monkeypatch, on):
    claim = {"batch": "b1", "currency": "NGN",
             "transfers": [{"reference": PREF, "amount": 675000, "recipient": "RCP_abc123"}]}
    answers = {"academy_payout_confirm": {"id": "b1", "status": "confirmed"},
               "academy_call": lambda p: claim if json.loads(p["p_payload"])["kind"] == "ac-payout-claim" else {"ok": True}}
    log = install(monkeypatch, answers)
    seen = fake_paystack(monkeypatch, {("POST", "/transfer/bulk"): (200, {"status": True, "data": [
        {"reference": PREF, "transfer_code": "TRF_1", "status": "pending"}]})})
    r = client.post("/v1/academy/admin/payouts/6b1d1f3e-1111-4222-8333-444455556666/confirm", headers=AUTH)
    assert r.json()["sent"] == {"batch": "6b1d1f3e-1111-4222-8333-444455556666", "sent": 1}
    sent = seen[0][2]
    assert sent["source"] == "balance" and sent["transfers"][0] == {
        "amount": 675000, "recipient": "RCP_abc123", "reference": PREF, "reason": "Ocheso Academy earnings"}
    assert signed_calls(log, "ac-payout-sent")[0]["transfers"] == [{"reference": PREF, "transfer_code": "TRF_1"}]


def test_a_refused_bulk_transfer_is_recorded_and_left_to_retry(monkeypatch, on):
    claim = {"batch": "b1", "currency": "NGN", "transfers": [{"reference": PREF, "amount": 1, "recipient": "RCP_x"}]}
    log = install(monkeypatch, {"academy_call": lambda p: claim if "claim" in p["p_payload"] else {"ok": False}})
    fake_paystack(monkeypatch, {("POST", "/transfer/bulk"): (400, {"status": False, "message": "Insufficient balance"})})
    from academy import money

    assert money.send_batch("b1")["error"] == "provider_refused"
    assert "error" in signed_calls(log, "ac-payout-sent")[0]


def test_large_batches_go_in_hundreds(monkeypatch, on):
    from academy import paystack

    seen = fake_paystack(monkeypatch, {("POST", "/transfer/bulk"): lambda req: (200, {"status": True, "data": [
        {"reference": t["reference"], "transfer_code": "T"} for t in json.loads(req.content)["transfers"]]})})
    out = paystack.bulk_transfer("NGN", [{"reference": f"OCHP-{i:016X}", "amount": 1, "recipient": "R"}
                                         for i in range(250)])
    assert len(out) == 250 and [len(s[2]["transfers"]) for s in seen] == [100, 100, 50]


# --- refunds -----------------------------------------------------------------------

def test_refund_to_card_prepares_then_asks_paystack(monkeypatch, on):
    r = {"refund_id": "r1", "reference": REF, "amount_minor": 600000, "currency": "NGN"}
    log = install(monkeypatch, {"academy_refund_to_card": r, "academy_call": {"updated": True}})
    seen = fake_paystack(monkeypatch, {("POST", "/refund"): (200, {"status": True, "data": {"id": 3018284}})})
    resp = client.post("/v1/academy/admin/lessons/6b1d1f3e-1111-4222-8333-444455556666/decide", headers=AUTH,
                       json={"outcome": "refund_card"})
    assert resp.json()["refund"]["sent"] is True
    assert seen[0][2] == {"transaction": REF, "amount": 600000}
    assert signed_calls(log, "ac-refund-started") == [
        {"refund_id": "r1", "provider_refund_id": "3018284", "kind": "ac-refund-started",
         "exp": signed_calls(log, "ac-refund-started")[0]["exp"]}]


def test_a_refund_paystack_refuses_waits_for_the_tick(monkeypatch, on):
    log = install(monkeypatch, {"academy_refund_to_card": {"refund_id": "r1", "reference": REF, "amount_minor": 5}})
    fake_paystack(monkeypatch, {("POST", "/refund"): (400, {"status": False})})
    resp = client.post("/v1/academy/admin/lessons/6b1d1f3e-1111-4222-8333-444455556666/decide", headers=AUTH,
                       json={"outcome": "refund_card"})
    assert resp.status_code == 200 and resp.json()["refund"]["sent"] is False
    assert signed_calls(log, "ac-refund-started") == []


# --- the webhook -------------------------------------------------------------------

def deliver(event: dict):
    raw = json.dumps(event).encode()
    sig = hmac.new(KEY.encode(), raw, hashlib.sha512).hexdigest()
    return client.post("/v1/academy/paystack/webhook", content=raw, headers={"x-paystack-signature": sig})


def seen_store():
    rows: set = set()

    def answer(params):
        body = json.loads(params["p_payload"])
        if body["kind"] == "ac-webhook-seen":
            if body.get("peek"):
                return {"seen": (body["event"], body["key"]) in rows}
            rows.add((body["event"], body["key"]))
            return {"first": True}
        return {"updated": True}
    return answer


def test_transfer_events_are_verified_before_anything_moves(monkeypatch, on):
    log = install(monkeypatch, {"academy_call": seen_store()})
    hits = fake_paystack(monkeypatch, {("GET", f"/transfer/verify/{PREF}"): (200, {"status": True, "data": {
        "reference": PREF, "status": "reversed", "amount": 675000, "transfer_code": "TRF_1"}})})
    event = {"event": "transfer.success", "data": {"reference": PREF}}  # the body says success; Paystack says reversed
    assert deliver(event).json() == {"ok": True}
    (result,) = signed_calls(log, "ac-payout-result")
    assert result["status"] == "reversed" and result["fee"] == 2500
    assert deliver(event).json() == {"ok": True, "duplicate": True} and len(hits) == 1


def test_a_pending_transfer_makes_paystack_retry(monkeypatch, on):
    log = install(monkeypatch, {"academy_call": seen_store()})
    fake_paystack(monkeypatch, {("GET", f"/transfer/verify/{PREF}"): (200, {"status": True, "data": {
        "reference": PREF, "status": "pending", "amount": 1}})})
    assert deliver({"event": "transfer.success", "data": {"reference": PREF}}).status_code == 503
    assert signed_calls(log, "ac-payout-result") == []


def test_refund_events_are_checked_with_paystack(monkeypatch, on):
    log = install(monkeypatch, {"academy_call": seen_store()})
    fake_paystack(monkeypatch, {("GET", "/refund/3018284"): (200, {"status": True, "data": {"status": "processed"}})})
    assert deliver({"event": "refund.processed", "data": {"id": 3018284, "status": "processed"}}).json() == {"ok": True}
    (result,) = signed_calls(log, "ac-refund-result")
    assert result["provider_refund_id"] == "3018284" and result["status"] == "processed"


def test_other_peoples_transfers_are_ignored(monkeypatch, on):
    log = install(monkeypatch, {"academy_call": seen_store()})
    seen = fake_paystack(monkeypatch, {})
    assert deliver({"event": "transfer.success", "data": {"reference": "payroll-123"}}).json() == {"ok": True}
    assert seen == [] and signed_calls(log, "ac-payout-result") == []


# --- the tick ----------------------------------------------------------------------

def tick_body(kind="academy-tick", ts=None):
    return json.dumps({"kind": kind, "ts": int(ts or time.time()), "nonce": "abc"}, separators=(",", ":")).encode()


def test_the_tick_needs_its_own_key(monkeypatch, on):
    from tokens import ACADEMY_TICK_LABEL, TICK_LABEL, tick_signature

    install(monkeypatch, {"academy_call": {"due": []}})
    body = tick_body()
    ok = client.post("/v1/internal/academy-tick", content=body,
                     headers={"X-Ocheso-Tick": tick_signature(body, label=ACADEMY_TICK_LABEL)})
    assert ok.status_code == 200 and ok.json()["ok"] is True
    autopilot_key = client.post("/v1/internal/academy-tick", content=body,
                                headers={"X-Ocheso-Tick": tick_signature(body, label=TICK_LABEL)})
    assert autopilot_key.status_code == 401
    plain = tick_body("tick")
    wrong_kind = client.post("/v1/internal/academy-tick", content=plain,
                             headers={"X-Ocheso-Tick": tick_signature(plain, label=ACADEMY_TICK_LABEL)})
    assert wrong_kind.status_code == 401
    stale = tick_body(ts=time.time() - 600)
    assert client.post("/v1/internal/academy-tick", content=stale,
                       headers={"X-Ocheso-Tick": tick_signature(stale, label=ACADEMY_TICK_LABEL)}).status_code == 401


def test_the_tick_runs_what_is_due_and_survives_a_failing_job(monkeypatch, on):
    from academy import tick

    calls: list = []

    def call(kind, body):
        calls.append((kind, body))
        if kind == "ac-tick-due":
            return {"due": ["complete", "release", "audit", "payouts:NG"]}
        if kind == "ac-tick-release":
            raise RuntimeError("database hiccup")
        if kind == "ac-payout-build":
            return {"built": [{"id": "b1", "status": "built"}]}
        if kind == "ac-tick-audit":
            return {"unbalanced_txns": 0, "total": 0}
        if kind == "ac-tick-purge":
            return {"due": 2, "sent": 0, "waiting": "storage key not set in Vault"}
        return {}

    out = tick.run_tick(call)
    assert out["done"]["release"] == "error: RuntimeError"
    assert out["done"]["audit"] == {"unbalanced_txns": 0, "total": 0,
                                    "purge": {"due": 2, "sent": 0, "waiting": "storage key not set in Vault"}}
    # A batch waiting for finance is built, not sent.
    assert out["done"]["payouts:NG"] == {"built": [{"id": "b1", "status": "built"}], "sent": []}
    assert ("ac-payout-build", {"country": "NG"}) in calls
    assert not any(k == "ac-payout-claim" for k, _ in calls)


def test_lapsed_holds_get_a_last_verify(monkeypatch, on):
    from academy import tick

    fake_paystack(monkeypatch, {("GET", f"/transaction/verify/{REF}"): (200, {"status": True, "data": {
        "reference": REF, "status": "success", "amount": 600000, "currency": "NGN", "id": 1, "fees": 0}})})
    calls: list = []

    def call(kind, body):
        calls.append((kind, body))
        if kind == "ac-tick-due":
            return {"due": ["holds"]}
        if kind == "ac-tick-holds":
            return {"released_holds": 1} if body.get("verified") else {"verify_first": [REF]}
        return {"status": "settled"}

    tick.run_tick(call)
    assert [k for k, _ in calls] == ["ac-tick-due", "ac-tick-holds", "ac-settle", "ac-tick-holds"]


# --- the emails --------------------------------------------------------------------

def test_academy_emails_render_in_the_readers_zone():
    import mail

    booked = mail.render({"template": "academy_booked", "to": "t@x.ng", "data": {
        "role": "student", "with": "Bola Adeyemi", "kind": "trial", "minutes": 60, "price_minor": 300000,
        "currency": "NGN", "starts_at": "2027-01-11T17:00:00Z", "timezone": "Africa/Lagos"}})
    assert booked["subject"] == "Booked: trial lesson with Bola Adeyemi, Mon 11 Jan, 18:00"
    assert "₦3,000" in booked["text"]
    coach = mail.render({"template": "academy_reminder", "to": "b@x.ng", "data": {
        "role": "coach", "with": "Tunde", "lead": "1h", "minutes": 30, "has_link": False,
        "starts_at": "2027-01-11T17:00:00Z", "timezone": "Europe/London"}})
    assert "17:00" in coach["subject"] and "haven't added the video link" in coach["text"]
    payout = mail.render({"template": "academy_payout", "to": "b@x.ng",
                          "data": {"amount_minor": 675050, "currency": "NGN", "reference": PREF}})
    assert payout["subject"] == "₦6,750.50 is on its way to your bank"
    with pytest.raises(mail.Unrenderable):
        mail.render({"template": "academy_payout", "to": "b@x.ng", "data": {}})
