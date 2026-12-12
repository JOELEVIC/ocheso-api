"""
Ocheso Academy (docs/OCHESO_ACADEMY_SPEC.md §4).

Week 1: countries, joining, your academy profile, waitlists, public profiles,
and the admin's country switchboard and staff list.
Week 2: ratings - linking Lichess, Chess.com and FIDE, the Index and levels,
and the reviewers' FIDE queue.

Like every router here, these routes shape requests and answers; the database
decides (db/academy.sql). Every route answers 503 `academy_off` until
ACADEMY_ENABLED is set, so nothing half-built is reachable in production.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query

from postgrest import APIError

from academy import index as academy_index
from academy import links
from config import settings
from db import CallerDb, Refusal, UserDb, academy_call, rows
from schemas.academy import (CountryChange, JoinIn, LinkDecision, LinkIn, MemberUpdate, RolesIn, StaffChange,
                             WaitlistIn)


def academy_on() -> None:
    if not settings.ACADEMY_ENABLED:
        raise Refusal(503, "Ocheso Academy isn't open yet.", code="academy_off")


router = APIRouter(prefix="/v1/academy", tags=["Academy"], dependencies=[Depends(academy_on)])


def _data(response) -> object:
    return response.data


# -----------------------------------------------------------------------------
# Public
# -----------------------------------------------------------------------------

@router.get("/countries", summary="The switchboard: which countries have payments and services on")
def countries(db: CallerDb):
    found = rows(db.table("academy_countries")
                 .select("code,name,currency,timezone,payments_on,payouts_on,services,min_price_minor,launched_at")
                 .order("name").execute())
    # Commission tiers and payout settings are for the console, not the page.
    for c in found:
        services = c.get("services") or {}
        c["services"] = {k: v for k, v in services.items() if isinstance(v, bool)}
    return found


@router.get("/u/{username}", summary="A member, as anyone may see them")
def member_profile(username: str, db: CallerDb):
    found = _data(db.rpc("academy_profile", {"p_username": username}).execute())
    if not found:
        raise Refusal(404, f"Nobody in Ocheso Academy is called @{username}.", code="not_found")
    return found


# -----------------------------------------------------------------------------
# You
# -----------------------------------------------------------------------------

@router.get("/me", summary="Your academy profile, your country's switchboard, your staff roles")
def me(db: UserDb):
    found = _data(db.rpc("academy_me", {}).execute())
    if not isinstance(found, dict):
        raise Refusal(401, "Sign in to do this.", code="unauthorized")
    found["joined"] = found.get("member") is not None
    return found


@router.post("/join", status_code=201, summary="Join Ocheso Academy (adults only)")
def join(body: JoinIn, db: UserDb):
    return _data(db.rpc("academy_join", {
        "p_birth_year": body.birth_year,
        "p_birth_month": body.birth_month,
        "p_country": body.country,
        "p_timezone": body.timezone,
        "p_languages": [lang.lower() for lang in body.languages],
        "p_terms_version": body.terms_version,
        "p_invite_code": body.invite_code,
    }).execute())


@router.patch("/me", summary="Change your time zone, languages or what others see")
def update_me(body: MemberUpdate, db: UserDb):
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise Refusal(400, "Nothing to change.", code="nothing_to_change")
    if "languages" in changes:
        changes["languages"] = [lang.lower() for lang in changes["languages"]]
    mine = _data(db.rpc("academy_me", {}).execute())
    member = mine.get("member") if isinstance(mine, dict) else None
    if not member:
        raise Refusal(404, "Join Ocheso Academy first.", code="not_joined")
    # RLS limits this to your own row whatever id is named; the id only says
    # which row that is.
    updated = rows(db.table("academy_members").update(changes).eq("profile_id", member["profile_id"]).execute())
    if not updated:
        raise Refusal(404, "Join Ocheso Academy first.", code="not_joined")
    row = updated[0]
    row.pop("birth_year", None)
    row.pop("birth_month", None)
    return row


@router.put("/me/roles", summary="Add or remove the Aspiring professional and Official profiles")
def set_roles(body: RolesIn, db: UserDb):
    return {"roles": _data(db.rpc("academy_set_roles", {"p_pro": body.pro, "p_official": body.official}).execute())}


@router.post("/waitlist", status_code=201, summary="Join a waitlist: payments in your country, the wallet, juniors")
def join_waitlist(body: WaitlistIn, db: UserDb):
    found = rows(db.table("academy_waitlist").upsert(
        {"kind": body.kind, "country": body.country}, on_conflict="profile_id,kind", ignore_duplicates=True,
    ).execute())
    return {"kind": body.kind, "country": body.country, "joined": True, "new": bool(found)}


@router.delete("/waitlist/{kind}", status_code=204, summary="Leave a waitlist")
def leave_waitlist(kind: str, db: UserDb):
    if kind not in ("payments", "wallet", "juniors"):
        raise Refusal(404, "No such waitlist.", code="not_found")
    me_row = _data(db.rpc("academy_me", {}).execute())
    profile = (me_row or {}).get("profile") if isinstance(me_row, dict) else None
    if profile:
        db.table("academy_waitlist").delete().eq("profile_id", profile["id"]).eq("kind", kind).execute()


# -----------------------------------------------------------------------------
# Ratings (week 2)
# -----------------------------------------------------------------------------

@router.get("/levels", summary="The ten levels and the Index range of each")
def levels():
    floors = academy_index.LEVEL_FLOORS
    return [{"level": i + 1, "from": floors[i], "to": floors[i + 1] if i + 1 < len(floors) else None}
            for i in range(len(floors))]


@router.get("/ratings", summary="Your linked ratings, Ocheso ratings, Index, level and title tracker")
def my_ratings(db: UserDb):
    found = _data(db.rpc("academy_ratings", {}).execute())
    if not found:
        raise Refusal(404, "Join Ocheso Academy first.", code="not_joined")
    return found


def _refusal_code(error: APIError) -> str:
    return str(getattr(error, "hint", "") or "")


@router.post("/ratings/links", status_code=201, summary="Start linking FIDE, Lichess or Chess.com")
def start_link(body: LinkIn, db: UserDb):
    args = {"p_system": body.system, "p_external_id": body.external_id.strip()}
    try:
        return _data(db.rpc("academy_link_start", args).execute())
    except APIError as error:
        # A FIDE ID the monthly list doesn't hold yet: look it up once in
        # Lichess's FIDE mirror, add it, and try again.
        if body.system != "fide" or _refusal_code(error) != "fide_not_found":
            raise
    try:
        player = links.fide_player(body.external_id.strip())
    except links.LinkError as error:
        raise Refusal(error.status, error.detail, code=error.code)
    if player is None:
        raise Refusal(404, "That FIDE ID isn't on the FIDE rating list.", code="fide_not_found")
    academy_call("ac-fide-upsert", {"player": player})
    return _data(db.rpc("academy_link_start", args).execute())


@router.post("/ratings/links/{link_id}/check", summary="Check the proof code and link the ratings")
def check_link(link_id: str, db: UserDb):
    claim = _data(db.rpc("academy_link_check", {"p_link": link_id}).execute())
    if not isinstance(claim, dict):
        raise Refusal(404, "No such linked rating.", code="not_found")
    try:
        profile = links.read(claim["system"], claim["external_id"], claim.get("proof_code"))
    except links.LinkError as error:
        raise Refusal(error.status, error.detail, code=error.code)
    if not profile.found_proof:
        where = "bio or location" if claim["system"] == "lichess" else "Location field"
        raise Refusal(409, f"We couldn't find {claim.get('proof_code')} in your {where} yet. "
                           "Save your profile, then check again.", code="proof_not_found")
    return academy_call("ac-link-verify", {"by": claim["profile_id"], "link": claim["id"],
                                           "ratings": profile.ratings, "title": profile.title})


@router.delete("/ratings/links/{link_id}", status_code=204, summary="Remove a linked rating")
def remove_link(link_id: str, db: UserDb):
    db.rpc("academy_link_remove", {"p_link": link_id}).execute()


# -----------------------------------------------------------------------------
# Admin (the database checks the role on every call)
# -----------------------------------------------------------------------------

@router.get("/admin/countries", summary="Every country's full settings (staff)")
def admin_countries(db: UserDb):
    return rows(db.table("academy_countries").select("*").order("name").execute())


@router.patch("/admin/countries/{code}", summary="Change or add a country (admin)")
def admin_set_country(code: str, body: CountryChange, db: UserDb):
    return _data(db.rpc("academy_set_country", {
        "p_code": code.upper(), "p_changes": body.changes, "p_confirm": body.confirm,
    }).execute())


@router.get("/admin/staff", summary="Academy staff (admin sees everyone, others themselves)")
def admin_staff(db: UserDb):
    return rows(db.table("academy_staff").select("*").order("granted_at").execute())


@router.post("/admin/staff", summary="Grant or remove a staff role (admin)")
def admin_set_staff(body: StaffChange, db: UserDb):
    return {"staff": _data(db.rpc("academy_set_staff", {
        "p_user": body.user_id, "p_role": body.role, "p_country": body.country, "p_on": body.on,
    }).execute())}


@router.get("/admin/audit", summary="The audit log, newest first (admin)")
def admin_audit(db: UserDb, limit: int = Query(50, ge=1, le=200), before: Optional[int] = None):
    return _data(db.rpc("academy_audit_log", {"p_limit": limit, "p_before": before}).execute())


@router.get("/admin/waitlists", summary="Waitlist sizes by kind and country (staff)")
def admin_waitlists(db: UserDb):
    return _data(db.rpc("academy_waitlist_counts", {}).execute())


@router.get("/admin/links", summary="FIDE claims to review (reviewers)")
def admin_links(db: UserDb, status: str = Query("claimed", pattern="^(claimed|verified|rejected)$")):
    return _data(db.rpc("academy_link_queue", {"p_status": status}).execute())


@router.post("/admin/links/{link_id}", summary="Verify or reject a FIDE claim (reviewers)")
def admin_decide_link(link_id: str, body: LinkDecision, db: UserDb):
    return _data(db.rpc("academy_verify_link", {"p_link": link_id, "p_ok": body.ok, "p_note": body.note}).execute())
