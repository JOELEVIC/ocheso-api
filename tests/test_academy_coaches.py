"""
Ocheso Academy coaches, week 3: the routes in core/routers/academy.py against
tests/fakedb.py. What the database allows (the listing bar, the reviewer's
country, uploads under the coach's own folder) is proven in
db/test/test_academy.py; these prove each route asks for the right thing,
as the right person, and shapes the answer.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fakedb import install
from main import app

client = TestClient(app)
AUTH = {"Authorization": "Bearer user-jwt"}


@pytest.fixture
def on(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "ACADEMY_ENABLED", True)


def test_search_passes_only_the_filters_given(monkeypatch, on):
    log = install(monkeypatch, {"coach_search": {"coaches": []}})
    r = client.get("/v1/academy/coaches?language=en&max_price=800000&tz=Africa/Lagos&part=morning&trial=true")
    assert r.status_code == 200 and r.json() == {"coaches": []}
    kind, _, name, params = log[-1]
    assert name == "coach_search"
    assert params["p_filters"] == {"language": "en", "max_price": 800000, "tz": "Africa/Lagos", "part": "morning",
                                   "trial": True, "limit": 20, "offset": 0}


def test_search_rejects_unknown_parts_of_day(monkeypatch, on):
    install(monkeypatch, {})
    assert client.get("/v1/academy/coaches?part=midnight").status_code == 422


def test_storefront_404s_for_an_unlisted_coach(monkeypatch, on):
    install(monkeypatch, {"academy_coach_page": None})
    r = client.get("/v1/academy/coaches/nobody")
    assert r.status_code == 404 and r.json()["code"] == "not_found"


def test_invite_codes_are_checked_before_the_database(monkeypatch, on):
    log = install(monkeypatch, {"academy_invite": {"username": "ada"}})
    assert client.get("/v1/academy/invite/AB12CD34").json() == {"username": "ada"}
    n = len(log)
    assert client.get("/v1/academy/invite/not-a-code").status_code == 404
    assert len(log) == n


def test_no_application_yet_is_not_coach(monkeypatch, on):
    install(monkeypatch, {"academy_coach": None})
    r = client.get("/v1/academy/coach", headers=AUTH)
    assert r.status_code == 404 and r.json()["code"] == "not_coach"


def test_update_sends_only_what_was_set_and_can_clear_the_trial(monkeypatch, on):
    log = install(monkeypatch, {"academy_coach_update": {"status": "draft"}})
    r = client.patch("/v1/academy/coach", headers=AUTH, json={"price_minor": 800000, "trial_price_minor": None})
    assert r.status_code == 200
    assert log[-1] == ("rpc", "user-jwt", "academy_coach_update",
                       {"p": {"price_minor": 800000, "trial_price_minor": None}})


def test_update_refuses_fields_a_coach_cant_set(monkeypatch, on):
    install(monkeypatch, {})
    assert client.patch("/v1/academy/coach", headers=AUTH, json={"badge": "verified"}).status_code == 422
    assert client.patch("/v1/academy/coach", headers=AUTH, json={"lesson_minutes": [20]}).status_code == 422
    r = client.patch("/v1/academy/coach", headers=AUTH, json={})
    assert r.status_code == 400 and r.json()["code"] == "nothing_to_change"


def test_availability_is_sent_as_a_list(monkeypatch, on):
    log = install(monkeypatch, {"academy_coach_set_availability": {"availability": []}})
    week = [{"weekday": 1, "start_min": 540, "end_min": 720}]
    assert client.put("/v1/academy/coach/availability", headers=AUTH, json=week).status_code == 200
    assert log[-1][3] == {"p_slots": week}
    bad = [{"weekday": 7, "start_min": 540, "end_min": 720}]
    assert client.put("/v1/academy/coach/availability", headers=AUTH, json=bad).status_code == 422


def test_time_off_add_and_remove(monkeypatch, on):
    log = install(monkeypatch, {"academy_coach_time_off": {"time_off": []}})
    span = {"from": "2027-01-10T00:00:00+01:00", "to": "2027-01-12T00:00:00+01:00"}
    assert client.post("/v1/academy/coach/time-off", headers=AUTH, json=span).status_code == 200
    assert log[-1][3] == {"p_from": span["from"], "p_to": span["to"], "p_on": True}
    assert client.delete("/v1/academy/coach/time-off", headers=AUTH, params=span).status_code == 200
    assert log[-1][3]["p_on"] is False


def test_submit_takes_paths_and_an_https_link_only(monkeypatch, on):
    log = install(monkeypatch, {"academy_coach_submit": {"status": "submitted"}})
    body = {"id_path": "u1/id/passport.jpg", "sample_url": "https://youtu.be/abc"}
    assert client.post("/v1/academy/coach/submit", headers=AUTH, json=body).status_code == 200
    assert log[-1][3] == {"p_id_path": "u1/id/passport.jpg", "p_sample_path": None,
                          "p_sample_url": "https://youtu.be/abc"}
    r = client.post("/v1/academy/coach/submit", headers=AUTH, json={"sample_url": "javascript:alert(1)"})
    assert r.status_code == 422


def test_reviewer_routes_run_as_the_reviewer(monkeypatch, on):
    log = install(monkeypatch, {"academy_coach_queue": [], "academy_review_coach": {"status": "sample_review"},
                                "academy_list_coach": {"status": "listed"},
                                "academy_coach_set_status": {"status": "paused"}})
    assert client.get("/v1/academy/admin/coaches?status=sample_review", headers=AUTH).json() == []
    assert log[-1][1:] == ("user-jwt", "academy_coach_queue", {"p_status": "sample_review"})
    client.post("/v1/academy/admin/coaches/c1/review", headers=AUTH, json={"id_ok": True})
    assert log[-1][3] == {"p_coach": "c1", "p_id_ok": True, "p_sample_ok": None, "p_note": None}
    client.post("/v1/academy/admin/coaches/c1/list", headers=AUTH)
    assert log[-1][2:] == ("academy_list_coach", {"p_coach": "c1"})
    r = client.post("/v1/academy/admin/coaches/c1/status", headers=AUTH, json={"status": "removed"})
    assert r.status_code == 422          # a note is required
    client.post("/v1/academy/admin/coaches/c1/status", headers=AUTH, json={"status": "paused", "note": "3 cancels"})
    assert log[-1][3] == {"p_coach": "c1", "p_status": "paused", "p_note": "3 cancels"}


def test_coach_routes_are_off_with_the_academy(monkeypatch):
    install(monkeypatch, {})
    r = client.get("/v1/academy/coaches")
    assert r.status_code == 503 and r.json()["code"] == "academy_off"
