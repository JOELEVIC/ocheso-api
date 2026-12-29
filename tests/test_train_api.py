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


def test_the_plan_is_saved_and_loaded_in_one_call(monkeypatch):
    log = install(monkeypatch, {"train_sync": {"plan": None}})
    assert client.post("/v1/train/plan", json={}).status_code == 401
    assert client.post("/v1/train/plan", json={}, headers=AUTH).json() == {"plan": None}
    assert log[-1][2:] == ("train_sync", {"p_book": None, "p_since": 0, "p_push": {}})
    one = {"id": USER, "puzzle": "abcd1234-10", "right": True, "day": "2026-12-27"}
    client.post("/v1/train/plan", json={"plan": USER, "since": 7, "push": {"answers": [one], "course": None}}, headers=AUTH)
    # A course let go is said; what wasn't mentioned isn't.
    assert log[-1][3] == {"p_book": USER, "p_since": 7, "p_push": {"answers": [one], "course": None}}
    for wrong in ({"push": {"start": {"id": USER, "source": "chessbase", "username": "x"}}}, {"push": {"answers": [{**one, "id": "1"}]}},
                  {"push": {"user_id": USER}}, {"since": -1}):
        assert client.post("/v1/train/plan", json=wrong, headers=AUTH).status_code == 422
    assert client.delete("/v1/train/plan", headers=AUTH).status_code == 204


def test_reading_on_our_server(monkeypatch):
    log = install(monkeypatch, {"train_read": {"open": True}, "train_read_start": {"status": "finding"}, "train_read_stop": {"open": True}})
    assert client.get("/v1/train/reads").status_code == 401
    assert client.get("/v1/train/reads", headers=AUTH).json() == {"open": True}
    assert client.post("/v1/train/reads", json={"source": "lichess", "username": "ana"}, headers=AUTH).json() == {"status": "finding"}
    assert log[-1][3] == {"p_source": "lichess", "p_username": "ana", "p_want": 50, "p_pace": "all", "p_replace": False}
    for wrong in ({"username": "a/../b"}, {"count": 500}, {"pace": "slow"}):
        assert client.post("/v1/train/reads", json={"source": "lichess", "username": "ana", **wrong}, headers=AUTH).status_code == 422
    assert client.delete("/v1/train/reads", headers=AUTH).status_code == 200


def test_deleting_an_account(monkeypatch):
    log = install(monkeypatch, {"account_deletion": {"blocks": []}, "account_delete": {"deleted": True}})
    assert client.post("/v1/me/deletion", json={"confirm": "DELETE"}).status_code == 401
    assert client.get("/v1/me/deletion", headers=AUTH).json() == {"blocks": []}
    assert client.post("/v1/me/deletion", json={}, headers=AUTH).status_code == 422
    assert client.post("/v1/me/deletion", json={"confirm": "DELETE"}, headers=AUTH).json() == {"deleted": True}
    assert log[-1][2:] == ("account_delete", {"p_confirm": "DELETE"})


def test_the_goodbye_email():
    from mail import render

    m = render({"template": "account_deleted", "to": "a@example.com", "data": {}})
    assert "deleted" in m["subject"] and "Deleted player" in m["text"]


def test_nothing_is_replaced_by_a_player_who_isnt_there(monkeypatch):
    import httpx

    from routers import train

    log = install(monkeypatch, {"train_read_start": {"status": "finding"}})
    answers = {
        "/api/user/ana": (200, {"count": {"all": 9}}), "/api/user/empty": (200, {"count": {"all": 0}}),
        "/api/user/shut": (200, {"disabled": True}), "/pub/player/bo/games/archives": (200, {"archives": ["x"]}),
        "/api/user/busy": (429, {}),
    }

    def site(request):
        status, body = answers.get(request.url.path, (404, {}))
        return httpx.Response(status, json=body)

    monkeypatch.setattr(train, "TRANSPORT", httpx.MockTransport(site))
    ask = lambda source, name, replace=True: client.post(  # noqa: E731
        "/v1/train/reads", json={"source": source, "username": name, "replace": replace}, headers=AUTH)
    for source, name, status, code in (("lichess", "typo", 404, "player_not_found"), ("lichess", "shut", 404, "player_not_found"),
                                       ("chesscom", "typo", 404, "player_not_found"), ("lichess", "empty", 409, "no_games"),
                                       ("lichess", "busy", 503, "site_unreachable")):
        r = ask(source, name)
        assert (r.status_code, r.json()["code"]) == (status, code)
    assert log == []
    assert ask("lichess", "ana").status_code == 200 and ask("chesscom", "Bo").status_code == 200
    # A first read, or the same player again, deletes nothing: no check needed.
    assert ask("lichess", "typo", replace=False).status_code == 200
    assert len(log) == 3


def test_referral_codes(monkeypatch):
    gives = {"ok": True, "code": "OPEN30", "bundle": "all", "days": 30}
    log = install(monkeypatch, {"train_code": gives, "train_code_use": {"ok": False, "says": "That code has ended."},
                                "train_admin_code": {"codes": []}})
    assert client.get("/v1/train/codes/open30").json() == {k: v for k, v in gives.items() if k != "ok"}
    assert client.post("/v1/train/codes/open30").status_code == 401
    r = client.post("/v1/train/codes/open30", headers=AUTH)
    assert (r.status_code, r.json()["code"], r.json()["detail"]) == (404, "code_refused", "That code has ended.")
    assert client.post("/v1/train/admin/codes", headers=AUTH, json={"code": "OPEN30", "bundle": "all", "days": 30}).status_code == 200
    # Only what was named, so nothing else about the code changes.
    assert log[-1][2:] == ("train_admin_code", {"p_code": "OPEN30", "p_change": {"bundle": "all", "days": 30}, "p_new": True})
    assert client.patch("/v1/train/admin/codes/OPEN30", headers=AUTH, json={"active": False, "days": None}).status_code == 200
    assert log[-1][3] == {"p_code": "OPEN30", "p_change": {"active": False, "days": None}, "p_new": False}
    for wrong in ({"off": 100}, {"days": 0}, {"used": 0}, {"max_uses": 0}):
        assert client.patch("/v1/train/admin/codes/OPEN30", headers=AUTH, json=wrong).status_code == 422
    assert client.post("/v1/train/admin/codes", headers=AUTH, json={"code": "a b c"}).status_code == 422


def test_your_bundles_and_payments_are_only_yours(monkeypatch):
    log = install(monkeypatch, {"train_mine": {"passes": [], "payments": []}})
    assert client.get("/v1/train/mine").status_code == 401
    assert client.get("/v1/train/mine", headers=AUTH).json() == {"passes": [], "payments": []}
    assert log[-1] == ("rpc", "user-jwt", "train_mine", {})
