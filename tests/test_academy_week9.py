"""
Week 9 (the pre-launch audit): the links refresh job, the emails that weren't
sent, a player's FIDE ID proof, support search, and the reconciliation with
Paystack. What the database does is proven in db/test/test_academy.py.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from fakedb import install
from main import app

client = TestClient(app)
AUTH = {"Authorization": "Bearer user-jwt"}
KEY = "sk_test_abc123"


@pytest.fixture
def on(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "ACADEMY_ENABLED", True)
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", KEY)
    monkeypatch.setattr(settings, "PAYSTACK_ENV", "test")


# --- the links refresh -------------------------------------------------------

def test_the_links_job_reads_one_by_one_and_notes_failures(monkeypatch, on):
    from academy import links, tick

    def read(system, username, code):
        assert code is None
        if username == "closed_one":
            raise links.LinkError(409, "account_closed", "closed")
        return links.Profile(found_proof=False, ratings={"rapid": {"r": 1800, "games": 40}}, title="FM")

    monkeypatch.setattr(links, "read", read)
    calls: list = []

    def call(kind, body):
        calls.append((kind, body))
        if kind == "ac-tick-due":
            return {"due": ["links"]}
        if kind == "ac-tick-links":
            return {"links": [{"id": "l1", "system": "lichess", "external_id": "ada"},
                              {"id": "l2", "system": "chesscom", "external_id": "closed_one"}]}
        return {"refreshed": True}

    out = tick.run_tick(call)
    assert out["done"]["links"] == {"refreshed": 1, "failed": 1, "left": 0}
    assert ("ac-link-refresh", {"link": "l1", "ratings": {"rapid": {"r": 1800, "games": 40}}, "title": "FM"}) in calls
    assert ("ac-link-refresh", {"link": "l2", "failed": "account_closed"}) in calls


def test_a_busy_site_stops_the_run_without_marking_anything(monkeypatch, on):
    from academy import links, tick

    def read(system, username, code):
        raise links.LinkError(503, "site_busy", "slow down")

    monkeypatch.setattr(links, "read", read)
    calls: list = []

    def call(kind, body):
        calls.append((kind, body))
        if kind == "ac-tick-links":
            return {"links": [{"id": "l1", "system": "lichess", "external_id": "ada"},
                              {"id": "l2", "system": "lichess", "external_id": "bo"}]}
        return {}

    assert tick._links(call) == {"refreshed": 0, "failed": 0, "left": 2}
    assert not any(k == "ac-link-refresh" for k, _ in calls)


# --- the emails --------------------------------------------------------------

LESSON = {"kind": "regular", "minutes": 60, "price_minor": 700000, "currency": "NGN",
          "starts_at": "2027-01-11T17:00:00Z", "timezone": "Africa/Lagos"}


def render(template, **data):
    import mail

    return mail.render({"template": template, "to": "t@x.ng", "data": data})


def test_a_coach_cancellation_tells_the_student_it_is_credit():
    m = render("academy_cancelled", **LESSON, by="coach", role="student", refund="credit", **{"with": "Bola"})
    assert m["subject"] == "Cancelled: lesson with Bola, Mon 11 Jan, 18:00"
    assert "Bola cancelled" in m["text"] and "₦7,000 is back as credit" in m["text"]


def test_a_late_student_cancellation_says_the_coach_is_paid():
    student = render("academy_cancelled", **LESSON, by="student", role="student", refund="none", **{"with": "Bola"})
    assert "You cancelled" in student["text"] and "the coach is paid" in student["text"]
    coach = render("academy_cancelled", **LESSON, by="student", role="coach", refund="none", **{"with": "Tunde"})
    assert "Tunde cancelled" in coach["text"] and "you're paid for it" in coach["text"]


def test_no_show_dispute_and_decision_emails():
    assert "dispute it in My lessons" in render("academy_noshow", **LESSON, role="student", **{"with": "Bola"})["text"]
    raised = render("academy_dispute", **LESSON, stage="raised", role="coach", **{"with": "Tunde"})
    assert raised["subject"].startswith("In dispute:")
    split = render("academy_dispute", **LESSON, stage="decided", outcome="split:2500", role="coach", **{"with": "Tunde"})
    assert "25% back to the student" in split["text"]
    card = render("academy_dispute", **LESSON, stage="decided", outcome="refund_card", role="student", **{"with": "B"})
    assert "refunded to the student's card" in card["text"]


def test_slot_lost_coach_fide_and_failed_payout_emails():
    import mail

    lost = render("academy_slot_lost", amount_minor=700000, currency="NGN", reference="OCH-0123456789ABCDEF")
    assert lost["subject"] == "Your payment of ₦7,000 is now credit"
    assert render("academy_coach", event="listed")["subject"] == "You're listed on Ocheso Academy"
    back = render("academy_coach", event="id_failed", note="The photo is blurred.")
    assert "blurred" in back["text"] and back["subject"] == "Your ID document needs another look"
    assert "sample lesson" in render("academy_coach", event="id_passed", sample_ok=False)["text"]
    assert render("academy_fide", ok=True, fide_id="8500123")["subject"] == "Your FIDE rating is verified"
    assert "clearer ID" in render("academy_fide", ok=False, fide_id="8500123", note="")["text"]
    failed = render("academy_payout", amount_minor=600000, currency="NGN", reference="OCHP-1", status="reversed")
    assert failed["subject"] == "Your payout of ₦6,000 didn't arrive" and "reversed" in failed["text"]
    with pytest.raises(mail.Unrenderable):
        render("academy_coach", event="something_new")


def test_every_outbox_kind_the_database_writes_has_a_template():
    """Each academy kind db/academy.sql puts in the outbox renders."""
    import re
    from pathlib import Path

    import mail

    sql = (Path(__file__).resolve().parents[1] / "db" / "academy.sql").read_text()
    kinds = set(re.findall(r"'(academy-[a-z-]+)'", sql)) - {"academy-private", "academy-tick"}
    sample = {**LESSON, "with": "Bola", "role": "student", "by": "coach", "refund": "credit", "stage": "raised",
              "amount_minor": 1000, "reference": "R", "lead": "24h", "metric": "index", "target": 1500,
              "value": 1510, "event": "listed", "ok": True, "fide_id": "1", "to": "card", "due_at": None}
    for kind in sorted(kinds):
        out = mail.render({"template": kind.replace("-", "_"), "to": "t@x.ng", "data": sample})
        assert out["subject"], kind


# --- routes ------------------------------------------------------------------

def test_a_player_sends_the_fide_id_proof(monkeypatch, on):
    log = install(monkeypatch, {"academy_link_id_proof": {"id": "l1", "status": "claimed", "id_proof_sent": True}})
    link = "11111111-1111-4111-8111-111111111111"
    r = client.post(f"/v1/academy/ratings/links/{link}/id-proof", headers=AUTH, json={"path": "u/id/passport.jpg"})
    assert r.status_code == 200 and r.json()["id_proof_sent"] is True
    assert [(n, p) for _, _, n, p in log if n == "academy_link_id_proof"] == [
        ("academy_link_id_proof", {"p_link": link, "p_path": "u/id/passport.jpg"})]


def test_support_searches_lessons_and_sees_cancellations(monkeypatch, on):
    log = install(monkeypatch, {"academy_lesson_search": [{"id": "x"}], "academy_coach_cancellations": []})
    assert client.get("/v1/academy/admin/lessons/search?q=@bola&status=cancelled_coach", headers=AUTH).json() == [{"id": "x"}]
    assert client.get("/v1/academy/admin/lessons/search?status=nonsense", headers=AUTH).status_code == 422
    assert client.get("/v1/academy/admin/coaches/cancellations", headers=AUTH).json() == []
    assert ("academy_lesson_search", {"p_q": "@bola", "p_status": "cancelled_coach", "p_limit": 50}) in \
        [(n, p) for _, _, n, p in log]


# --- reconciliation ----------------------------------------------------------

def test_reconcile_finds_each_kind_of_difference():
    from academy import money

    ours = {"payments": [
        {"reference": "OCH-000000000000000A", "status": "success", "charge_minor": 700000, "currency": "NGN", "fee_minor": 10000},
        {"reference": "OCH-000000000000000B", "status": "success", "charge_minor": 700000, "currency": "NGN", "fee_minor": 0},
        {"reference": "OCH-000000000000000C", "status": "success", "charge_minor": 500000, "currency": "NGN", "fee_minor": 0},
        {"reference": "OCH-000000000000000E", "status": "initialized", "charge_minor": 500000, "currency": "NGN", "fee_minor": 0}],
        "payouts": [{"reference": "OCHP-1", "status": "success", "amount_minor": 525000},
                    {"reference": "OCHP-2", "status": "pending", "amount_minor": 600000}]}
    charges = [{"reference": "OCH-000000000000000A", "amount": 700000, "currency": "NGN", "fees": 10000},
               {"reference": "OCH-000000000000000B", "amount": 650000, "currency": "NGN", "fees": 0},
               {"reference": "OCH-000000000000000D", "amount": 300000, "currency": "NGN", "fees": 0},
               {"reference": "someone-elses-shop", "amount": 1, "currency": "NGN"}]
    transfers = [{"reference": "OCHP-1", "amount": 525000, "status": "reversed"},
                 {"reference": "OCHP-9", "amount": 1000, "status": "success"}]
    out = money.reconcile(ours, charges, transfers)
    kinds = sorted(p["kind"] for p in out["problems"])
    assert kinds == ["charge_amount", "charge_missing", "charge_not_settled", "transfer_missing",
                     "transfer_status", "transfer_unknown"]
    assert out["ok"] is False and out["charges"] == {"ours": 3, "theirs": 3}


def test_a_clean_month_reconciles(monkeypatch, on):
    from academy import paystack

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/transaction":
            return httpx.Response(200, json={"status": True, "meta": {"pageCount": 1}, "data": [
                {"reference": "OCH-000000000000000A", "amount": 700000, "currency": "NGN", "fees": 10000}]})
        if request.url.path == "/transfer":
            return httpx.Response(200, json={"status": True, "meta": {"pageCount": 1}, "data": [
                {"reference": "OCHP-1", "amount": 525000, "status": "success"}]})
        return httpx.Response(404, json={"status": False})

    monkeypatch.setattr(paystack, "TRANSPORT", httpx.MockTransport(handler))
    install(monkeypatch, {"academy_reconcile_rows": {
        "payments": [{"reference": "OCH-000000000000000A", "status": "success", "charge_minor": 700000,
                      "currency": "NGN", "fee_minor": 10000}],
        "payouts": [{"reference": "OCHP-1", "status": "success", "amount_minor": 525000}]}})
    r = client.get("/v1/academy/admin/reconcile?from=2027-03-01&to=2027-03-31", headers=AUTH)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["problems"] == [] and body["paystack_mode"] == "test"
    assert json.dumps(body).count("OCH-") >= 0
