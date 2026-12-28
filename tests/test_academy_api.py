"""
Ocheso Academy routes, week 1 (core/routers/academy.py): what the API sends
the database and how it answers, with no database (tests/fakedb.py). What the
database allows is proven in db/test/test_academy.py.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from postgrest import APIError

from fakedb import install
from main import app

client = TestClient(app)
AUTH = {"Authorization": "Bearer user-jwt"}


@pytest.fixture
def on(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "ACADEMY_ENABLED", True)


def _refusal(code: str, message: str, hint: str) -> APIError:
    return APIError({"code": code, "message": message, "hint": hint, "details": None})


def test_every_route_is_off_until_enabled(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "ACADEMY_ENABLED", False)
    install(monkeypatch, {})
    for method, path in [("get", "/v1/academy/countries"), ("get", "/v1/academy/me"),
                         ("post", "/v1/academy/join"), ("get", "/v1/academy/admin/countries")]:
        r = getattr(client, method)(path, headers=AUTH)
        assert r.status_code == 503, path
        assert r.json()["code"] == "academy_off"


def test_join_sends_the_callers_answers_as_the_caller(monkeypatch, on):
    log = install(monkeypatch, {"academy_join": {"profile_id": "u1", "country": "NG"}})
    r = client.post("/v1/academy/join", headers=AUTH, json={
        "birth_year": 1995, "birth_month": 4, "country": "NG", "timezone": "Africa/Lagos",
        "languages": ["EN", "yo"], "terms_version": "academy-2027-01", "invite_code": "AB12CD34",
    })
    assert r.status_code == 201
    kind, bearer, fn, params = log[-1]
    assert (kind, bearer, fn) == ("rpc", "user-jwt", "academy_join")
    assert params == {"p_birth_year": 1995, "p_birth_month": 4, "p_country": "NG", "p_timezone": "Africa/Lagos",
                      "p_languages": ["en", "yo"], "p_terms_version": "academy-2027-01", "p_invite_code": "AB12CD34"}


def test_join_needs_a_sign_in(monkeypatch, on):
    install(monkeypatch, {})
    r = client.post("/v1/academy/join", json={
        "birth_year": 1995, "birth_month": 4, "country": "NG", "timezone": "Africa/Lagos",
        "terms_version": "academy-2027-01"})
    assert r.status_code == 401


@pytest.mark.parametrize("body", [
    {"birth_year": 1995, "birth_month": 13, "country": "NG", "timezone": "Africa/Lagos", "terms_version": "x"},
    {"birth_year": 1995, "birth_month": 4, "country": "ng", "timezone": "Africa/Lagos", "terms_version": "x"},
    {"birth_year": 1995, "birth_month": 4, "country": "NG", "timezone": "Africa/Lagos", "terms_version": "x",
     "is_admin": True},
])
def test_join_refuses_malformed_answers_before_the_database(monkeypatch, on, body):
    log = install(monkeypatch, {})
    r = client.post("/v1/academy/join", headers=AUTH, json=body)
    assert r.status_code == 422
    assert not [c for c in log if c[0] == "rpc"]


def test_an_academy_refusal_keeps_its_status_sentence_and_code(monkeypatch, on):
    install(monkeypatch, {"academy_join": _refusal("OA403", "Ocheso Academy is for adults (18 and over) for now.",
                                                  "adults_only")})
    r = client.post("/v1/academy/join", headers=AUTH, json={
        "birth_year": 2012, "birth_month": 1, "country": "NG", "timezone": "Africa/Lagos",
        "terms_version": "academy-2027-01"})
    assert r.status_code == 403
    assert r.json() == {"detail": "Ocheso Academy is for adults (18 and over) for now.", "code": "adults_only"}


@pytest.mark.parametrize("sqlstate,status", [("OA409", 409), ("OA404", 404), ("OA400", 400), ("OA429", 429),
                                             ("OA999", 400)])
def test_academy_sqlstates_map_to_their_status(monkeypatch, on, sqlstate, status):
    install(monkeypatch, {"academy_me": _refusal(sqlstate, "A sentence.", "a_word")})
    r = client.get("/v1/academy/me", headers=AUTH)
    assert r.status_code == status
    assert r.json() == {"detail": "A sentence.", "code": "a_word"}


def test_other_database_errors_are_unchanged(monkeypatch, on):
    # 42501 is not an academy code: Postgres internals stay out of the answer.
    install(monkeypatch, {"academy_me": _refusal("42501", "permission denied for table x", "")})
    r = client.get("/v1/academy/me", headers=AUTH)
    assert r.status_code == 403
    assert r.json() == {"detail": "You don't have permission to do that.", "code": "forbidden"}


def test_me_says_whether_you_have_joined(monkeypatch, on):
    install(monkeypatch, {"academy_me": {"profile": {"id": "u1"}, "member": None, "staff": [], "waitlists": []}})
    assert client.get("/v1/academy/me", headers=AUTH).json()["joined"] is False
    install(monkeypatch, {"academy_me": {"profile": {"id": "u1"}, "member": {"profile_id": "u1"}}})
    assert client.get("/v1/academy/me", headers=AUTH).json()["joined"] is True


def test_countries_hide_commission_and_payout_settings(monkeypatch, on):
    install(monkeypatch, {"academy_countries": [{
        "code": "NG", "name": "Nigeria", "payments_on": False,
        "services": {"news": True, "wallet": False, "commission": {"tiers": [[0, 2500]]}, "payout_weekday": 1}}]})
    got = client.get("/v1/academy/countries").json()
    assert got[0]["services"] == {"news": True, "wallet": False}


def test_update_me_writes_only_your_row(monkeypatch, on):
    log = install(monkeypatch, {
        "academy_me": {"member": {"profile_id": "u1"}},
        "academy_members": lambda ops: [{"profile_id": "u1", "timezone": "Africa/Lagos", "birth_year": 1990}],
    })
    r = client.patch("/v1/academy/me", headers=AUTH, json={"timezone": "Africa/Lagos", "languages": ["EN"]})
    assert r.status_code == 200
    assert "birth_year" not in r.json()


def test_update_me_refuses_fields_it_doesnt_own(monkeypatch, on):
    install(monkeypatch, {})
    for field in ({"roles": ["coach"]}, {"invited_by": "u2"}, {"birth_year": 1990}, {"visibility": {"email": "public"}}):
        assert client.patch("/v1/academy/me", headers=AUTH, json=field).status_code == 422


def test_unknown_member_is_a_404(monkeypatch, on):
    install(monkeypatch, {"academy_profile": None})
    r = client.get("/v1/academy/u/nobody")
    assert r.status_code == 404 and r.json()["code"] == "not_found"


def test_country_change_passes_the_confirmation(monkeypatch, on):
    log = install(monkeypatch, {"academy_set_country": {"code": "NG", "payments_on": True}})
    r = client.patch("/v1/academy/admin/countries/ng", headers=AUTH,
                     json={"changes": {"payments_on": True}, "confirm": "NG"})
    assert r.status_code == 200
    assert log[-1][2:] == ("academy_set_country", {"p_code": "NG", "p_changes": {"payments_on": True}, "p_confirm": "NG"})


def test_commission_change_goes_to_its_own_function(monkeypatch, on):
    log = install(monkeypatch, {"academy_set_commission": {"code": "NG"}})
    r = client.put("/v1/academy/admin/countries/ng/commission", headers=AUTH,
                   json={"tiers": [[0, 2500], [20, 2000]], "invited_bps": 1000, "confirm": "NG"})
    assert r.status_code == 200
    assert log[-1][2:] == ("academy_set_commission", {
        "p_code": "NG", "p_tiers": [(0, 2500), (20, 2000)], "p_invited_bps": 1000, "p_confirm": "NG"})


def test_commission_change_refuses_a_malformed_table(monkeypatch, on):
    install(monkeypatch, {})
    for body in ({"tiers": [], "invited_bps": 0}, {"tiers": [[0]], "invited_bps": 0}, {"tiers": [[0, 2500]]},
                 {"tiers": [[0, 2500.5]], "invited_bps": 0}, {"tiers": [[0, 2500]], "invited_bps": 0, "x": 1}):
        r = client.put("/v1/academy/admin/countries/NG/commission", headers=AUTH, json=body)
        assert r.status_code == 422, body


def test_commission_needs_a_sign_in(monkeypatch, on):
    install(monkeypatch, {})
    r = client.put("/v1/academy/admin/countries/NG/commission", json={"tiers": [[0, 2500]], "invited_bps": 0})
    assert r.status_code == 401
