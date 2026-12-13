"""
POST /v1/inbound/resend - Resend's email.received webhook (core/inbound.py).

Signed by Resend (Svix headers) and checked before anything else. A non-2xx
makes Resend retry, so only "try again later" answers 503; anything this route
will never handle (another event, an address nobody forwards) answers 200.
"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool

import inbound
from config import settings
from db import Refusal

log = logging.getLogger("ocheso.inbound")
router = APIRouter(prefix="/v1/inbound", tags=["Inbound mail"])


@router.post("/resend", include_in_schema=False)
async def resend_inbound(request: Request):
    if not settings.inbound_on:
        # Not configured: Resend keeps the mail and retries the webhook.
        raise Refusal(503, "Inbound mail is not configured.", code="inbound_off")
    raw = await request.body()
    h = request.headers
    if not inbound.signature_ok(raw, h.get("svix-id", ""), h.get("svix-timestamp", ""),
                                h.get("svix-signature", "")):
        raise Refusal(401, "Bad signature.", code="bad_signature")
    try:
        event = json.loads(raw)
    except ValueError:
        raise Refusal(400, "Not JSON.", code="bad_request")
    data = event.get("data") or {}
    email_id = str(data.get("email_id") or "")
    if event.get("type") != "email.received" or not email_id:
        return {"ok": True, "ignored": event.get("type")}
    try:
        result = await run_in_threadpool(inbound.forward, email_id)
    except inbound.InboundError as e:
        log.warning("inbound %s: %s", email_id, e)
        raise Refusal(503, "Try again later.", code="resend_unavailable")
    return {"ok": True, **result}
