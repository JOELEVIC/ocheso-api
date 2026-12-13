"""
Paystack (core/academy/paystack.py) and the week 4 money routes. Nothing here
talks to Paystack: its answers are faked. What settles, and the ledger it
posts, is proven against Postgres in db/test/test_academy.py.
"""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from fakedb import install
from main import app

client = TestClient(app)
AUTH = {"Authorization": "Bearer user-jwt"}
KEY = "sk_test_abc123"
REF = "OCH-0123456789ABCDEF"


@pytest.fixture
def on(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "ACADEMY_ENABLED", True)
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", KEY)
    monkeypatch.setattr(settings, "PAYSTACK_ENV", "test")


def sign(body: bytes, key: str = KEY) -> str:
    return hmac.new(key.encode(), body, hashlib.sha512).hexdigest()


def fake_paystack(monkeypatch, routes: dict):
    """Answer Paystack's API from `routes`: {(method, path): (status, json)}."""
    seen: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content, request.headers.get("authorization")))
        status, body = routes.get((request.method, request.url.path), (404, {"status": False}))
        return httpx.Response(status, json=body)

    from academy import paystack

    monkeypatch.setattr(paystack, "TRANSPORT", httpx.MockTransport(handler))
    return seen


def verified(status="success", amount=600000, currency="NGN", reference=REF):
    return (200, {"status": True, "data": {"status": status, "amount": amount, "currency": currency,
                                           "reference": reference, "id": 42, "fees": 9000, "channel": "card",
                                           "paid_at": "2027-01-10T10:00:00Z"}})


def calls(log, kind):
    return [json.loads(params["p_payload"]) for k, _, name, params in log
            if name == "academy_call" and json.loads(params["p_payload"])["kind"] == kind]


# --- signatures ----------------------------------------------------------------

def test_signature_checks(on):
    from academy import paystack

    body = b'{"event":"charge.success"}'
    assert paystack.signature_ok(body, sign(body))
    assert paystack.signature_ok(body, sign(body).upper())
    assert not paystack.signature_ok(body + b" ", sign(body))
    assert not paystack.signature_ok(body, sign(body, "sk_test_other"))
    assert not paystack.signature_ok(body, None)


def test_no_key_no_signature(monkeypatch, on):
    from academy import paystack
    from config import settings

    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "")
    body = b"{}"
    assert not paystack.signature_ok(body, sign(body, ""))


# --- paying -------------------------------------------------------------------

def test_pay_by_card_needs_paystack_switched_on(monkeypatch, on):
    from config import settings

    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "")
    log = install(monkeypatch, {})
    r = client.post("/v1/academy/lessons/6b1d1f3e-1111-4222-8333-444455556666/pay", headers=AUTH, json={})
    assert r.status_code == 503 and r.json()["code"] == "payments_unavailable"
    assert not any(name == "academy_payment_start" for _, _, name, _ in log)


def test_pay_by_card_starts_a_checkout(monkeypatch, on):
    lid = "6b1d1f3e-1111-4222-8333-444455556666"
    install(monkeypatch, {"academy_payment_start": {
        "reference": REF, "charge_minor": 600000, "currency": "NGN", "lesson_id": lid, "payer_id": "u1",
        "email": "ada@example.com"}})
    seen = fake_paystack(monkeypatch, {("POST", "/transaction/initialize"): (200, {
        "status": True, "data": {"authorization_url": "https://checkout.paystack.com/abc"}})})
    r = client.post(f"/v1/academy/lessons/{lid}/pay", headers=AUTH, json={"method": "paystack"})
    assert r.status_code == 200
    assert r.json() == {"reference": REF, "authorization_url": "https://checkout.paystack.com/abc"}
    method, path, content, auth = seen[0]
    sent = json.loads(content)
    assert auth == f"Bearer {KEY}"
    assert sent["amount"] == 600000 and sent["currency"] == "NGN" and sent["reference"] == REF
    assert sent["callback_url"].endswith(f"/academy/pay/return?ref={REF}")
    assert sent["metadata"] == {"lesson_id": lid, "payer_id": "u1"}


