"""Buying Train bundles: who is offered what, and what reaches Paystack.
The money itself is proven in db/test/test_train.py."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fakedb import install
from main import app
from test_academy_money import KEY, REF, deliver, fake_paystack, seen_store, signed_calls

client = TestClient(app)
AUTH = {"Authorization": "Bearer user-jwt"}
NG = {"x-vercel-ip-country": "NG"}
GRANT = "7b1f6f0e-3c44-4a6e-9f0a-0d8d2f5c1a11"
CHECKOUT = "https://checkout.paystack.com/abc"


def keys(monkeypatch, mode: str):
    from config import settings

    monkeypatch.setattr(settings, "ACADEMY_ENABLED", False)
    monkeypatch.setattr(settings, "PAYSTACK_ENV", "live" if mode == "live" else "test")
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", {"off": "", "test": KEY, "live": KEY.replace("test", "live")}[mode])


def shop(on_sale=True, staff=False):
    return lambda p: {"country": p["p_country"] if p["p_country"] == "NG" else "*", "currency": "NGN",
                      "on_sale": on_sale and p["p_country"] == "NG", "staff": staff, "prices": []}


ORDER = {"reference": REF, "charge_minor": 250000, "currency": "NGN", "bundle": "all", "payer_id": GRANT, "email": "a@example.com"}


@pytest.mark.parametrize("mode,on_sale,staff,country,can", [
    ("off", True, True, "NG", False),    # no key: nobody
    ("live", False, False, "NG", False),  # not switched on
    ("live", False, True, "NG", True),    # ...staff try it first
    ("live", True, False, "NG", True),
    ("test", True, False, "NG", False),   # pretend cards never open a real bundle
    ("test", False, True, "NG", True),
    ("live", True, True, "FR", False),
])
def test_who_can_buy(monkeypatch, mode, on_sale, staff, country, can):
    keys(monkeypatch, mode)
    log = install(monkeypatch, {"train_shop": shop(on_sale, staff), "train_buy": ORDER})
    hits = fake_paystack(monkeypatch, {("POST", "/transaction/initialize"): (200, {"status": True, "data": {"authorization_url": CHECKOUT}})})
    here = {**AUTH, "x-vercel-ip-country": country}
    found = client.get("/v1/train/shop", headers=here).json()
    assert found["can_buy"] is can and ("mode" in found) is staff
    r = client.post("/v1/train/buy", headers=here, json={"bundle": "all", "days": 30})
    assert r.status_code == (200 if can else 409)
    assert bool(hits) is can and any(c[2] == "train_buy" for c in log) is can


def test_the_checkout_carries_the_databases_price(monkeypatch):
    keys(monkeypatch, "live")
    log = install(monkeypatch, {"train_shop": shop(), "train_buy": ORDER})
    hits = fake_paystack(monkeypatch, {("POST", "/transaction/initialize"): (200, {"status": True, "data": {"authorization_url": CHECKOUT}})})
    r = client.post("/v1/train/buy", headers={**AUTH, **NG}, json={"bundle": "all", "days": 30})
    assert r.json() == {"reference": REF, "authorization_url": CHECKOUT}
    assert log[-1] == ("rpc", "user-jwt", "train_buy", {"p_bundle": "all", "p_days": 30, "p_country": "NG"})
    body = hits[0][2]
    assert (body["amount"], body["currency"], body["reference"]) == (250000, "NGN", REF)
    assert body["callback_url"].endswith(f"/train/bundles?ref={REF}")
    for wrong in ({"days": 31}, {"amount_minor": 1}, {"country": "ng"}):
        assert client.post("/v1/train/buy", headers={**AUTH, **NG}, json={"bundle": "all", "days": 30, **wrong}).status_code == 422
    assert client.post("/v1/train/buy", headers=NG, json={"bundle": "all", "days": 30}).status_code == 401


def test_only_staff_may_ask_for_another_country(monkeypatch):
    keys(monkeypatch, "live")
    abroad = {**AUTH, "x-vercel-ip-country": "FR"}
    install(monkeypatch, {"train_shop": shop(staff=False), "train_buy": ORDER})
    assert client.get("/v1/train/shop?country=NG", headers=abroad).json()["country"] == "*"
    assert client.post("/v1/train/buy", headers=abroad, json={"bundle": "all", "days": 30, "country": "NG"}).status_code == 409
    install(monkeypatch, {"train_shop": shop(staff=True)})
    assert client.get("/v1/train/shop?country=NG", headers=abroad).json()["country"] == "NG"


def test_coming_back_verifies_then_shows_it(monkeypatch):
    keys(monkeypatch, "live")
    paid = {"n": False}
    log = install(monkeypatch, {"train_payment": lambda p: {"reference": REF, "status": "success" if paid["n"] else "initialized"},
                                "academy_call": lambda p: paid.update(n=True) or {"status": "settled"}})
    fake_paystack(monkeypatch, {("GET", f"/transaction/verify/{REF}"): (200, {"status": True, "data": {
        "reference": REF, "status": "success", "amount": 250000, "currency": "NGN", "id": 5, "fees": 3750, "domain": "live"}})})
    assert client.get(f"/v1/train/payments/{REF}", headers=AUTH).json()["status"] == "success"
    (settled,) = signed_calls(log, "ac-settle")
    assert settled["verified"]["amount"] == 250000 and settled["verified"]["mode"] == "live"
    assert client.get("/v1/train/payments/nonsense", headers=AUTH).status_code == 404


def test_the_webhook_works_while_the_academy_is_closed(monkeypatch):
    keys(monkeypatch, "test")
    log = install(monkeypatch, {"academy_call": seen_store()})
    fake_paystack(monkeypatch, {("GET", f"/transaction/verify/{REF}"): (200, {"status": True, "data": {
        "reference": REF, "status": "success", "amount": 150000, "currency": "NGN", "id": 5}})})
    assert deliver({"event": "charge.success", "data": {"reference": REF}}).json() == {"ok": True}
    assert len(signed_calls(log, "ac-settle")) == 1
    assert client.get("/v1/academy/banks", headers=AUTH).json()["code"] == "academy_off"


def test_the_tick_minds_the_money_while_the_academy_is_closed():
    from academy import tick

    calls: list = []

    def call(kind, body):
        calls.append(kind)
        return {"due": ["pending", "release", "reminders"]} if kind == "ac-tick-due" else {}

    assert tick.run_tick(call, only=tick.MONEY_JOBS)["due"] == ["pending"]
    assert "ac-tick-release" not in calls


def test_refunds_and_the_sale_switch(monkeypatch):
    keys(monkeypatch, "test")
    log = install(monkeypatch, {"train_admin_refund": {"refund_id": "r1", "reference": REF, "amount_minor": 250000, "user_id": GRANT},
                                "train_admin_customer": {"id": GRANT}, "academy_call": {}, "train_admin_shop": {"shops": []}})
    hits = fake_paystack(monkeypatch, {("POST", "/refund"): (200, {"status": True, "data": {"id": 77}})})
    assert client.post(f"/v1/train/admin/grants/{GRANT}/refund", headers=AUTH).json() == {"sent": True, "customer": {"id": GRANT}}
    assert hits[0][2] == {"transaction": REF, "amount": 250000}
    assert signed_calls(log, "ac-refund-started")[0]["provider_refund_id"] == "77"
    assert client.post("/v1/train/admin/shops/NG", headers=AUTH, json={"on": True}).status_code == 409
    assert client.post("/v1/train/admin/shops/NG", headers=AUTH, json={"on": False}).status_code == 200
    keys(monkeypatch, "live")
    assert client.post("/v1/train/admin/shops/NG", headers=AUTH, json={"on": True}).status_code == 200
