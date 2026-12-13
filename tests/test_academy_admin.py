"""
Week 7: the ratings desk over HTTP. The routes only name RPCs; who may call
them and what they change is proven in db/test/test_academy.py. Here: the
right RPC, the right arguments, and bad input stopped at the door.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fakedb import install
from main import app

client = TestClient(app)
AUTH = {"Authorization": "Bearer user-jwt"}
FLAG = "6b1d1f3e-1111-4222-8333-444455556666"


@pytest.fixture
def on(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "ACADEMY_ENABLED", True)


def rpcs(log):
    return [(name, params) for _, _, name, params in log]


def test_the_desk_and_the_flags(monkeypatch, on):
    log = install(monkeypatch, {"academy_ratings_desk": {"index_version": 1}, "academy_rating_flags": []})
    assert client.get("/v1/academy/admin/ratings", headers=AUTH).json() == {"index_version": 1}
    assert client.get("/v1/academy/admin/ratings/flags?status=cleared", headers=AUTH).json() == []
    assert rpcs(log) == [("academy_ratings_desk", {}), ("academy_rating_flags", {"p_status": "cleared"})]


def test_a_flag_is_decided(monkeypatch, on):
    log = install(monkeypatch, {"academy_flag_decide": {"status": "actioned"}})
    r = client.post(f"/v1/academy/admin/ratings/flags/{FLAG}", headers=AUTH,
                    json={"status": "actioned", "note": "Account closed"})
    assert r.json() == {"status": "actioned"}
    assert rpcs(log) == [("academy_flag_decide", {"p_flag": FLAG, "p_status": "actioned", "p_note": "Account closed"})]


def test_a_flag_is_raised_by_hand(monkeypatch, on):
    log = install(monkeypatch, {"academy_flag_raise": {"kind": "manual"}})
    client.post("/v1/academy/admin/ratings/flags", headers=AUTH,
                json={"username": "bola_31e04", "pool": "rapid", "note": "Arbiter report"})
    assert rpcs(log) == [("academy_flag_raise", {"p_username": "bola_31e04", "p_pool": "rapid",
                                                 "p_note": "Arbiter report"})]


def test_recompute_goes_in_batches(monkeypatch, on):
    log = install(monkeypatch, {"academy_recompute_index": {"done": 3, "left": 0}})
    assert client.post("/v1/academy/admin/ratings/recompute?limit=50", headers=AUTH).json() == {"done": 3, "left": 0}
    assert rpcs(log) == [("academy_recompute_index", {"p_limit": 50})]
    assert client.post("/v1/academy/admin/ratings/recompute?limit=5000", headers=AUTH).status_code == 422


@pytest.mark.parametrize("path,body", [
    (f"/v1/academy/admin/ratings/flags/{FLAG}", {"status": "deleted"}),
    (f"/v1/academy/admin/ratings/flags/{FLAG}", {"status": "cleared", "extra": 1}),
    ("/v1/academy/admin/ratings/flags/not-a-uuid", {"status": "cleared"}),
    ("/v1/academy/admin/ratings/flags", {"username": "x", "note": "n"}),
    ("/v1/academy/admin/ratings/flags", {"username": "bola", "pool": "bullet", "note": "n"}),
])
def test_bad_input_never_reaches_the_database(monkeypatch, on, path, body):
    log = install(monkeypatch, {})
    assert client.post(path, headers=AUTH, json=body).status_code == 422
    assert log == []


def test_the_desk_needs_a_session(monkeypatch, on):
    install(monkeypatch, {})
    assert client.get("/v1/academy/admin/ratings").status_code == 401


def test_the_launch_check_adds_what_only_the_api_knows(monkeypatch, on):
    from config import settings

    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", "sk_test_x")
    monkeypatch.setattr(settings, "PAYSTACK_ENV", "test")
    log = install(monkeypatch, {"academy_launch_check": {"country": "NG", "items": [{"key": "tick", "ok": True}]}})
    r = client.get("/v1/academy/admin/launch", headers=AUTH).json()
    keys = [i["key"] for i in r["items"]]
    assert keys == ["academy_enabled", "paystack_live", "mail", "tick"]
    live = next(i for i in r["items"] if i["key"] == "paystack_live")
    assert live["ok"] is False and "test" in live["detail"] and "sk_test" not in str(r)
    assert rpcs(log) == [("academy_launch_check", {"p_country": "NG"})]


def test_a_payment_carries_paystacks_own_mode(monkeypatch):
    from academy import paystack

    v = paystack.Verified(reference="OCH-1", status="success", amount=1, currency="NGN", id="9", fees=0,
                          channel="card", paid_at=None, mode="live")
    assert v.settle_body()["verified"]["mode"] == "live"
