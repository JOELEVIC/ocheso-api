"""
Train's rooms: levels opened by playing, and bundles that open the rest.

The database decides (db/train.sql): which levels are open to whom, what an
answer is worth, and who may switch a bundle on for a customer. These routes
only carry the question. Practice is never rated.

Not behind ACADEMY_ENABLED: Train is open while the academy isn't. The console
routes use the academy's staff roles, which exist whether it is open or not.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Optional
from uuid import UUID

from fastapi import APIRouter, Path, Query

from db import CallerDb, UserDb
from schemas.train import FinishIn, GrantIn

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


@router.get("/admin", summary="Find a customer; the bundles running now (staff)")
def admin(db: UserDb, q: Annotated[Optional[str], Query(max_length=120)] = None):
    return db.rpc("train_admin", {"p_q": q}).execute().data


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
