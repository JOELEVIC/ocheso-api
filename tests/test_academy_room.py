"""
Week 6: the lesson room, homework, chat, reviews, goals, content and events
over HTTP. The routes only name RPCs; what each RPC allows is proven in
db/test/test_academy.py. Here: the right RPC, the right arguments, and that
bad input stops at the door.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fakedb import install
from main import app

client = TestClient(app)
AUTH = {"Authorization": "Bearer user-jwt"}
LESSON = "6b1d1f3e-1111-4222-8333-444455556666"
START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"


@pytest.fixture
def on(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "ACADEMY_ENABLED", True)


def rpcs(log):
    return [(name, params) for _, _, name, params in log]


def test_the_board_goes_to_the_rpc(monkeypatch, on):
    log = install(monkeypatch, {"academy_board_set": {"rev": 2}})
    r = client.put(f"/v1/academy/lessons/{LESSON}/board", headers=AUTH,
                   json={"fen": START, "pgn": "", "orientation": "black"})
    assert r.json() == {"rev": 2}
    assert rpcs(log) == [("academy_board_set", {"p_lesson": LESSON, "p_fen": START, "p_pgn": "",
                                                "p_orientation": "black", "p_start_fen": None})]


@pytest.mark.parametrize("body", [{"fen": "not a fen"}, {"fen": START, "orientation": "red"},
                                  {"fen": START, "extra": 1}, {"fen": START, "pgn": "x" * 6001}])
def test_a_bad_board_never_reaches_the_database(monkeypatch, on, body):
    log = install(monkeypatch, {})
    assert client.put(f"/v1/academy/lessons/{LESSON}/board", headers=AUTH, json=body).status_code == 422
    assert log == []


def test_the_room_needs_a_session(monkeypatch, on):
    install(monkeypatch, {})
    assert client.get(f"/v1/academy/lessons/{LESSON}/live").status_code == 401


@pytest.mark.parametrize("rating", [0, 6])
def test_reviews_are_one_to_five(monkeypatch, on, rating):
    log = install(monkeypatch, {})
    assert client.post(f"/v1/academy/lessons/{LESSON}/review", headers=AUTH, json={"rating": rating}).status_code == 422
    assert log == []


def test_homework_and_its_due_date(monkeypatch, on):
    log = install(monkeypatch, {"academy_homework_set": {"id": "h1"}})
    client.post("/v1/academy/homework", headers=AUTH, json={
        "lesson_id": LESSON, "kind": "play_rated", "payload": {"pool": "rapid", "games": 3},
        "due_at": "2027-01-20T18:00:00Z"})
    (name, params), = rpcs(log)
    assert name == "academy_homework_set" and params["p_kind"] == "play_rated"
    assert params["p_due"].startswith("2027-01-20T18:00:00") and params["p_payload"] == {"pool": "rapid", "games": 3}
    assert client.post("/v1/academy/homework", headers=AUTH, json={
        "lesson_id": LESSON, "kind": "essay", "payload": {}}).status_code == 422


def test_chat_routes(monkeypatch, on):
    log = install(monkeypatch, {"academy_messages": {"messages": []}, "academy_message_send": {"id": 1}})
    other = "c0ac0000-0000-4000-8000-000000000001"
    client.get(f"/v1/academy/messages/{other}?before=40", headers=AUTH)
    client.post(f"/v1/academy/messages/{other}", headers=AUTH, json={"body": "Hello coach"})
    assert rpcs(log) == [("academy_messages", {"p_other": other, "p_before": 40}),
                         ("academy_message_send", {"p_other": other, "p_body": "Hello coach"})]
    assert client.post(f"/v1/academy/messages/{other}", headers=AUTH, json={"body": ""}).status_code == 422


def test_goals(monkeypatch, on):
    log = install(monkeypatch, {"academy_goal_set": {"id": "g1"}})
    client.post("/v1/academy/goals", headers=AUTH,
                json={"metric": "ocheso_rating", "target": 1600, "deadline": "2027-06-30", "pool": "rapid"})
    assert rpcs(log) == [("academy_goal_set", {"p_metric": "ocheso_rating", "p_target": 1600,
                                               "p_deadline": "2027-06-30", "p_pool": "rapid"})]
    assert client.post("/v1/academy/goals", headers=AUTH,
                       json={"metric": "elo", "deadline": "2027-06-30"}).status_code == 422


def test_content_is_public_and_404s_cleanly(monkeypatch, on):
    log = install(monkeypatch, {"academy_content": [{"slug": "get-your-fide-id"}], "academy_article": None})
    assert client.get("/v1/academy/content?kind=guide&country=NG").json() == [{"slug": "get-your-fide-id"}]
    r = client.get("/v1/academy/content/no-such-thing")
    assert r.status_code == 404 and r.json()["code"] == "not_found"
    assert rpcs(log)[0] == ("academy_content", {"p_kind": "guide", "p_country": "NG"})
    assert client.get("/v1/academy/content?kind=essay").status_code == 422


def test_editors_save_articles_and_events(monkeypatch, on):
    log = install(monkeypatch, {"academy_article_save": {"status": "draft"}, "academy_event_save": {"id": "e1"}})
    client.post("/v1/academy/admin/content", headers=AUTH, json={
        "kind": "guide", "slug": "first-rated-event", "title": "Play your first rated event", "summary": "What to expect.",
        "steps": [{"id": "find", "text": "Choose an event", "action": {"label": "See events", "href": "/academy/events"}}]})
    assert rpcs(log)[0][1]["p"]["slug"] == "first-rated-event" and "id" not in rpcs(log)[0][1]["p"]
    assert client.post("/v1/academy/admin/content", headers=AUTH, json={
        "kind": "guide", "slug": "Bad Slug", "title": "Title", "summary": "s"}).status_code == 422
    client.post("/v1/academy/admin/events", headers=AUTH, json={
        "name": "Lagos Open", "starts_on": "2027-03-06", "fide_rated": True, "registration_url": "https://x.ng/r"})
    assert rpcs(log)[1][1]["p"]["starts_on"] == "2027-03-06"
    assert client.post("/v1/academy/admin/events", headers=AUTH, json={
        "name": "Lagos Open", "starts_on": "2027-03-06", "url": "http://x.ng"}).status_code == 422


def test_goal_and_homework_emails():
    import mail

    goal = mail.render({"template": "academy_goal", "to": "t@x.ng", "data": {
        "metric": "ocheso_rating", "pool": "rapid", "target": 1520, "value": 1662, "baseline": 0, "days": 12}})
    assert goal["subject"] == "Goal reached: Ocheso rating rapid 1520"
    assert "you're at 1662 in 12 days." in goal["text"] and "up from" not in goal["text"]
    fide = mail.render({"template": "academy_goal", "to": "t@x.ng", "data": {"metric": "first_fide_rating", "target": 1}})
    assert fide["subject"] == "You have a FIDE rating"
    hw = mail.render({"template": "academy_homework", "to": "t@x.ng", "data": {
        "kind": "position", "with": "Bola Adeyemi", "due_at": "2027-01-20T18:00:00Z", "timezone": "Africa/Lagos"}})
    assert hw["subject"] == "Homework from Bola Adeyemi" and "a position to solve, due Wed 20 Jan, 19:00." in hw["text"]
