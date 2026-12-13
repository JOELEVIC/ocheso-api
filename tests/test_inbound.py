"""
Inbound mail (core/inbound.py, routers/inbound.py). Resend is faked: these
prove the signature check, what is forwarded where, and what is never sent.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

import inbound
from main import app

client = TestClient(app)
SECRET = "whsec_" + base64.b64encode(b"test-signing-secret-32-bytes-long").decode()
DEST = "founder@example.com"
EID = "4ef9a417-02e9-4d39-ad75-9611e0fcc33c"


@pytest.fixture
def on(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "RESEND_INBOUND_KEY", "re_full_test")
    monkeypatch.setattr(settings, "RESEND_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(settings, "INBOUND_FORWARDS", f"Admin@Ocheso.com={DEST}")


def sign(raw: bytes, msg_id="msg_1", ts=None, secret=SECRET):
    ts = int(time.time()) if ts is None else ts
    key = base64.b64decode(secret.removeprefix("whsec_"))
    sig = base64.b64encode(hmac.new(key, f"{msg_id}.{ts}.".encode() + raw, hashlib.sha256).digest()).decode()
    return {"svix-id": msg_id, "svix-timestamp": str(ts), "svix-signature": f"v1,{sig}"}


def deliver(event: dict, **kw):
    raw = json.dumps(event).encode()
    return client.post("/v1/inbound/resend", content=raw, headers={**sign(raw, **kw), "content-type": "application/json"})


def received(**over):
    e = {"object": "email", "id": EID, "from": "Ada Lovelace <ada@example.org>", "to": ["admin@ocheso.com"],
         "cc": [], "bcc": [], "reply_to": [], "subject": "Coaching question", "html": "<p>Hi</p>",
         "text": "Hi", "headers": {}, "attachments": []}
    e.update(over)
    return e


def fake_resend(monkeypatch, email=None, send=(200, {"id": "sent-1"}), attachments=None, get_status=200):
    log: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        log.append((request.method, request.url.path, request.content, dict(request.headers)))
        if request.method == "GET" and request.url.path == f"/emails/receiving/{EID}":
            if email is None:
                return httpx.Response(404, json={"message": "not found"})
            return httpx.Response(get_status, json=email)
        if request.method == "GET" and request.url.path == f"/emails/receiving/{EID}/attachments":
            return httpx.Response(200, json={"object": "list", "data": attachments or []})
        if request.method == "POST" and request.url.path == "/emails":
            return httpx.Response(send[0], json=send[1])
        return httpx.Response(404, json={})

    monkeypatch.setattr(inbound, "TRANSPORT", httpx.MockTransport(handler))
    return log


def sends(log):
    return [json.loads(c) | {"_headers": h} for m, p, c, h in log if m == "POST" and p == "/emails"]


EVENT = {"type": "email.received", "data": {"email_id": EID}}


def test_off_until_configured(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "RESEND_INBOUND_KEY", "")
    r = deliver(EVENT)
    assert r.status_code == 503 and r.json()["code"] == "inbound_off"


def test_bad_or_stale_signatures_are_refused(monkeypatch, on):
    log = fake_resend(monkeypatch, received())
    raw = json.dumps(EVENT).encode()
    bad = sign(raw) | {"svix-signature": "v1,AAAA"}
    assert client.post("/v1/inbound/resend", content=raw, headers=bad).status_code == 401
    assert deliver(EVENT, ts=int(time.time()) - 3600).status_code == 401
    other = "whsec_" + base64.b64encode(b"another-secret").decode()
    assert deliver(EVENT, secret=other).status_code == 401
    assert log == []


def test_forwards_to_the_listed_mailbox(monkeypatch, on):
    log = fake_resend(monkeypatch, received())
    r = deliver(EVENT)
    assert r.status_code == 200 and r.json()["forwarded"] == ["admin@ocheso.com"]
    [s] = sends(log)
    assert s["to"] == [DEST]
    assert s["from"] == '"Ada Lovelace via Ocheso" <admin@ocheso.com>'
    assert s["reply_to"] == ["ada@example.org"]
    assert s["subject"] == "Coaching question" and s["html"] == "<p>Hi</p>" and s["text"] == "Hi"
    assert s["headers"] == {"X-Ocheso-Forwarded": EID}
    assert s["_headers"]["idempotency-key"].startswith("ocheso-fwd-")
    assert s["_headers"]["authorization"] == "Bearer re_full_test"


def test_the_same_email_always_has_the_same_key(monkeypatch, on):
    log = fake_resend(monkeypatch, received())
    deliver(EVENT)
    deliver(EVENT, msg_id="msg_2")
    a, b = sends(log)
    assert a["_headers"]["idempotency-key"] == b["_headers"]["idempotency-key"]


def test_reply_to_prefers_the_senders_own(monkeypatch, on):
    log = fake_resend(monkeypatch, received(reply_to=["Desk <desk@example.org>"]))
    deliver(EVENT)
    assert sends(log)[0]["reply_to"] == ["desk@example.org"]


def test_attachments_go_by_resends_links(monkeypatch, on):
    log = fake_resend(monkeypatch, received(attachments=[{"id": "a1"}]),
                      attachments=[{"id": "a1", "filename": "cv.pdf", "download_url": "https://files.resend/x"}])
    deliver(EVENT)
    assert sends(log)[0]["attachments"] == [{"filename": "cv.pdf", "path": "https://files.resend/x"}]


def test_other_addresses_and_events_are_left_alone(monkeypatch, on):
    log = fake_resend(monkeypatch, received(to=["hello@ocheso.com"]))
    r = deliver(EVENT)
    assert r.status_code == 200 and r.json()["forwarded"] == []
    r = deliver({"type": "email.sent", "data": {"email_id": EID}})
    assert r.status_code == 200 and r.json()["ignored"] == "email.sent"
    assert sends(log) == []


def test_a_forwarded_copy_is_never_forwarded_again(monkeypatch, on):
    log = fake_resend(monkeypatch, received(headers={"x-ocheso-forwarded": "earlier"}))
    assert deliver(EVENT).json()["skipped"] == "already a forwarded copy"
    assert sends(log) == []


def test_an_unknown_email_is_not_invented(monkeypatch, on):
    log = fake_resend(monkeypatch, None)
    assert deliver(EVENT).json()["skipped"] == "unknown email"
    assert sends(log) == []


def test_resend_down_means_retry(monkeypatch, on):
    fake_resend(monkeypatch, received(), get_status=500)
    assert deliver(EVENT).status_code == 503
    fake_resend(monkeypatch, received(), send=(502, {}))
    assert deliver(EVENT).status_code == 503


def test_a_refused_copy_is_not_retried_forever(monkeypatch, on):
    log = fake_resend(monkeypatch, received(), send=(422, {"message": "bad"}))
    r = deliver(EVENT)
    assert r.status_code == 200 and r.json()["forwarded"] == []
    assert len(sends(log)) == 1


def test_health_reports_inbound(monkeypatch, on):
    assert client.get("/health").json()["inbound"] == "on"
