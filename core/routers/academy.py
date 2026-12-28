"""
Ocheso Academy (docs/OCHESO_ACADEMY_SPEC.md §4).

Week 1: countries, joining, your academy profile, waitlists, public profiles,
and the admin's country switchboard and staff list.
Week 2: ratings - linking Lichess, Chess.com and FIDE, the Index and levels,
and the reviewers' FIDE queue.
Week 3: coaches - the application, availability and time off, the reviewers'
coach queue and the listing bar, search, the storefront and invite links.
Uploads (ID, sample lesson) go straight from the browser to Supabase Storage
under the coach's own token; only their paths come through here.

Like every router here, these routes shape requests and answers; the database
decides (db/academy.sql). Every route answers 503 `academy_off` until
ACADEMY_ENABLED is set, so nothing half-built is reachable in production.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool

from postgrest import APIError

from academy import index as academy_index
from academy import links
from academy import money, paystack
from config import settings
from db import CallerDb, Refusal, UserDb, academy_call, rows
from schemas.academy import (AvailabilitySlot, CoachPause, CoachReview, CoachStatusIn, CoachSubmit, CoachUpdate,
                             CommissionChange, CountryChange, DisputeDecision, PayoutAccountIn, ArticleIn, ArticleStatusIn, BoardIn,
                             EventIn, FlagDecision, IdProofIn, FlagRaise, GoalIn, GuideStepIn, HideReviewIn, HomeworkCheck, HomeworkIn, HomeworkSubmit,
                             MessageIn, ReviewIn, DisputeIn, StaffNamed, HoldIn, JoinIn, LessonUpdate, LinkDecision,
                             LinkIn, MemberUpdate, PayIn, RolesIn, StaffChange, TimeOffIn, WaitlistIn)

log = logging.getLogger("ocheso.academy")


def academy_on() -> None:
    if not settings.ACADEMY_ENABLED:
        raise Refusal(503, "Ocheso Academy isn't open yet.", code="academy_off")


router = APIRouter(prefix="/v1/academy", tags=["Academy"], dependencies=[Depends(academy_on)])


# Paystack has one webhook for the whole account, and Train sells bundles while
# the academy is closed, so this one route isn't behind the academy's switch.
webhook = APIRouter(prefix="/v1/academy")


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


@router.post("/ratings/links/{link_id}/id-proof", summary="Send the ID document for a FIDE claim")
def link_id_proof(link_id: UUID, body: IdProofIn, db: UserDb):
    """The file goes straight from the browser to Storage under the player's
    own token; only its path comes here (spec §3.4 step 3)."""
    return _data(db.rpc("academy_link_id_proof", {"p_link": str(link_id), "p_path": body.path}).execute())


@router.delete("/ratings/links/{link_id}", status_code=204, summary="Remove a linked rating")
def remove_link(link_id: str, db: UserDb):
    db.rpc("academy_link_remove", {"p_link": link_id}).execute()



# -----------------------------------------------------------------------------
# Coaches: search, storefront, invite links (public)
# -----------------------------------------------------------------------------

@router.get("/coaches", summary="Search listed coaches, best first")
def coaches(db: CallerDb,
            q: Optional[str] = Query(None, max_length=60),
            language: Optional[str] = Query(None, pattern=r"^[a-z]{2,3}$"),
            country: Optional[str] = Query(None, pattern=r"^[A-Za-z]{2}$"),
            max_price: Optional[int] = Query(None, gt=0),
            level_min: Optional[int] = Query(None, ge=1, le=10),
            level_max: Optional[int] = Query(None, ge=1, le=10),
            badge: Optional[str] = Query(None, pattern="^verified$"),
            trial: Optional[bool] = None,
            tz: Optional[str] = Query(None, max_length=64),
            part: Optional[str] = Query(None, pattern="^(morning|afternoon|evening)$"),
            days: Optional[str] = Query(None, pattern="^(weekdays|weekend)$"),
            limit: int = Query(20, ge=1, le=50),
            offset: int = Query(0, ge=0, le=1000)):
    filters = {k: v for k, v in {
        "q": q, "language": language, "country": country, "max_price": max_price, "level_min": level_min,
        "level_max": level_max, "badge": badge, "trial": trial, "tz": tz, "part": part, "days": days,
        "limit": limit, "offset": offset,
    }.items() if v is not None}
    return _data(db.rpc("coach_search", {"p_filters": filters}).execute())


@router.get("/coaches/{username}", summary="A coach's storefront and open time for the next 14 days")
def coach_page(username: str, db: CallerDb):
    found = _data(db.rpc("academy_coach_page", {"p_username": username}).execute())
    if not found:
        raise Refusal(404, f"No listed coach is called @{username}.", code="not_found")
    return found


@router.get("/invite/{code}", summary="The coach behind an invite link")
def invite(code: str, db: CallerDb):
    found = _data(db.rpc("academy_invite", {"p_code": code}).execute()) if code.isalnum() and len(code) <= 16 else None
    if not found:
        raise Refusal(404, "That invite link isn't valid any more.", code="not_found")
    return found


# -----------------------------------------------------------------------------
# Coaches: your application and Coach Studio
# -----------------------------------------------------------------------------

def _coach(response) -> dict:
    found = _data(response)
    if not found:
        raise Refusal(404, "Start a coach application first.", code="not_coach")
    return found


@router.get("/coach", summary="Your coach profile, what is left before listing, your week")
def my_coach(db: UserDb):
    return _coach(db.rpc("academy_coach", {}).execute())


@router.post("/coach", status_code=201, summary="Start a coach application (a draft)")
def start_coach(db: UserDb):
    return _coach(db.rpc("academy_coach_start", {}).execute())


@router.patch("/coach", summary="Change your headline, bio, prices or lesson lengths")
def update_coach(body: CoachUpdate, db: UserDb):
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise Refusal(400, "Nothing to change.", code="nothing_to_change")
    return _coach(db.rpc("academy_coach_update", {"p": changes}).execute())


@router.put("/coach/availability", summary="Replace your weekly hours (in your own time zone)")
def set_availability(body: list[AvailabilitySlot], db: UserDb):
    if len(body) > 60:
        raise Refusal(400, "That's more times than a week holds.", code="invalid_availability")
    return _coach(db.rpc("academy_coach_set_availability",
                         {"p_slots": [s.model_dump() for s in body]}).execute())


@router.post("/coach/time-off", summary="Add time off")
def add_time_off(body: TimeOffIn, db: UserDb):
    return _coach(db.rpc("academy_coach_time_off",
                         {"p_from": body.starts_at, "p_to": body.ends_at, "p_on": True}).execute())


@router.delete("/coach/time-off", summary="Remove time off")
def remove_time_off(db: UserDb, starts_at: str = Query(alias="from", max_length=40),
                    ends_at: str = Query(alias="to", max_length=40)):
    return _coach(db.rpc("academy_coach_time_off", {"p_from": starts_at, "p_to": ends_at, "p_on": False}).execute())


@router.post("/coach/submit", summary="Send your application for review")
def submit_coach(body: CoachSubmit, db: UserDb):
    return _coach(db.rpc("academy_coach_submit", {
        "p_id_path": body.id_path, "p_sample_path": body.sample_path, "p_sample_url": body.sample_url,
    }).execute())


@router.post("/coach/pause", summary="Pause your listing, or come back")
def pause_coach(body: CoachPause, db: UserDb):
    return _coach(db.rpc("academy_coach_pause", {"p_paused": body.paused}).execute())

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


@router.put("/admin/countries/{code}/commission", summary="Change a country's commission (admin)")
def admin_set_commission(code: str, body: CommissionChange, db: UserDb):
    return _data(db.rpc("academy_set_commission", {
        "p_code": code.upper(), "p_tiers": body.tiers, "p_invited_bps": body.invited_bps, "p_confirm": body.confirm,
    }).execute())


@router.get("/admin/staff", summary="Academy staff with their usernames (admin)")
def admin_staff(db: UserDb):
    return _data(db.rpc("academy_staff_list", {}).execute())


@router.post("/admin/staff/named", summary="Grant or remove a staff role by username (admin)")
def admin_set_staff_named(body: StaffNamed, db: UserDb):
    return _data(db.rpc("academy_set_staff_named", {
        "p_username": body.username, "p_role": body.role, "p_country": body.country, "p_on": body.on,
    }).execute())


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


@router.get("/admin/coaches", summary="Coach applications in one status (reviewers)")
def admin_coaches(db: UserDb,
                  status: str = Query("submitted", pattern="^(draft|submitted|sample_review|listed|paused|removed)$")):
    return _data(db.rpc("academy_coach_queue", {"p_status": status}).execute())


@router.post("/admin/coaches/{coach_id}/review", summary="Decide a coach's ID check and/or sample (reviewers)")
def admin_review_coach(coach_id: str, body: CoachReview, db: UserDb):
    return _data(db.rpc("academy_review_coach", {
        "p_coach": coach_id, "p_id_ok": body.id_ok, "p_sample_ok": body.sample_ok, "p_note": body.note,
    }).execute())


@router.post("/admin/coaches/{coach_id}/list", summary="List a coach once the listing bar holds (reviewers)")
def admin_list_coach(coach_id: str, db: UserDb):
    return _data(db.rpc("academy_list_coach", {"p_coach": coach_id}).execute())


@router.post("/admin/coaches/{coach_id}/status", summary="Pause or remove a coach (reviewers)")
def admin_coach_status(coach_id: str, body: CoachStatusIn, db: UserDb):
    return _data(db.rpc("academy_coach_set_status", {
        "p_coach": coach_id, "p_status": body.status, "p_note": body.note,
    }).execute())


# -----------------------------------------------------------------------------
# Lessons and money (week 4, spec §3.6, §3.7, §4.2)
# -----------------------------------------------------------------------------
def _paystack(error: paystack.PaystackError) -> Refusal:
    return Refusal(error.status, error.detail, code=error.code)


def settle(reference: str) -> Optional[dict]:
    return money.settle(reference)


@router.post("/lessons/hold", status_code=201, summary="Hold a time with a coach for 15 minutes while you pay")
def hold_lesson(body: HoldIn, db: UserDb):
    return _data(db.rpc("academy_hold_lesson", {
        "p_coach": str(body.coach_id), "p_starts_at": body.starts_at.isoformat(), "p_minutes": body.minutes,
        "p_kind": body.kind,
    }).execute())


@router.post("/lessons/{lesson_id}/pay", summary="Pay for a held lesson: a Paystack checkout, or your credit")
def pay_lesson(lesson_id: UUID, body: PayIn, db: UserDb):
    if body.method == "credit":
        return _data(db.rpc("academy_pay_by_credit", {"p_lesson": str(lesson_id)}).execute())
    if not paystack.enabled():
        raise Refusal(503, "Card and bank payments aren't switched on yet.", code="payments_unavailable")
    start = _data(db.rpc("academy_payment_start", {"p_lesson": str(lesson_id)}).execute())
    if not start.get("email"):
        raise Refusal(409, "Add an email address to your account to pay.", code="email_required")
    try:
        url = paystack.initialize(
            email=start["email"], amount_minor=start["charge_minor"], currency=start["currency"],
            reference=start["reference"],
            callback_url=f"{settings.SITE_URL}/academy/pay/return?ref={start['reference']}",
            metadata={"lesson_id": start["lesson_id"], "payer_id": start["payer_id"]})
    except paystack.PaystackError as e:
        raise _paystack(e)
    return {"reference": start["reference"], "authorization_url": url}


@router.get("/payments/{reference}", summary="A payment of yours; checks with Paystack while it is still open")
def payment(reference: str, db: UserDb):
    if not paystack.REFERENCE.match(reference):
        raise Refusal(404, "No such payment.", code="not_found")
    found = _data(db.rpc("academy_payment", {"p_reference": reference}).execute())
    if not found:
        raise Refusal(404, "No such payment.", code="not_found")
    if found.get("status") == "initialized" and found.get("provider") == "paystack" and paystack.enabled():
        try:
            settle(reference)
        except paystack.PaystackError as e:
            log.warning("verify %s: %s", reference, e.code)
        except APIError as e:
            # amount_mismatch and the like: support sees it in the logs; the
            # payer keeps seeing "waiting" rather than a false success.
            log.error("settle %s refused: %s", reference, e.message)
        found = _data(db.rpc("academy_payment", {"p_reference": reference}).execute())
    return found


@router.get("/lessons", summary="Your lessons, as a student and as a coach")
def my_lessons(db: UserDb):
    return _data(db.rpc("academy_lessons", {}).execute())


@router.get("/balances", summary="Your credit, and as a coach what you're owed")
def my_balances(db: UserDb):
    return _data(db.rpc("academy_balances", {}).execute())


@router.post("/lessons/{lesson_id}/cancel", summary="Cancel a lesson (or let go of a hold)")
def cancel_lesson(lesson_id: UUID, db: UserDb):
    return _data(db.rpc("academy_cancel_lesson", {"p_lesson": str(lesson_id)}).execute())


@router.post("/lessons/{lesson_id}/no-show", summary="Report that the other side didn't come")
def report_no_show(lesson_id: UUID, db: UserDb):
    return _data(db.rpc("academy_report_no_show", {"p_lesson": str(lesson_id)}).execute())


@router.post("/lessons/{lesson_id}/dispute", summary="Dispute a lesson within 24 hours of its end")
def dispute_lesson(lesson_id: UUID, body: DisputeIn, db: UserDb):
    return _data(db.rpc("academy_dispute_lesson", {"p_lesson": str(lesson_id), "p_reason": body.reason}).execute())


@router.patch("/lessons/{lesson_id}", summary="The coach's notes and video link")
def update_lesson(lesson_id: UUID, body: LessonUpdate, db: UserDb):
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise Refusal(400, "Nothing to change.", code="nothing_to_change")
    return _data(db.rpc("academy_lesson_update", {"p_lesson": str(lesson_id), "p": changes}).execute())


@router.get("/admin/lessons", summary="Lessons in one status, disputes first (support)")
def admin_lessons(db: UserDb, status: str = Query("disputed", pattern="^(disputed|no_show_coach|no_show_student)$")):
    return _data(db.rpc("academy_lesson_queue", {"p_status": status}).execute())


@router.get("/admin/lessons/search", summary="Find lessons by username, lesson id or status (support)")
def admin_lesson_search(db: UserDb, q: Optional[str] = Query(None, max_length=60),
                        status: Optional[str] = Query(None, pattern="^(held|booked|completed|cancelled_student|cancelled_coach|"
                                                                    "no_show_student|no_show_coach|disputed|refunded|released)$"),
                        limit: int = Query(50, ge=1, le=200)):
    return _data(db.rpc("academy_lesson_search", {"p_q": q, "p_status": status, "p_limit": limit}).execute())


@router.get("/admin/coaches/cancellations", summary="Coaches who cancelled or didn't come, last 30 days (support)")
def admin_coach_cancellations(db: UserDb):
    return _data(db.rpc("academy_coach_cancellations", {}).execute())


@router.post("/admin/lessons/{lesson_id}/decide", summary="Decide a dispute: release, refund or split (support)")
def admin_decide(lesson_id: UUID, body: DisputeDecision, db: UserDb):
    if body.outcome == "split" and body.student_bps is None:
        raise Refusal(400, "Say the student's share of the split.", code="invalid_split")
    if body.outcome == "refund_card":
        if not paystack.enabled():
            raise Refusal(503, "Card refunds need Paystack switched on.", code="payments_unavailable")
        r = _data(db.rpc("academy_refund_to_card", {"p_lesson": str(lesson_id), "p_note": body.note}).execute())
        # If Paystack is slow or refuses now, the tick sends it again in a
        # few minutes; the money already sits in refunds in flight.
        sent = money.send_refund(r)
        return {"status": "refunded", "refund": {**r, "sent": sent}}
    return _data(db.rpc("academy_decide_dispute", {
        "p_lesson": str(lesson_id), "p_outcome": body.outcome, "p_student_bps": body.student_bps,
        "p_note": body.note,
    }).execute())


@webhook.post("/paystack/webhook", include_in_schema=False)
async def paystack_webhook(request: Request):
    """Paystack's events (spec §4.2 step 3). The raw body's HMAC is checked
    first; a charge is then verified with Paystack before anything settles.
    Retries carry the same body, so each (event, reference) is handled once."""
    raw = await request.body()
    signature = request.headers.get("x-paystack-signature") or request.headers.get("paystack-signature")
    if not paystack.signature_ok(raw, signature):
        raise Refusal(401, "Bad signature.", code="bad_signature")
    try:
        event = json.loads(raw)
    except ValueError:
        raise Refusal(400, "Not JSON.", code="bad_request")
    name = str(event.get("event") or "")
    data = event.get("data") or {}
    key = money.webhook_key(name, data)
    if name not in ("charge.success", "transfer.success", "transfer.failed", "transfer.reversed",
                    "refund.processed", "refund.failed") or not key:
        log.info("paystack event %s ignored", name)
        return {"ok": True}
    if name == "charge.success" and not paystack.REFERENCE.match(key):
        log.info("paystack charge %s is not an academy payment", key)
        return {"ok": True}

    def handle() -> dict:
        seen = academy_call("ac-webhook-seen", {"event": name, "key": key, "peek": True})
        if seen and seen.get("seen"):
            return {"ok": True, "duplicate": True}
        what = money.handle_event(name, data)
        if what not in ("not ours", "ignored", "no refund id"):
            academy_call("ac-webhook-seen", {"event": name, "key": key})
        return {"ok": True}

    try:
        return await run_in_threadpool(handle)
    except paystack.PaystackError as e:
        # Not yet confirmed by Paystack's own verify: a non-2xx makes it retry.
        raise Refusal(503, "Try again later.", code=e.code)


# -----------------------------------------------------------------------------
# Payout accounts and payouts (week 5, spec §3.7, §4.2 step 5)
# -----------------------------------------------------------------------------
@router.get("/banks", summary="Banks a coach can be paid into (Nigeria)")
def banks(db: UserDb):
    _coach(db.rpc("academy_coach", {}).execute())
    try:
        return paystack.banks()
    except paystack.PaystackError as e:
        raise _paystack(e)


@router.post("/coach/payout-account", summary="Set the bank account your earnings are paid into")
def set_payout_account(body: PayoutAccountIn, db: UserDb):
    """The account is resolved with Paystack and a transfer recipient made; the
    full number goes to Paystack once and is never stored (spec §3.7)."""
    me = _coach(db.rpc("academy_coach", {}).execute())
    try:
        bank = next((b for b in paystack.banks() if b["code"] == body.bank_code), None)
        if bank is None:
            raise Refusal(400, "Choose your bank from the list.", code="invalid_account")
        name = paystack.resolve(body.account_number, body.bank_code)
        recipient = paystack.create_recipient(name, body.account_number, body.bank_code)
    except paystack.PaystackError as e:
        raise _paystack(e)
    match = paystack.names_match(name, me.get("display_name") or "")
    return academy_call("ac-payout-account", {
        "by": me["profile_id"], "bank_code": body.bank_code, "bank_name": bank["name"], "last4": body.account_number[-4:],
        "account_name": name, "recipient_code": recipient, "name_match": match})


@router.get("/coach/payouts", summary="Your payouts")
def my_payouts(db: UserDb):
    return _data(db.rpc("academy_my_payouts", {}).execute())


@router.post("/admin/coaches/{coach_id}/payout-account/accept",
             summary="Accept a payout account whose name didn't match (reviewers)")
def admin_accept_account(coach_id: UUID, db: UserDb):
    return _data(db.rpc("academy_accept_payout_account", {"p_coach": str(coach_id)}).execute())


@router.get("/admin/money", summary="Payout batches, refunds and the books (finance)")
def admin_money(db: UserDb, country: str = Query("NG", pattern="^[A-Z]{2}$")):
    return _data(db.rpc("academy_money", {"p_country": country}).execute())


@router.get("/admin/reconcile", summary="Our payments and payouts against Paystack's, for up to 31 days (finance)")
def admin_reconcile(db: UserDb, country: str = Query("NG", pattern="^[A-Z]{2}$"),
                    day_from: date = Query(alias="from"), day_to: date = Query(alias="to")):
    ours = _data(db.rpc("academy_reconcile_rows", {"p_country": country, "p_from": day_from.isoformat(),
                                                   "p_to": day_to.isoformat()}).execute()) or {}
    if not paystack.enabled():
        raise Refusal(503, "Reconciling needs Paystack switched on.", code="payments_unavailable")
    try:
        charges = paystack.transactions(day_from.isoformat(), day_to.isoformat())
        transfers = paystack.transfers(day_from.isoformat(), day_to.isoformat())
    except paystack.PaystackError as e:
        raise _paystack(e)
    return {"country": country, "from": day_from.isoformat(), "to": day_to.isoformat(),
            "paystack_mode": settings.paystack_mode, **money.reconcile(ours, charges, transfers)}


@router.post("/admin/payouts/build", summary="Build this week's payout batch now (finance)")
def admin_build_payouts(db: UserDb, country: str = Query("NG", pattern="^[A-Z]{2}$")):
    _data(db.rpc("academy_money", {"p_country": country}).execute())  # refuses anyone but finance
    built = (academy_call("ac-payout-build", {"country": country}) or {}).get("built") or []
    return {"built": built, "sent": [money.send_batch(b["id"]) for b in built if b.get("status") == "confirmed"]}


@router.post("/admin/payouts/{batch_id}/confirm", summary="Confirm a payout batch and send it (finance)")
def admin_confirm_payouts(batch_id: UUID, db: UserDb):
    batch = _data(db.rpc("academy_payout_confirm", {"p_batch": str(batch_id)}).execute())
    if not paystack.enabled():
        return {**batch, "sent": None}
    return {**batch, "sent": money.send_batch(str(batch_id))}


@router.post("/admin/payouts/{batch_id}/cancel", summary="Cancel a batch before it is sent (finance)")
def admin_cancel_payouts(batch_id: UUID, db: UserDb):
    return _data(db.rpc("academy_payout_cancel", {"p_batch": str(batch_id)}).execute())


# -----------------------------------------------------------------------------
# The lesson room, homework, chat, reviews (week 6, spec §3.6)
# -----------------------------------------------------------------------------
@router.get("/lessons/{lesson_id}/live", summary="The lesson room: the lesson, its board, homework and live topic")
def lesson_room(lesson_id: UUID, db: UserDb):
    return _data(db.rpc("academy_lesson_room", {"p_lesson": str(lesson_id)}).execute())


@router.put("/lessons/{lesson_id}/board", summary="The coach sets the board; both sides see it at once")
def lesson_board(lesson_id: UUID, body: BoardIn, db: UserDb):
    return _data(db.rpc("academy_board_set", {"p_lesson": str(lesson_id), "p_fen": body.fen, "p_pgn": body.pgn,
                                              "p_orientation": body.orientation,
                                              "p_start_fen": body.start_fen}).execute())


@router.post("/lessons/{lesson_id}/review", summary="Review a lesson you took (14 days)")
def review_lesson(lesson_id: UUID, body: ReviewIn, db: UserDb):
    return _data(db.rpc("academy_review", {"p_lesson": str(lesson_id), "p_rating": body.rating,
                                           "p_text": body.text}).execute())


@router.get("/coaches/{username}/reviews", summary="A coach's visible reviews")
def coach_reviews(username: str, db: CallerDb):
    return _data(db.rpc("academy_coach_reviews", {"p_username": username}).execute())


@router.get("/homework", summary="Homework you set or were set")
def homework(db: UserDb, lesson: Optional[UUID] = None):
    return _data(db.rpc("academy_homework", {"p_lesson": str(lesson) if lesson else None}).execute())


@router.post("/homework", summary="Set homework after a lesson (coach)")
def set_homework(body: HomeworkIn, db: UserDb):
    return _data(db.rpc("academy_homework_set", {
        "p_lesson": str(body.lesson_id), "p_kind": body.kind, "p_payload": body.payload,
        "p_due": body.due_at.isoformat() if body.due_at else None}).execute())


@router.post("/homework/{homework_id}/submit", summary="Hand in homework: tick steps or answer a position")
def submit_homework(homework_id: UUID, body: HomeworkSubmit, db: UserDb):
    return _data(db.rpc("academy_homework_submit", {"p_id": str(homework_id), "p_answer": body.answer}).execute())


@router.post("/homework/{homework_id}/check", summary="Mark handed-in homework right, or ask again (coach)")
def check_homework(homework_id: UUID, body: HomeworkCheck, db: UserDb):
    return _data(db.rpc("academy_homework_check", {"p_id": str(homework_id), "p_ok": body.ok,
                                                   "p_note": body.note}).execute())


@router.get("/messages", summary="Everyone you can message, latest first")
def threads(db: UserDb):
    return _data(db.rpc("academy_threads", {}).execute())


@router.get("/messages/{other}", summary="Your chat with a coach or student (contacts hidden until the 3rd lesson)")
def messages(other: UUID, db: UserDb, before: Optional[int] = Query(None, ge=1)):
    return _data(db.rpc("academy_messages", {"p_other": str(other), "p_before": before}).execute())


@router.post("/messages/{other}", summary="Send a message")
def send_message(other: UUID, body: MessageIn, db: UserDb):
    return _data(db.rpc("academy_message_send", {"p_other": str(other), "p_body": body.body}).execute())


@router.post("/admin/lessons/{lesson_id}/review/hide", summary="Hide a review that breaks the rules (support)")
def hide_review(lesson_id: UUID, body: HideReviewIn, db: UserDb):
    return _data(db.rpc("academy_review_hide", {"p_lesson": str(lesson_id), "p_reason": body.reason}).execute())


# -----------------------------------------------------------------------------
# Goals and Today (spec §3.5, §6)
# -----------------------------------------------------------------------------
@router.get("/today", summary="Today: next lesson, homework due, goals")
def today(db: UserDb):
    return _data(db.rpc("academy_today", {}).execute())


@router.get("/goals", summary="Your goals and their progress")
def goals(db: UserDb):
    return _data(db.rpc("academy_goals", {}).execute())


@router.post("/goals", summary="Set a goal (three at a time)")
def set_goal(body: GoalIn, db: UserDb):
    return _data(db.rpc("academy_goal_set", {"p_metric": body.metric, "p_target": body.target,
                                             "p_deadline": body.deadline.isoformat(), "p_pool": body.pool}).execute())


@router.delete("/goals/{goal_id}", summary="Drop a goal")
def drop_goal(goal_id: UUID, db: UserDb):
    return _data(db.rpc("academy_goal_drop", {"p_goal": str(goal_id)}).execute())


# -----------------------------------------------------------------------------
# Content and events (spec §3.9)
# -----------------------------------------------------------------------------
@router.get("/content", summary="Published news, guides and Go Pro, for a country")
def content(db: CallerDb, kind: Optional[str] = Query(None, pattern="^(news|guide|gopro|page)$"),
            country: Optional[str] = Query(None, pattern="^[A-Z]{2}$")):
    return _data(db.rpc("academy_content", {"p_kind": kind, "p_country": country}).execute())


@router.get("/content/{slug}", summary="One article (editors also see drafts)")
def article(slug: str, db: CallerDb):
    found = _data(db.rpc("academy_article", {"p_slug": slug}).execute())
    if not found:
        raise Refusal(404, "No such article.", code="not_found")
    return found


@router.post("/content/{article_id}/steps", summary="Tick a guide's step")
def guide_step(article_id: UUID, body: GuideStepIn, db: UserDb):
    return _data(db.rpc("academy_guide_step", {"p_article": str(article_id), "p_step": body.step,
                                               "p_done": body.done}).execute())


@router.get("/events", summary="Tournaments to play in a country")
def events(db: CallerDb, country: str = Query("NG", pattern="^[A-Z]{2}$"), past: bool = False):
    return _data(db.rpc("academy_events", {"p_country": country, "p_past": past}).execute())


@router.get("/admin/content", summary="Articles to write and review (editors)")
def admin_content(db: UserDb, status: Optional[str] = Query(None, pattern="^(draft|review|published|archived)$")):
    return _data(db.rpc("academy_articles_admin", {"p_status": status}).execute())


@router.post("/admin/content", summary="Create or change an article (editors)")
def admin_save_article(body: ArticleIn, db: UserDb):
    return _data(db.rpc("academy_article_save", {"p": body.model_dump(mode="json", exclude_none=True)}).execute())


@router.post("/admin/content/{article_id}/status", summary="Send for review, publish (a second editor), archive")
def admin_article_status(article_id: UUID, body: ArticleStatusIn, db: UserDb):
    return _data(db.rpc("academy_article_status", {"p_id": str(article_id), "p_to": body.to,
                                                   "p_note": body.note}).execute())


@router.get("/admin/events", summary="Every listed event, drafts too (editors)")
def admin_events(db: UserDb, country: str = Query("NG", pattern="^[A-Z]{2}$")):
    return _data(db.rpc("academy_events_admin", {"p_country": country}).execute())


@router.post("/admin/events", summary="Create or change an event (editors)")
def admin_save_event(body: EventIn, db: UserDb):
    return _data(db.rpc("academy_event_save", {"p": body.model_dump(mode="json", exclude_none=True)}).execute())


# -----------------------------------------------------------------------------
# The ratings desk (week 7, spec §7): index tables, the FIDE list, fair-play flags
# -----------------------------------------------------------------------------
@router.get("/admin/ratings", summary="Index table versions, the FIDE list, open flags (admin)")
def admin_ratings(db: UserDb):
    return _data(db.rpc("academy_ratings_desk", {}).execute())


@router.get("/admin/ratings/flags", summary="Fair-play flags in one status (admin)")
def admin_rating_flags(db: UserDb, status: str = Query("open", pattern="^(open|cleared|actioned)$")):
    return _data(db.rpc("academy_rating_flags", {"p_status": status}).execute())


@router.post("/admin/ratings/flags", summary="Raise a flag by hand (admin)")
def admin_raise_flag(body: FlagRaise, db: UserDb):
    return _data(db.rpc("academy_flag_raise", {"p_username": body.username, "p_pool": body.pool,
                                               "p_note": body.note}).execute())


@router.post("/admin/ratings/flags/{flag_id}", summary="Clear a flag, or say what was done (admin)")
def admin_decide_flag(flag_id: UUID, body: FlagDecision, db: UserDb):
    return _data(db.rpc("academy_flag_decide", {"p_flag": str(flag_id), "p_status": body.status,
                                                "p_note": body.note}).execute())


@router.post("/admin/ratings/recompute", summary="Recompute stale Indexes, a batch at a time (admin)")
def admin_recompute(db: UserDb, limit: int = Query(200, ge=1, le=1000)):
    return _data(db.rpc("academy_recompute_index", {"p_limit": limit}).execute())


# -----------------------------------------------------------------------------
# Launch (week 8, spec §11): the checklist, from the database and this process
# -----------------------------------------------------------------------------
WEBHOOK_URL = "https://api.ocheso.com/v1/academy/paystack/webhook"


@router.get("/admin/launch", summary="The launch checklist for a country (admin)")
def admin_launch(db: UserDb, country: str = Query("NG", pattern="^[A-Z]{2}$")):
    found = _data(db.rpc("academy_launch_check", {"p_country": country}).execute()) or {}
    mode = settings.paystack_mode
    mine = [
        {"key": "academy_enabled", "owner": "founder", "label": "ACADEMY_ENABLED on the API",
         "ok": settings.ACADEMY_ENABLED, "detail": "on" if settings.ACADEMY_ENABLED else "off"},
        {"key": "paystack_live", "owner": "founder", "label": "Paystack live keys on the API",
         "ok": mode == "live", "detail": f"the API holds a {mode} key" if mode != "off" else "no key set",
         "webhook_url": WEBHOOK_URL},
        {"key": "mail", "owner": "founder", "label": "RESEND_API_KEY set (receipts and reminders)",
         "ok": settings.mail_on, "detail": "on" if settings.mail_on else "off: mail waits in the outbox"},
    ]
    return {**found, "paystack_mode": mode, "items": mine + list(found.get("items") or [])}