def test_paystack_refusing_is_a_clean_error(monkeypatch, on):
    install(monkeypatch, {"academy_payment_start": {
        "reference": REF, "charge_minor": 600000, "currency": "NGN", "lesson_id": "l", "payer_id": "u",
        "email": "a@b.c"}})
    fake_paystack(monkeypatch, {("POST", "/transaction/initialize"): (400, {"status": False, "message": "no"})})
    r = client.post("/v1/academy/lessons/6b1d1f3e-1111-4222-8333-444455556666/pay", headers=AUTH, json={})
    assert r.status_code == 502 and r.json()["code"] == "provider_refused"


def test_pay_by_credit_never_calls_paystack(monkeypatch, on):
    log = install(monkeypatch, {"academy_pay_by_credit": {"status": "booked"}})
    seen = fake_paystack(monkeypatch, {})
    r = client.post("/v1/academy/lessons/6b1d1f3e-1111-4222-8333-444455556666/pay", headers=AUTH,
                    json={"method": "credit"})
    assert r.json() == {"status": "booked"} and seen == []
    assert log[-1][2] == "academy_pay_by_credit"


def test_hold_sends_the_time_as_given(monkeypatch, on):
    log = install(monkeypatch, {"academy_hold_lesson": {"id": "l1", "status": "held"}})
    r = client.post("/v1/academy/lessons/hold", headers=AUTH, json={
        "coach_id": "6b1d1f3e-1111-4222-8333-444455556666", "starts_at": "2027-01-10T17:00:00Z", "minutes": 60})
    assert r.status_code == 201
    params = log[-1][3]
    assert params["p_kind"] == "regular" and params["p_minutes"] == 60
    assert params["p_starts_at"].startswith("2027-01-10T17:00:00")
    assert client.post("/v1/academy/lessons/hold", headers=AUTH, json={
        "coach_id": "6b1d1f3e-1111-4222-8333-444455556666", "starts_at": "2027-01-10T17:00:00Z",
        "minutes": 20}).status_code == 422


# --- the return page's poll ------------------------------------------------------

def test_an_open_payment_is_verified_then_settled(monkeypatch, on):
    states = iter([{"status": "initialized", "provider": "paystack"}, {"status": "success", "outcome": "booked"}])
    log = install(monkeypatch, {"academy_payment": lambda p: next(states), "academy_call": {"status": "settled"}})
    fake_paystack(monkeypatch, {("GET", f"/transaction/verify/{REF}"): verified()})
    r = client.get(f"/v1/academy/payments/{REF}", headers=AUTH)
    assert r.json() == {"status": "success", "outcome": "booked"}
    (body,) = calls(log, "ac-settle")
    assert body["reference"] == REF and body["verified"]["amount"] == 600000 and body["verified"]["fees"] == 9000


def test_a_pending_verify_settles_nothing(monkeypatch, on):
    log = install(monkeypatch, {"academy_payment": {"status": "initialized", "provider": "paystack"}})
    fake_paystack(monkeypatch, {("GET", f"/transaction/verify/{REF}"): verified(status="ongoing")})
    assert client.get(f"/v1/academy/payments/{REF}", headers=AUTH).json()["status"] == "initialized"
    assert calls(log, "ac-settle") == [] and calls(log, "ac-payment-failed") == []


def test_a_failed_verify_marks_the_payment(monkeypatch, on):
    log = install(monkeypatch, {"academy_payment": {"status": "initialized", "provider": "paystack"},
                                "academy_call": {"updated": True}})
    fake_paystack(monkeypatch, {("GET", f"/transaction/verify/{REF}"): verified(status="abandoned")})
    client.get(f"/v1/academy/payments/{REF}", headers=AUTH)
    assert calls(log, "ac-payment-failed")[0]["status"] == "abandoned"


def test_a_verify_about_another_reference_is_not_trusted(monkeypatch, on):
    log = install(monkeypatch, {"academy_payment": {"status": "initialized", "provider": "paystack"}})
    fake_paystack(monkeypatch, {("GET", f"/transaction/verify/{REF}"): verified(reference="OCH-FFFFFFFFFFFFFFFF")})
    client.get(f"/v1/academy/payments/{REF}", headers=AUTH)
    assert calls(log, "ac-settle") == []


def test_odd_references_never_reach_paystack(monkeypatch, on):
    install(monkeypatch, {})
    seen = fake_paystack(monkeypatch, {})
    assert client.get("/v1/academy/payments/..%2Fbank", headers=AUTH).status_code == 404
    assert seen == []


