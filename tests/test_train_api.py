"""Train's routes (core/routers/train.py): what the API sends the database.
What the database allows is proven in db/test/test_train.py."""

from __future__ import annotations

from fastapi.testclient import TestClient
from postgrest import APIError

from fakedb import install
from main import app

client = TestClient(app)
AUTH = {"Authorization": "Bearer user-jwt"}
USER = "7b1f6f0e-3c44-4a6e-9f0a-0d8d2f5c1a11"


def test_a_visitor_can_look_and_play_level_one(monkeypatch):
    log = install(monkeypatch, {"train_home": {"signed_in": False}, "train_level": {"items": []}})
    assert client.get("/v1/train/home?day=2026-12-25").json() == {"signed_in": False}
    assert log[-1][2:] == ("train_home", {"p_day": "2026-12-25"})
    assert client.get("/v1/train/rooms/shots/1").status_code == 200
    assert log[-1][2:] == ("train_level", {"p_room": "shots", "p_level": 1})


def test_train_is_open_while_the_academy_is_not(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "ACADEMY_ENABLED", False)
    install(monkeypatch, {"train_home": {}})
    assert client.get("/v1/train/home").status_code == 200


def test_finishing_needs_a_sign_in_and_goes_as_the_player(monkeypatch):
    log = install(monkeypatch, {"train_finish": {"score": 6}})
    body = {"answers": {"sh-1": ["e2e4", "a7a8q"], "re-1": ["3"]}, "day": "2026-12-25"}
    assert client.post("/v1/train/rooms/shots/2", json=body).status_code == 401
    assert client.post("/v1/train/rooms/shots/2", json=body, headers=AUTH).json() == {"score": 6}
    assert log[-1] == ("rpc", "user-jwt", "train_finish",
                       {"p_room": "shots", "p_level": 2, "p_answers": body["answers"], "p_day": "2026-12-25"})


def test_a_locked_level_says_which_lock(monkeypatch):
    install(monkeypatch, {"train_level": APIError(
        {"code": "OA403", "message": "Level 4 needs a bundle.", "hint": "needs_bundle", "details": None})})
    r = client.get("/v1/train/rooms/shots/4", headers=AUTH)
    assert (r.status_code, r.json()) == (403, {"detail": "Level 4 needs a bundle.", "code": "needs_bundle"})


def test_granting_a_bundle(monkeypatch):
    log = install(monkeypatch, {"train_admin_grant": {"id": USER}})
    r = client.post("/v1/train/admin/grants", headers=AUTH, json={"user_id": USER, "bundle": "all", "days": 30, "open_all": True})
    assert r.status_code == 200
    assert log[-1][2:] == ("train_admin_grant",
                           {"p_user": USER, "p_bundle": "all", "p_days": 30, "p_open_all": True, "p_note": None})
    for wrong in ({"days": 0}, {"source": "purchase"}, {"user_id": "me"}):
        assert client.post("/v1/train/admin/grants", headers=AUTH,
                           json={"user_id": USER, "bundle": "all", **wrong}).status_code == 422
    assert client.get("/v1/train/admin").status_code == 401
