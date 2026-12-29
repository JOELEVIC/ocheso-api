"""
Train's rooms: levels opened by playing, and bundles that open the rest.

The database decides (db/train.sql): which levels are open to whom, what an
answer is worth, and who may switch a bundle on for a customer. These routes
only carry the question. Practice is never rated.

Not behind ACADEMY_ENABLED: Train is open while the academy isn't. The console
routes use the academy's staff roles, which exist whether it is open or not.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Annotated, Optional
from uuid import UUID

import httpx
from fastapi import APIRouter, Path, Query, Request
from fastapi.concurrency import run_in_threadpool
from postgrest import APIError

from academy import fapshi, money, paylinks, paystack
from config import settings
from db import CallerDb, Refusal, UserDb, academy_call
from schemas.train import BuyIn, CodeIn, FinishIn, GrantIn, NewCodeIn, PayLinkIn, PlaceIn, PlanIn, ReadIn, RecallIn, ShopIn

log = logging.getLogger("ocheso.train")

TRANSPORT: Optional[httpx.BaseTransport] = None   # tests put a MockTransport here

router = APIRouter(prefix="/v1/train", tags=["Train"])

Room = Annotated[str, Path(pattern=r"^[a-z]{3,16}$")]
Level = Annotated[int, Path(ge=1, le=40)]


@router.get("/home", summary="The rooms, your levels, today's plan, your bundles")
def home(db: CallerDb, day: Optional[date] = None):
    return db.rpc("train_home", {"p_day": day.isoformat() if day else None}).execute().data


@router.get("/mine", summary="Your bundles and what you paid, for your account page")
def mine(db: UserDb):
    return db.rpc("train_mine", {}).execute().data


@router.get("/rooms/{room}/{level}", summary="A level's positions, if it's open to you")
def level(room: Room, level: Level, db: CallerDb):
    return db.rpc("train_level", {"p_room": room, "p_level": level}).execute().data


@router.post("/rooms/{room}/{level}", summary="Finish a level: graded, and kept")
def finish(room: Room, level: Level, body: FinishIn, db: UserDb):
    return db.rpc("train_finish", {
        "p_room": room, "p_level": level, "p_answers": body.answers,
        "p_day": body.day.isoformat() if body.day else None,
    }).execute().data


@router.get("/recall", summary="The daily memory test: your best, and the last thirty days")
def recall(db: UserDb, day: Optional[date] = None):
    return db.rpc("train_recall", {"p_day": day.isoformat() if day else None}).execute().data


@router.post("/recall", summary="Keep today's memory test")
def keep_recall(body: RecallIn, db: UserDb):
    return db.rpc("train_recall", {"p_day": body.day.isoformat() if body.day else None, "p_pieces": body.pieces}).execute().data


# -----------------------------------------------------------------------------
# The plan from someone's own games (db/train_plan.sql). A device says what it
# has done and which revision it has seen, and gets what is newer: the same
# call saves and loads, and sending it again changes nothing.
# -----------------------------------------------------------------------------
@router.post("/plan", summary="Your plan and practice: save what's new here, get what's new elsewhere")
def plan(body: PlanIn, db: UserDb):
    # exclude_unset, so a course that was let go (null) differs from one not mentioned.
    push = body.push.model_dump(mode="json", exclude_unset=True) if body.push else {}
    return db.rpc("train_sync", {"p_book": str(body.plan) if body.plan else None, "p_since": body.since, "p_push": push}).execute().data


@router.delete("/plan", status_code=204, summary="Let the plan go, with its practice history")
def forget_plan(db: UserDb):
    db.rpc("train_forget", {}).execute()


def _must_play(source: str, username: str) -> None:
    """Refuses unless the site knows this player and has a game of theirs."""
    site = "Lichess" if source == "lichess" else "Chess.com"
    url = f"https://lichess.org/api/user/{username}" if source == "lichess" else f"https://api.chess.com/pub/player/{username.lower()}/games/archives"
    try:
        with httpx.Client(timeout=8.0, transport=TRANSPORT, headers={"User-Agent": "Ocheso Train (+https://www.ocheso.com/train)"}) as http:
            r = http.get(url)
        found = r.json() if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        r, found = None, {}
    if r is not None and r.status_code in (404, 410) or found.get("disabled"):
        raise Refusal(404, "We couldn't find that player. Check the spelling of the username. Nothing was replaced.", code="player_not_found")
    if r is None or r.status_code != 200:
        raise Refusal(503, f"We can't reach {site} right now, so nothing was replaced. Try again in a minute.", code="site_unreachable")
    if not (found.get("archives") if source == "chesscom" else (found.get("count") or {}).get("all")):
        raise Refusal(409, "That player has no games yet. Nothing was replaced.", code="no_games")


@router.get("/reads", summary="How far our server is with your games")
def reads(db: UserDb):
    return db.rpc("train_read", {}).execute().data


@router.post("/reads", summary="Read your newest games on our server (agents/reading.py)")
def start_read(body: ReadIn, db: UserDb):
    # Replacing deletes the games and practice they had, so a mistyped name
    # must be caught before that, not by the read that follows.
    if body.replace:
        _must_play(body.source, body.username)
    return db.rpc("train_read_start", {"p_source": body.source, "p_username": body.username, "p_want": body.count,
                                       "p_pace": body.pace, "p_replace": body.replace}).execute().data


@router.delete("/reads", summary="Stop reading; what is read stays")
def stop_read(db: UserDb):
    return db.rpc("train_read_stop", {}).execute().data


# -----------------------------------------------------------------------------
# Referral codes: staff write them, each account uses one once. The database
# answers {ok: false, says} for a code that won't do, instead of raising: a
# raise would undo the count of wrong guesses.
# -----------------------------------------------------------------------------
Code = Annotated[str, Path(min_length=1, max_length=60)]


def _code(answer: dict) -> dict:
    if not answer.pop("ok"):
        raise Refusal(404, answer["says"], code="code_refused")
    return answer


@router.get("/codes/{code}", summary="What a referral code gives")
def code(code: Code, db: CallerDb):
    return _code(db.rpc("train_code", {"p_code": code}).execute().data)


@router.post("/codes/{code}", summary="Use a referral code on this account, once")
def use_code(code: Code, db: UserDb):
    return _code(db.rpc("train_code_use", {"p_code": code}).execute().data)


# -----------------------------------------------------------------------------
# Buying a bundle. The database says which shop a country sees, its prices, who
# takes the money there (Paystack or Fapshi) and whether it is on sale.
# -----------------------------------------------------------------------------
def _modes() -> dict:
    return {"paystack": settings.paystack_mode, "fapshi": settings.fapshi_mode}


def _shop(db, request: Request, asked: Optional[str]) -> dict:
    """The shop where the visitor is, as Vercel's edge places them (it sets
    this header itself, over anything a client sends). Staff may ask for another."""
    here = (request.headers.get("x-vercel-ip-country") or "").upper() or None
    shop = db.rpc("train_shop", {"p_country": here}).execute().data
    if asked and asked != shop["country"] and shop["staff"]:
        shop = db.rpc("train_shop", {"p_country": asked, "p_exact": True}).execute().data
    # A test key takes pretend money, so with one only staff can buy.
    # A payment link needs no key, and always takes real money.
    mode = "live" if shop.get("pay_by") == "link" else _modes().get(shop["provider"], "off")
    return {**shop, "can_buy": mode != "off" and (shop["staff"] or (shop["on_sale"] and mode == "live")),
            **({"mode": mode} if shop["staff"] else {})}


@router.get("/shop", summary="What bundles cost where you are, and whether they can be bought")
def shop(request: Request, db: CallerDb, country: Annotated[Optional[str], Query(pattern=r"^([A-Z]{2}|\*)$")] = None):
    return _shop(db, request, country)


@router.post("/buy", summary="Start paying for a bundle: the payment provider's page")
def buy(body: BuyIn, request: Request, db: UserDb):
    where = _shop(db, request, body.country)
    if not where["can_buy"]:
        raise Refusal(409, "Bundles can't be bought here yet.", code="not_on_sale")
    order = db.rpc("train_buy", {"p_bundle": body.bundle, "p_days": body.days, "p_country": where["country"]}).execute().data
    back = f"{settings.SITE_URL}/train/bundles?ref={order['reference']}"
    if order["provider"] == "fapshi_link":
        # Our own page first: it holds the code to type at Fapshi, and waits.
        return {"reference": order["reference"], "authorization_url": back}
    try:
        if order["provider"] == "fapshi":
            url = fapshi.initialize(
                amount_minor=order["charge_minor"], currency=order["currency"], reference=order["reference"],
                callback_url=back, message=f"Ocheso: {order['name']}, {order['days']} days", email=order.get("email"))
        else:
            if not order.get("email"):
                raise Refusal(409, "Add an email address to your account to pay.", code="email_required")
            url = paystack.initialize(
                email=order["email"], amount_minor=order["charge_minor"], currency=order["currency"],
                reference=order["reference"], callback_url=back,
                metadata={"bundle": order["bundle"], "payer_id": order["payer_id"]})
    except paystack.PaystackError as e:
        raise Refusal(e.status, e.detail, code=e.code)
    return {"reference": order["reference"], "authorization_url": url}


@router.get("/payments/{reference}", summary="A bundle you paid for; asks the payment provider while it is open")
def payment(reference: str, db: UserDb):
    def look() -> dict:
        found = db.rpc("train_payment", {"p_reference": reference}).execute().data \
            if paystack.REFERENCE.match(reference) else None
        if not found:
            raise Refusal(404, "No such payment.", code="not_found")
        return found

    found = look()
    if found.get("link"):
        try:
            paylinks.look(only=found["link"]["id"])
        except APIError as e:
            log.error("payment link %s: %s", found["link"]["id"], e.message)
        return look()
    # `abandoned` too: someone who took over an hour may still have paid. And a
    # Fapshi page can be paid after a failed try.
    unsure = ("initialized", "abandoned", "failed") if found["provider"] == "fapshi" else ("initialized", "abandoned")
    if found["provider"] in money.PROVIDERS and found["status"] in unsure and money.PROVIDERS[found["provider"]].enabled():
        try:
            money.settle(reference, provider=found["provider"])
        except paystack.PaystackError as e:
            log.warning("verify %s: %s", reference, e.code)
        except APIError as e:
            log.error("settle %s refused: %s", reference, e.message)
        found = look()
    return found


@router.post("/fapshi/webhook", include_in_schema=False)
async def fapshi_webhook(request: Request):
    """Fapshi's one notice about a payment. It isn't signed, so past its fixed
    secret it is only a reason to ask Fapshi. Never sent again, so a failure
    here is left to the tick."""
    if not fapshi.secret_ok(request.headers.get("x-wh-secret")):
        raise Refusal(401, "Bad secret.", code="bad_signature")
    try:
        event = await request.json()
    except ValueError:
        raise Refusal(400, "Not JSON.", code="bad_request")
    ref = str(event.get("externalId") or "") if isinstance(event, dict) else ""
    if paystack.REFERENCE.match(ref):
        try:
            await run_in_threadpool(money.settle, ref, provider="fapshi")
        except paystack.PaystackError as e:
            log.warning("fapshi %s not verified: %s", ref, e.code)
        except APIError as e:
            log.error("fapshi %s refused: %s", ref, e.message)
    elif not ref:
        # Not an order of its checkout: perhaps a payment link. Look at once.
        try:
            await run_in_threadpool(paylinks.look)
        except APIError as e:
            log.error("payment links: %s", e.message)
    return {"ok": True}


@router.get("/admin", summary="Find a customer; the bundles running now (staff)")
def admin(db: UserDb, q: Annotated[Optional[str], Query(max_length=120)] = None):
    return {**db.rpc("train_admin", {"p_q": q}).execute().data, "modes": _modes()}


@router.get("/admin/customers/{user_id}", summary="One customer: levels reached, every bundle ever (staff)")
def admin_customer(user_id: UUID, db: UserDb):
    return db.rpc("train_admin_customer", {"p_user": str(user_id)}).execute().data


@router.post("/admin/grants", summary="Switch a bundle on for a customer (admin)")
def admin_grant(body: GrantIn, db: UserDb):
    return db.rpc("train_admin_grant", {
        "p_user": str(body.user_id), "p_bundle": body.bundle, "p_days": body.days,
        "p_open_all": body.open_all, "p_note": body.note,
    }).execute().data


@router.delete("/admin/grants/{grant_id}", summary="Switch a bundle off (admin)")
def admin_revoke(grant_id: UUID, db: UserDb):
    return db.rpc("train_admin_revoke", {"p_grant": str(grant_id)}).execute().data


@router.post("/admin/grants/{grant_id}/refund", summary="Refund a bought bundle and close it (admin)")
def admin_refund(grant_id: UUID, db: UserDb):
    r = db.rpc("train_admin_refund", {"p_grant": str(grant_id)}).execute().data
    # Paystack sends the money back itself, and if it can't now the tick asks
    # again. Fapshi can't: someone sends it by hand, then calls refund-sent.
    by_hand = r["provider"] in ("fapshi", "fapshi_link")
    sent = not by_hand and money.send_refund(r)
    return {"sent": sent, "by_hand": by_hand,
            "customer": db.rpc("train_admin_customer", {"p_user": r["user_id"]}).execute().data}


@router.post("/admin/grants/{grant_id}/refund-sent", summary="A mobile money refund was sent by hand (admin)")
def admin_refund_sent(grant_id: UUID, db: UserDb):
    return db.rpc("train_admin_refund_sent", {"p_grant": str(grant_id)}).execute().data


def _save_code(db, code: str, body: CodeIn, new: bool) -> dict:
    change = body.model_dump(mode="json", exclude_unset=True, exclude={"code"})
    return {**db.rpc("train_admin_code", {"p_code": code, "p_change": change, "p_new": new}).execute().data, "modes": _modes()}


@router.post("/admin/codes", summary="Write a referral code (admin)")
def admin_code_new(body: NewCodeIn, db: UserDb):
    return _save_code(db, body.code, body, True)


@router.patch("/admin/codes/{code}", summary="Change a referral code, or switch it off (admin)")
def admin_code(code: Code, body: CodeIn, db: UserDb):
    return _save_code(db, code, body, False)


@router.post("/admin/shops/{country}", summary="Change a shop: its prices, who sees it, whether it sells (admin)")
def admin_shop(country: Annotated[str, Path(pattern=r"^([A-Z]{2}|\*)$")], body: ShopIn, db: UserDb):
    if body.prices is not None or body.shown is not None or body.default is not None:
        out = db.rpc("train_admin_pricing", {
            "p_country": country, "p_shown": body.shown, "p_default": body.default,
            "p_prices": [p.model_dump() for p in body.prices] if body.prices is not None else None}).execute().data
    else:
        out = db.rpc("train_admin", {}).execute().data
    if body.pay_by is not None:
        out = db.rpc("train_admin_pay_by", {"p_country": country, "p_pay_by": body.pay_by}).execute().data
    if body.on is not None:
        shop = next((s for s in out["shops"] if s["country"] == country), None) or {}
        if body.on and shop.get("pay_by") == "link":
            if not shop.get("links"):
                raise Refusal(409, "Add a payment link first.", code="no_link")
        elif body.on and _modes().get(shop.get("provider"), "off") != "live":
            raise Refusal(409, "Bundles can go on sale there once the API has the payment provider's live key.",
                          code="payments_unavailable")
        out = db.rpc("train_admin_shop", {"p_country": country, "p_on": body.on}).execute().data
    return {**out, "modes": _modes()}


@router.post("/admin/shops/{country}/link", summary="The payment link for one price (admin)")
def admin_pay_link(country: Annotated[str, Path(pattern=r"^[A-Z]{2}$")], body: PayLinkIn, db: UserDb):
    """The link's page is read before anything is saved: a link for another
    amount would take money no order is waiting for."""
    page = None
    # The database refuses anyone but an admin; asked first so nobody else can make us fetch pages.
    if not db.rpc("train_admin", {}).execute().data["can_change"]:
        raise Refusal(403, "Only an admin can change the payment links.", code="staff_only")
    if body.url is not None:
        try:
            page = paylinks.read(paylinks.link_id(body.url))
            paylinks.check_for(page, body.amount_minor)
        except paystack.PaystackError as e:
            raise Refusal(e.status, e.detail, code=e.code)
    out = db.rpc("train_admin_pay_link", {"p_country": country, "p_amount": body.amount_minor,
                                          "p_link": page and page.link_id}).execute().data
    if page:
        # What was paid before the link was added here is noted, never matched by name.
        academy_call("ac-paylink-seen", page.body())
        out = db.rpc("train_admin", {}).execute().data
    return {**out, "modes": _modes()}


@router.post("/admin/link-payments/{seen}", summary="Give a payment to its customer (admin)")
def admin_place(seen: Annotated[int, Path(ge=1)], body: PlaceIn, db: UserDb):
    out = db.rpc("train_admin_link_assign", {"p_seen": seen, "p_who": body.who, "p_bundle": body.bundle, "p_days": body.days}).execute().data
    return {**out, "modes": _modes()}


@router.delete("/admin/link-payments/{seen}", summary="A payment that wasn't for a bundle: off the list (admin)")
def admin_dismiss(seen: Annotated[int, Path(ge=1)], db: UserDb):
    return {**db.rpc("train_admin_link_dismiss", {"p_seen": seen}).execute().data, "modes": _modes()}