# --- the webhook -----------------------------------------------------------------

def deliver(event: dict, key: str = KEY, header: str = "x-paystack-signature"):
    raw = json.dumps(event).encode()
    return client.post("/v1/academy/paystack/webhook", content=raw, headers={header: sign(raw, key)})


def test_webhook_with_a_bad_signature_is_refused(monkeypatch, on):
    log = install(monkeypatch, {})
    r = deliver({"event": "charge.success", "data": {"reference": REF}}, key="sk_test_wrong")
    assert r.status_code == 401 and log == []


def test_webhook_settles_only_after_a_verify(monkeypatch, on):
    seen_rows: set = set()

    def webhook_seen(params):
        body = json.loads(params["p_payload"])
        if body["kind"] == "ac-webhook-seen":
            if body.get("peek"):
                return {"seen": (body["event"], body["key"]) in seen_rows}
            seen_rows.add((body["event"], body["key"]))
            return {"first": True}
        return {"status": "settled"}

    log = install(monkeypatch, {"academy_call": webhook_seen})
    hits = fake_paystack(monkeypatch, {("GET", f"/transaction/verify/{REF}"): verified()})
    event = {"event": "charge.success", "data": {"reference": REF, "amount": 1}}  # the body's amount is ignored
    assert deliver(event).json() == {"ok": True}
    assert len(calls(log, "ac-settle")) == 1 and calls(log, "ac-settle")[0]["verified"]["amount"] == 600000
    # Paystack retries with the same body: no second verify, no second settle.
    assert deliver(event, header="paystack-signature").json() == {"ok": True, "duplicate": True}
    assert len(hits) == 1 and len(calls(log, "ac-settle")) == 1


def test_webhook_retries_when_paystack_cant_confirm(monkeypatch, on):
    log = install(monkeypatch, {"academy_call": {"seen": False}})
    fake_paystack(monkeypatch, {})  # verify answers 404
    r = deliver({"event": "charge.success", "data": {"reference": REF}})
    assert r.status_code == 503
    assert not any(not b.get("peek") for b in calls(log, "ac-webhook-seen"))


def test_other_events_are_acknowledged_and_ignored(monkeypatch, on):
    log = install(monkeypatch, {})
    assert deliver({"event": "subscription.create", "data": {}}).json() == {"ok": True}
    assert deliver({"event": "charge.success", "data": {"reference": "T123-not-ours"}}).json() == {"ok": True}
    assert log == []


# --- after booking -------------------------------------------------------------

def test_split_decisions_need_a_share(monkeypatch, on):
    install(monkeypatch, {})
    r = client.post("/v1/academy/admin/lessons/6b1d1f3e-1111-4222-8333-444455556666/decide", headers=AUTH,
                    json={"outcome": "split"})
    assert r.status_code == 400 and r.json()["code"] == "invalid_split"


def test_lesson_routes_ask_the_database_as_the_caller(monkeypatch, on):
    lid = "6b1d1f3e-1111-4222-8333-444455556666"
    log = install(monkeypatch, {"academy_cancel_lesson": {"status": "cancelled_student"},
                                "academy_dispute_lesson": {"status": "disputed"}})
    client.post(f"/v1/academy/lessons/{lid}/cancel", headers=AUTH)
    client.post(f"/v1/academy/lessons/{lid}/dispute", headers=AUTH, json={"reason": "The coach never came"})
    assert [(b, n) for _, b, n, _ in log[-2:]] == [("user-jwt", "academy_cancel_lesson"),
                                                   ("user-jwt", "academy_dispute_lesson")]
    assert client.post("/v1/academy/lessons/not-a-uuid/cancel", headers=AUTH).status_code == 422


def test_a_checkout_page_must_be_https(monkeypatch, on):
    install(monkeypatch, {"academy_payment_start": {
        "reference": REF, "charge_minor": 600000, "currency": "NGN", "lesson_id": "l", "payer_id": "u",
        "email": "a@b.c"}})
    fake_paystack(monkeypatch, {("POST", "/transaction/initialize"): (200, {
        "status": True, "data": {"authorization_url": "http://evil.example/pay"}})})
    r = client.post("/v1/academy/lessons/6b1d1f3e-1111-4222-8333-444455556666/pay", headers=AUTH, json={})
    assert r.status_code == 502 and r.json()["code"] == "provider_refused"
