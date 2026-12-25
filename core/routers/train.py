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

from fastapi import APIRouter, Path, Query, Request
from postgrest import APIError

from academy import money, paystack
from config import settings
from db import CallerDb, Refusal, UserDb
from schemas.train import BuyIn, FinishIn, GrantIn, ShopIn

log = logging.getLogger("ocheso.train")

router = APIRouter(prefix="/v1/train", tags=["Train"])

Room = Annotated[str, Path(pattern=r"^[a-z]{3,16}$")]
Level = Annotated[int, Path(ge=1, le=20)]


@router.get("/home", summary="The rooms, your levels, today's plan, your bundles")
def home(db: CallerDb, day: Optional[date] = None):
    return db.rpc("train_home", {"p_day": day.isoformat() if day else None}).execute().data


@router.get("/rooms/{room}/{level}", summary="A level's positions, if it's open to you")
def level(room: Room, level: Level, db: CallerDb):
    return db.rpc("train_level", {"p_room": room, "p_level": level}).execute().data


@router.post("/rooms/{room}/{level}", summary="Finish a level: graded, and kept")
def finish(room: Room, level: Level, body: FinishIn, db: UserDb):
    return db.rpc("train_finish", {
        "p_room": room, "p_level": level, "p_answers": body.answers,
        "p_day": body.day.isoformat() if body.day else None,
    }).execute().data


# -----------------------------------------------------------------------------
# Buying a bundle. The price and the country's switch are the database's; the
# payment itself goes through the academy's Paystack code (academy/money.py).
# -----------------------------------------------------------------------------
def _shop(db, request: Request, asked: Optional[str]) -> dict:
    """The shop where the visitor is, as Vercel's edge places them (it sets
    this header itself, over anything a client sends). Staff may ask for another."""
    here = (request.headers.get("x-vercel-ip-country") or "").upper() or None
    shop = db.rpc("train_shop", {"p_country": here}).execute().data
    if asked and asked != shop["country"] and shop["staff"]:
        shop = db.rpc("train_shop", {"p_country": asked}).execute().data
    # A test key takes pretend cards, so with one only staff can buy.
    mode = settings.paystack_mode
    return {**shop, "can_buy": shop["country"] != "*" and mode != "off"
            and (shop["staff"] or (shop["on_sale"] and mode == "live")),
            **({"mode": mode} if shop["staff"] else {})}


@router.get("/shop", summary="What bundles cost where you are, and whether they can be bought")
def shop(request: Request, db: CallerDb, country: Annotated[Optional[str], Query(pattern="^[A-Z]{2}$")] = None):
    return _shop(db, request, country)


@router.post("/buy", summary="Start paying for a bundle: a Paystack checkout")
def buy(body: BuyIn, request: Request, db: UserDb):
    where = _shop(db, request, body.country)
    if not where["can_buy"]:
        raise Refusal(409, "Bundles can't be bought here yet.", code="not_on_sale")
    order = db.rpc("train_buy", {"p_bundle": body.bundle, "p_days": body.days, "p_country": where["country"]}).execute().data
    if not order.get("email"):
        raise Refusal(409, "Add an email address to your account to pay.", code="email_required")
    try:
        url = paystack.initialize(
            email=order["email"], amount_minor=order["charge_minor"], currency=order["currency"],
            reference=order["reference"], callback_url=f"{settings.SITE_URL}/train/bundles?ref={order['reference']}",
            metadata={"bundle": order["bundle"], "payer_id": order["payer_id"]})
    except paystack.PaystackError as e:
        raise Refusal(e.status, e.detail, code=e.code)
    return {"reference": order["reference"], "authorization_url": url}


@router.get("/payments/{reference}", summary="A bundle you paid for; checks with Paystack while it is open")
def payment(reference: str, db: UserDb):
    def look() -> dict:
        found = db.rpc("train_payment", {"p_reference": reference}).execute().data \
            if paystack.REFERENCE.match(reference) else None
        if not found:
            raise Refusal(404, "No such payment.", code="not_found")
        return found

    found = look()
    # `abandoned` too: someone who took over an hour may still have paid.
    if found["status"] in ("initialized", "abandoned") and paystack.enabled():
        try:
            money.settle(reference)
        except paystack.PaystackError as e:
            log.warning("verify %s: %s", reference, e.code)
        except APIError as e:
            log.error("settle %s refused: %s", reference, e.message)
        found = look()
    return found


@router.get("/admin", summary="Find a customer; the bundles running now (staff)")
def admin(db: UserDb, q: Annotated[Optional[str], Query(max_length=120)] = None):
    return {**db.rpc("train_admin", {"p_q": q}).execute().data, "paystack_mode": settings.paystack_mode}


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


@router.post("/admin/grants/{grant_id}/refund", summary="Refund a bought bundle to the card and close it (admin)")
def admin_refund(grant_id: UUID, db: UserDb):
    if not paystack.enabled():
        raise Refusal(503, "Refunds need Paystack switched on.", code="payments_unavailable")
    r = db.rpc("train_admin_refund", {"p_grant": str(grant_id)}).execute().data
    # If Paystack is slow or refuses now, the tick sends it again.
    sent = money.send_refund(r)
    return {"sent": sent, "customer": db.rpc("train_admin_customer", {"p_user": r["user_id"]}).execute().data}


@router.post("/admin/shops/{country}", summary="Put bundles on sale in a country, or stop (admin)")
def admin_shop(country: Annotated[str, Path(pattern="^[A-Z]{2}$")], body: ShopIn, db: UserDb):
    if body.on and settings.paystack_mode != "live":
        raise Refusal(409, "Bundles can go on sale once the API has Paystack's live key.", code="payments_unavailable")
    return {**db.rpc("train_admin_shop", {"p_country": country, "p_on": body.on}).execute().data,
            "paystack_mode": settings.paystack_mode}
