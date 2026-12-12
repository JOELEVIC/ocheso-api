"""
Ocheso Academy ratings, week 2: reading Lichess and Chess.com (core/academy/
links.py, against a fake transport, never the real sites) and the routes that
link a rating (core/routers/academy.py, against tests/fakedb.py). What the
database allows is proven in db/test/test_academy.py.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient
from postgrest import APIError

from academy import links
from fakedb import install
from main import app

client = TestClient(app)
AUTH = {"Authorization": "Bearer user-jwt"}


@pytest.fixture
def on(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "ACADEMY_ENABLED", True)


def fake_site(routes: dict[str, tuple[int, object]], seen: list | None = None) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        status, body = routes.get(str(request.url), (404, {}))
        return httpx.Response(status, json=body)
    return httpx.Client(transport=httpx.MockTransport(handle), headers={"User-Agent": links.USER_AGENT})


LICHESS = {
    "id": "ada_plays", "username": "Ada_Plays", "title": "FM",
    "profile": {"bio": "Chess coach in Lagos. OCH-7K3QZ", "location": "Lagos"},
    "perfs": {"rapid": {"rating": 2010, "games": 412, "prov": False},
              "classical": {"rating": 2100, "games": 8, "prov": True},
              "blitz": {"rating": 2150, "games": 1300}},
}


# -----------------------------------------------------------------------------
# Reading the sites
# -----------------------------------------------------------------------------

def test_lichess_finds_the_code_and_keeps_established_ratings_only():
    seen: list = []
    c = fake_site({"https://lichess.org/api/user/ada_plays": (200, LICHESS)}, seen)
    p = links.lichess("ada_plays", "och-7k3qz", client=c)
    assert p.found_proof
    assert p.ratings == {"rapid": {"r": 2010, "games": 412}, "blitz": {"r": 2150, "games": 1300}}
    assert p.title == "FM"
    assert seen[0].headers["User-Agent"] == links.USER_AGENT


def test_lichess_without_the_code_is_not_proof():
    c = fake_site({"https://lichess.org/api/user/ada_plays": (200, LICHESS)})
    assert not links.lichess("ada_plays", "OCH-AAAAA", client=c).found_proof


def test_lichess_closed_or_missing_accounts_are_refused():
    closed = dict(LICHESS, tosViolation=True)
    with pytest.raises(links.LinkError) as e:
        links.lichess("ada_plays", "OCH-7K3QZ", client=fake_site({"https://lichess.org/api/user/ada_plays": (200, closed)}))
    assert e.value.code == "account_closed"
    with pytest.raises(links.LinkError) as e:
        links.lichess("nobody_here", "OCH-7K3QZ", client=fake_site({}))
    assert e.value.code == "account_not_found"


def test_rate_limited_site_says_so():
    with pytest.raises(links.LinkError) as e:
        links.lichess("ada_plays", "x", client=fake_site({"https://lichess.org/api/user/ada_plays": (429, {})}))
    assert (e.value.status, e.value.code) == (503, "site_busy")


def test_chesscom_reads_location_and_counts_games():
    c = fake_site({
        "https://api.chess.com/pub/player/adachess": (200, {"username": "adachess", "location": "Abuja OCH-7K3QZ",
                                                          "status": "premium"}),
        "https://api.chess.com/pub/player/adachess/stats": (200, {
            "chess_rapid": {"last": {"rating": 1650}, "record": {"win": 40, "loss": 30, "draw": 5}},
            "chess_blitz": {"last": {"rating": 1500}, "record": {"win": 0, "loss": 0, "draw": 0}},
            "chess_daily": {"last": {"rating": 1900}, "record": {"win": 9}},
        }),
    })
    p = links.chesscom("adachess", "OCH-7K3QZ", client=c)
    assert p.found_proof
    assert p.ratings == {"rapid": {"r": 1650, "games": 75}}


def test_chesscom_fair_play_closure_is_refused():
    c = fake_site({"https://api.chess.com/pub/player/cheater": (200, {"status": "closed:fair_play_violations"})})
    with pytest.raises(links.LinkError) as e:
        links.chesscom("cheater", "x", client=c)
    assert e.value.code == "account_closed"


def test_usernames_are_checked_before_any_request():
    seen: list = []
    with pytest.raises(links.LinkError):
        links.lichess("../admin", "x", client=fake_site({}, seen))
    assert seen == []


def test_fide_player_from_lichess_mirror_splits_womens_titles():
    c = fake_site({"https://lichess.org/api/fide/player/8500123": (200, {
        "id": 8500123, "name": "Okafor, Adaeze", "federation": "NGR", "year": 1996, "title": "WFM",
        "standard": 1980, "rapid": 1900})})
    p = links.fide_player("8500123", client=c)
    assert p["name"] == "Okafor, Adaeze" and p["b_year"] == 1996
    assert p["title"] is None and p["w_title"] == "WFM"
    assert links.fide_player("8500999", client=fake_site({})) is None
    assert links.fide_player("not-a-number") is None


# -----------------------------------------------------------------------------
# The routes
# -----------------------------------------------------------------------------

def _refusal(status: int, hint: str) -> APIError:
    return APIError({"code": f"OA{status}", "message": "refused", "hint": hint, "details": None})


def test_levels_are_public(monkeypatch, on):
    install(monkeypatch, {})
    r = client.get("/v1/academy/levels")
    assert r.status_code == 200
    body = r.json()
    assert body[0] == {"level": 1, "from": 0, "to": 800}
    assert body[-1] == {"level": 10, "from": 2400, "to": None}


def test_ratings_need_membership(monkeypatch, on):
    install(monkeypatch, {"academy_ratings": None})
    r = client.get("/v1/academy/ratings", headers=AUTH)
    assert r.status_code == 404 and r.json()["code"] == "not_joined"


def test_start_link_runs_as_the_caller(monkeypatch, on):
    log = install(monkeypatch, {"academy_link_start": {"id": "l1", "proof_code": "OCH-7K3QZ"}})
    r = client.post("/v1/academy/ratings/links", headers=AUTH, json={"system": "lichess", "external_id": " Ada_Plays "})
    assert r.status_code == 201
    assert log[-1] == ("rpc", "user-jwt", "academy_link_start", {"p_system": "lichess", "p_external_id": "Ada_Plays"})


def test_unknown_fide_id_is_looked_up_once_then_retried(monkeypatch, on):
    calls = {"n": 0}

    def start(params):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _refusal(404, "fide_not_found")
        return {"id": "l2", "status": "claimed"}

    log = install(monkeypatch, {"academy_link_start": start, "academy_call": {"ok": True}})
    monkeypatch.setattr(links, "fide_player", lambda fid: {"fide_id": fid, "name": "Okafor, Adaeze", "b_year": 1996})
    r = client.post("/v1/academy/ratings/links", headers=AUTH, json={"system": "fide", "external_id": "8500123"})
    assert r.status_code == 201, r.text
    signed = [e for e in log if e[2] == "academy_call"]
    assert len(signed) == 1
    payload = json.loads(signed[0][3]["p_payload"])
    assert payload["kind"] == "ac-fide-upsert" and payload["player"]["fide_id"] == "8500123"
    assert signed[0][1] != "user-jwt"   # the dispatcher is called as anon, with the API's signature


def test_unknown_fide_id_everywhere_is_404(monkeypatch, on):
    install(monkeypatch, {"academy_link_start": _refusal(404, "fide_not_found")})
    monkeypatch.setattr(links, "fide_player", lambda fid: None)
    r = client.post("/v1/academy/ratings/links", headers=AUTH, json={"system": "fide", "external_id": "8500999"})
    assert r.status_code == 404 and r.json()["code"] == "fide_not_found"


def test_check_signs_the_ratings_it_read(monkeypatch, on):
    log = install(monkeypatch, {
        "academy_link_check": {"id": "l1", "profile_id": "u1", "system": "lichess", "external_id": "ada_plays",
                               "proof_code": "OCH-7K3QZ", "status": "claimed"},
        "academy_call": {"status": "verified"},
    })
    monkeypatch.setattr(links, "read", lambda system, user, code: links.Profile(
        True, {"rapid": {"r": 2010, "games": 412}}, "FM"))
    r = client.post("/v1/academy/ratings/links/l1/check", headers=AUTH)
    assert r.status_code == 200 and r.json() == {"status": "verified"}
    payload = json.loads([e for e in log if e[2] == "academy_call"][0][3]["p_payload"])
    assert payload["kind"] == "ac-link-verify"
    assert payload["by"] == "u1" and payload["link"] == "l1"
    assert payload["ratings"] == {"rapid": {"r": 2010, "games": 412}}


def test_check_without_the_code_says_where_to_put_it(monkeypatch, on):
    log = install(monkeypatch, {"academy_link_check": {"id": "l1", "profile_id": "u1", "system": "chesscom",
                                                       "external_id": "adachess", "proof_code": "OCH-7K3QZ"}})
    monkeypatch.setattr(links, "read", lambda *a: links.Profile(False))
    r = client.post("/v1/academy/ratings/links/l1/check", headers=AUTH)
    assert r.status_code == 409
    assert r.json()["code"] == "proof_not_found" and "Location" in r.json()["detail"]
    assert not [e for e in log if e[2] == "academy_call"]


def test_check_passes_site_trouble_through(monkeypatch, on):
    install(monkeypatch, {"academy_link_check": {"id": "l1", "profile_id": "u1", "system": "lichess",
                                                 "external_id": "ada_plays", "proof_code": "x"}})

    def boom(*a):
        raise links.LinkError(503, "site_busy", "Lichess asked us to slow down.")
    monkeypatch.setattr(links, "read", boom)
    r = client.post("/v1/academy/ratings/links/l1/check", headers=AUTH)
    assert r.status_code == 503 and r.json()["code"] == "site_busy"


def test_reviewer_decision_goes_to_the_database(monkeypatch, on):
    log = install(monkeypatch, {"academy_verify_link": {"status": "verified"}})
    r = client.post("/v1/academy/admin/links/l9", headers=AUTH, json={"ok": True, "note": "ID checked"})
    assert r.status_code == 200
    assert log[-1] == ("rpc", "user-jwt", "academy_verify_link", {"p_link": "l9", "p_ok": True, "p_note": "ID checked"})
