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
    monkeypatch.setattr(settings, "FAPSHI_API_USER", "")
    monkeypatch.setattr(settings, "PAYSTACK_ENV", "live" if mode == "live" else "test")
    monkeypatch.setattr(settings, "PAYSTACK_SECRET_KEY", {"off": "", "test": KEY, "live": KEY.replace("test", "live")}[mode])


def shop(on_sale=True, staff=False):
    return lambda p: {"country": p["p_country"] if p["p_country"] == "NG" else "*", "currency": "NGN",
                      "provider": "paystack" if p["p_country"] == "NG" else None,
                      "on_sale": on_sale and p["p_country"] == "NG", "staff": staff, "prices": []}


ORDER = {"reference": REF, "provider": "paystack", "charge_minor": 250000, "currency": "NGN", "bundle": "all", "payer_id": GRANT, "email": "a@example.com"}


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
    log = install(monkeypatch, {"train_payment": lambda p: {"reference": REF, "provider": "paystack", "status": "success" if paid["n"] else "initialized"},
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
    log = install(monkeypatch, {"train_admin_refund": {"refund_id": "r1", "provider": "paystack", "reference": REF, "amount_minor": 250000, "user_id": GRANT},
                                "train_admin_customer": {"id": GRANT}, "academy_call": {}, "train_admin": {"shops": [{"country": "NG", "provider": "paystack"}]}, "train_admin_shop": {"shops": []}})
    hits = fake_paystack(monkeypatch, {("POST", "/refund"): (200, {"status": True, "data": {"id": 77}})})
    assert client.post(f"/v1/train/admin/grants/{GRANT}/refund", headers=AUTH).json() == {"sent": True, "by_hand": False, "customer": {"id": GRANT}}
    assert hits[0][2] == {"transaction": REF, "amount": 250000}
    assert signed_calls(log, "ac-refund-started")[0]["provider_refund_id"] == "77"
    assert client.post("/v1/train/admin/shops/NG", headers=AUTH, json={"on": True}).status_code == 409
    assert client.post("/v1/train/admin/shops/NG", headers=AUTH, json={"on": False}).status_code == 200
    keys(monkeypatch, "live")
    assert client.post("/v1/train/admin/shops/NG", headers=AUTH, json={"on": True}).status_code == 200


# --- Fapshi (Cameroon) ---------------------------------------------------------------

CM = {**AUTH, "x-vercel-ip-country": "CM"}
CM_SHOP = {"country": "CM", "currency": "XAF", "provider": "fapshi", "on_sale": True, "staff": False, "prices": []}
CM_ORDER = {"reference": REF, "provider": "fapshi", "charge_minor": 200000, "currency": "XAF", "bundle": "all", "name": "Every room",
            "days": 30, "payer_id": GRANT, "email": None}


def fapshi_on(monkeypatch, routes: dict, env: str = "live"):
    import httpx

    from academy import fapshi
    from config import settings

    keys(monkeypatch, "off")
    for k, v in {"API_USER": "user-1", "API_KEY": "key-1", "WEBHOOK_SECRET": "whsec", "ENV": env}.items():
        monkeypatch.setattr(settings, f"FAPSHI_{k}", v)
    seen: list = []

    def handler(request):
        seen.append(request)
        answer = routes.get((request.method, request.url.path), (404, {"message": "no"}))
        return httpx.Response(answer[0], json=answer[1])

    monkeypatch.setattr(fapshi, "TRANSPORT", httpx.MockTransport(handler))
    return seen


def tx(status="SUCCESSFUL", **over):
    return {"transId": "abc123", "status": status, "amount": 2000, "revenue": 1940, "medium": "mobile money",
            "externalId": REF, "userId": REF, "dateInitiated": "2026-12-25", **over}


def test_a_fapshi_checkout_is_in_whole_francs(monkeypatch):
    hits = fapshi_on(monkeypatch, {("POST", "/initiate-pay"): (200, {"link": "https://checkout.fapshi.com/x", "transId": "abc123"})})
    install(monkeypatch, {"train_shop": CM_SHOP, "train_buy": CM_ORDER})
    assert client.get("/v1/train/shop", headers=CM).json()["can_buy"] is True
    r = client.post("/v1/train/buy", headers=CM, json={"bundle": "all", "days": 30})
    assert r.json() == {"reference": REF, "authorization_url": "https://checkout.fapshi.com/x"}
    assert hits[0].url.host == "live.fapshi.com" and hits[0].headers["apiuser"] == "user-1" and hits[0].headers["apikey"] == "key-1"
    import json
    body = json.loads(hits[0].content)
    assert body["amount"] == 2000 and body["externalId"] == body["userId"] == REF and "email" not in body
    assert body["redirectUrl"].endswith(f"/train/bundles?ref={REF}")


def test_the_sandbox_sells_only_to_staff(monkeypatch):
    fapshi_on(monkeypatch, {}, env="sandbox")
    install(monkeypatch, {"train_shop": CM_SHOP})
    assert client.get("/v1/train/shop", headers=CM).json()["can_buy"] is False
    install(monkeypatch, {"train_shop": {**CM_SHOP, "staff": True}})
    found = client.get("/v1/train/shop", headers=CM).json()
    assert found["can_buy"] is True and found["mode"] == "test"


def test_coming_back_from_fapshi_asks_fapshi(monkeypatch):
    fapshi_on(monkeypatch, {("GET", f"/transaction/{REF}"): (200, [tx("FAILED"), tx(), tx(externalId="OCH-0000000000000000", amount=9)])})
    log = install(monkeypatch, {"train_payment": {"reference": REF, "provider": "fapshi", "status": "failed"}, "academy_call": {"status": "settled"}})
    assert client.get(f"/v1/train/payments/{REF}", headers=AUTH).status_code == 200
    (settled,) = signed_calls(log, "ac-settle")
    v = settled["verified"]
    assert settled["provider"] == "fapshi" and (v["amount"], v["currency"], v["fees"], v["mode"]) == (200000, "XAF", 6000, "live")


@pytest.mark.parametrize("answer,kinds", [
    ((200, [tx("PENDING")]), []), ((200, [tx("CREATED")]), []), ((200, []), []), ((429, {"message": "slow"}), []),
    ((200, {"odd": 1}), []), ((200, [tx("FAILED")]), ["ac-payment-failed"]), ((200, [tx("EXPIRED")]), ["ac-payment-failed"]),
])
def test_only_a_successful_payment_opens_anything(monkeypatch, answer, kinds):
    fapshi_on(monkeypatch, {("GET", f"/transaction/{REF}"): answer})
    log = install(monkeypatch, {"train_payment": {"reference": REF, "provider": "fapshi", "status": "initialized"}, "academy_call": {}})
    assert client.get(f"/v1/train/payments/{REF}", headers=AUTH).status_code == 200
    assert [c["kind"] for c in signed_calls(log)] == kinds


def test_the_fapshi_webhook_is_only_a_hint(monkeypatch):
    hits = fapshi_on(monkeypatch, {("GET", f"/transaction/{REF}"): (200, [tx("PENDING")])})
    log = install(monkeypatch, {"academy_call": {}})
    lie = tx()  # the body says paid; Fapshi says pending
    url = "/v1/train/fapshi/webhook"
    assert client.post(url, json=lie).status_code == 401 and client.post(url, json=lie, headers={"x-wh-secret": "no"}).status_code == 401
    assert not hits
    assert client.post(url, json=lie, headers={"x-wh-secret": "whsec"}).json() == {"ok": True}
    assert len(hits) == 1 and signed_calls(log) == []
    assert client.post(url, json={"externalId": "../balance"}, headers={"x-wh-secret": "whsec"}).status_code == 200 and len(hits) == 1
    from config import settings
    monkeypatch.setattr(settings, "FAPSHI_WEBHOOK_SECRET", "")
    assert client.post(url, json=lie, headers={"x-wh-secret": ""}).status_code == 401


def test_a_mobile_money_refund_is_sent_by_hand(monkeypatch):
    hits = fapshi_on(monkeypatch, {})
    log = install(monkeypatch, {"train_admin_refund": {"refund_id": "r1", "provider": "fapshi", "reference": REF, "amount_minor": 200000, "user_id": GRANT},
                                "train_admin_customer": {"id": GRANT}, "train_admin_refund_sent": {"id": GRANT}})
    r = client.post(f"/v1/train/admin/grants/{GRANT}/refund", headers=AUTH).json()
    assert r == {"sent": False, "by_hand": True, "customer": {"id": GRANT}} and not hits and signed_calls(log) == []
    assert client.post(f"/v1/train/admin/grants/{GRANT}/refund-sent", headers=AUTH).json() == {"id": GRANT}


def test_prices_from_the_console(monkeypatch):
    fapshi_on(monkeypatch, {}, env="sandbox")
    log = install(monkeypatch, {"train_admin_pricing": {"shops": [{"country": "CM", "provider": "fapshi"}]}, "train_admin_shop": {"shops": []},
                                "train_admin": {"shops": [{"country": "CM", "provider": "fapshi"}]}})
    price = {"bundle": "all", "days": 30, "amount_minor": 150000}
    r = client.post("/v1/train/admin/shops/CM", headers=AUTH, json={"prices": [price], "default": True})
    assert r.json()["modes"] == {"paystack": "off", "fapshi": "test"}
    assert log[-1][3] == {"p_country": "CM", "p_prices": [price], "p_shown": None, "p_default": True}
    assert client.post("/v1/train/admin/shops/CM", headers=AUTH, json={"on": True}).status_code == 409
    for bad in ({"prices": []}, {"prices": [{**price, "amount_minor": 0}]}, {"default": False}):
        assert client.post("/v1/train/admin/shops/CM", headers=AUTH, json=bad).status_code == 422


def test_the_tick_asks_fapshi_too(monkeypatch):
    from academy import tick

    fapshi_on(monkeypatch, {("GET", f"/transaction/{REF}"): (200, [tx()])})
    calls: list = []

    def call(kind, body):
        calls.append(kind)
        return {"ac-tick-due": {"due": ["pending"]}, "ac-tick-pending": {"verify": ["OCH-1111111111111111"], "fapshi": [REF]}}.get(kind, {"ok": 1})

    assert tick.run_tick(call, only=tick.MONEY_JOBS)["done"]["pending"] == {"abandoned": 0, "checked": 1, "settled": 1}
    assert calls.count("ac-settle") == 1


# --- Fapshi payment links --------------------------------------------------------------

LINK_ID = "91816194"
CODE = "OCHESO KTMPRW"


def link_page(fixed=1000, payments=(), link=LINK_ID, key="donationDetails"):
    """A link's page as pay.fapshi.com serves it: the data split over two script chunks."""
    import json

    data = "5:" + json.dumps(["$", "$L1f", None, {key: {
        "donationId": link, "type": "Payment link", "minAmt": 500, **({"fixAmt": fixed} if fixed else {}), "organisation": "Ocheso </script> é",
        "donationList": [{"amount": a, "received": g, "payerName": n, "dateInitiated": t, "dateConfirmed": t if g else None}
                         for n, a, g, t in payments]}}]) + "\n"
    chunks = [data[:90], data[90:]]
    return "<html><script>self.__next_f.push([0])</script>" + "".join(
        "<script>self.__next_f.push(" + json.dumps([1, c]).replace("</", "<\\/") + ")</script>" for c in chunks) + "</html>"


def links_on(monkeypatch, html, status=200):
    import httpx

    from academy import paylinks

    seen: list = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(status, text=html)

    monkeypatch.setattr(paylinks, "TRANSPORT", httpx.MockTransport(handler))
    return seen


def test_reading_a_links_page():
    from academy import paylinks

    page = paylinks.parse(link_page(payments=[(CODE, 1000, 970, "12/26/2026, 10:08:46 PM"), ("Not yet", 1000, 0, "12/26/2026, 10:09:00 PM")]), LINK_ID)
    assert page.fixed_minor == 100000 and page.title == "Ocheso </script> é"
    assert page.payments == [{"name": CODE, "amount_minor": 100000, "received_minor": 97000, "at": "12/26/2026, 10:08:46 PM"}]
    assert paylinks.parse(link_page(fixed=None), LINK_ID).fixed_minor is None
    for bad in ("", "<html></html>", link_page(link="11111111"), link_page(key="linkDetails"), link_page(payments=[(CODE, "1000", 970, "x")])):
        with pytest.raises(ValueError):
            paylinks.parse(bad, LINK_ID)


def test_only_fapshis_links_are_taken():
    from academy import paylinks

    for good in (f"https://pay.fapshi.com/{LINK_ID}", f" pay.fapshi.com/{LINK_ID}/ ", f"http://pay.fapshi.com/en/{LINK_ID}?x=1"):
        assert paylinks.link_id(good) == LINK_ID
    for bad in (LINK_ID, f"https://pay.fapshi.com.evil.com/{LINK_ID}", f"https://evil.com/pay.fapshi.com/{LINK_ID}",
                f"https://pay.fapshi.com@evil.com/{LINK_ID}", "https://pay.fapshi.com/../x", "https://checkout.fapshi.com/link/12345678"):
        with pytest.raises(paylinks.ProviderError):
            paylinks.link_id(bad)


def test_buying_by_link_goes_to_our_own_page_without_any_key(monkeypatch):
    fapshi_on(monkeypatch, {})
    keys(monkeypatch, "off")
    install(monkeypatch, {"train_shop": {**CM_SHOP, "pay_by": "link"}, "train_buy": {"reference": REF, "provider": "fapshi_link"}})
    assert client.get("/v1/train/shop", headers=CM).json()["can_buy"] is True
    r = client.post("/v1/train/buy", headers=CM, json={"bundle": "all", "days": 30}).json()
    assert r["authorization_url"].endswith(f"/train/bundles?ref={REF}")
    install(monkeypatch, {"train_shop": {**CM_SHOP, "pay_by": "link", "on_sale": False}})
    assert client.get("/v1/train/shop", headers=CM).json()["can_buy"] is False


def test_waiting_on_a_link_reads_it(monkeypatch):
    hits = links_on(monkeypatch, link_page(payments=[(CODE, 1000, 970, "t")]))
    paid = {"n": False}

    def call(p):
        kind = __import__("json").loads(p["p_payload"])["kind"]
        if kind == "ac-paylink-due":
            return {"links": [LINK_ID]}
        paid["n"] = True
        return {"opened": [REF], "loose": 0}

    log = install(monkeypatch, {"academy_call": call, "train_payment": lambda p: {
        "reference": REF, "provider": "fapshi_link", "status": "success" if paid["n"] else "initialized",
        "link": None if paid["n"] else {"id": LINK_ID, "url": "x", "code": CODE}}})
    assert client.get(f"/v1/train/payments/{REF}", headers=AUTH).json()["status"] == "success"
    assert hits == [f"https://pay.fapshi.com/{LINK_ID}"]
    due, seen = signed_calls(log)
    assert due["link_id"] == LINK_ID and seen["payments"][0]["name"] == CODE
    # Paid: nothing left to read.
    assert client.get(f"/v1/train/payments/{REF}", headers=AUTH).status_code == 200 and len(hits) == 1


@pytest.mark.parametrize("html,status,problem", [("<html>new design</html>", 200, "link_unreadable"), ("", 500, "provider_refused")])
def test_a_page_that_cant_be_read_is_reported_and_opens_nothing(monkeypatch, html, status, problem):
    from academy import tick

    links_on(monkeypatch, html, status)
    calls: list = []

    def call(kind, body):
        calls.append((kind, body))
        return {"ac-tick-due": {"due": ["paylinks"]}, "ac-paylink-due": {"links": [LINK_ID]}}.get(kind, {})

    done = tick.run_tick(call, only=tick.MONEY_JOBS)["done"]["paylinks"]
    assert done == {"read": 0, "failed": 1, "opened": [], "loose": 0}
    assert calls[-1] == ("ac-paylink-seen", {"link_id": LINK_ID, "problem": problem})


def test_setting_a_link(monkeypatch):
    keys(monkeypatch, "off")
    hits = links_on(monkeypatch, link_page())
    con = {"can_change": True, "shops": [{"country": "CM", "provider": "fapshi", "pay_by": "link", "links": [{}]}]}
    log = install(monkeypatch, {"train_admin": con, "train_admin_pay_link": con, "academy_call": {}, "train_admin_pay_by": con, "train_admin_shop": con})
    url = "/v1/train/admin/shops/CM/link"
    good = {"amount_minor": 100000, "url": f"https://pay.fapshi.com/{LINK_ID}"}
    assert client.post(url, headers=AUTH, json=good).status_code == 200
    assert ("rpc", "user-jwt", "train_admin_pay_link", {"p_country": "CM", "p_amount": 100000, "p_link": LINK_ID}) in log
    assert signed_calls(log)[0]["kind"] == "ac-paylink-seen"
    saved = len(log)
    wrong = client.post(url, headers=AUTH, json={**good, "amount_minor": 200000})
    assert wrong.status_code == 409 and "1,000 FCFA" in wrong.json()["detail"]
    assert client.post(url, headers=AUTH, json={**good, "url": "https://evil.com/12345678"}).status_code == 400
    assert not any(c[2] == "train_admin_pay_link" for c in log[saved:]) and len(hits) == 2
    assert client.post(url, headers=AUTH, json={"amount_minor": 100000}).status_code == 200 and len(hits) == 2
    # Links need no key to go on sale, but they do need a link.
    assert client.post("/v1/train/admin/shops/CM", headers=AUTH, json={"pay_by": "link", "on": True}).status_code == 200
    con["shops"][0]["links"] = []
    assert client.post("/v1/train/admin/shops/CM", headers=AUTH, json={"on": True}).json()["code"] == "no_link"
    con["can_change"] = False
    assert client.post(url, headers=AUTH, json=good).status_code == 403 and len(hits) == 2


def test_fapshis_notice_without_our_reference_looks_at_the_links(monkeypatch):
    fapshi_on(monkeypatch, {})
    log = install(monkeypatch, {"academy_call": {"links": []}})
    assert client.post("/v1/train/fapshi/webhook", json={"transId": "x"}, headers={"x-wh-secret": "whsec"}).json() == {"ok": True}
    assert [c["kind"] for c in signed_calls(log)] == ["ac-paylink-due"]
