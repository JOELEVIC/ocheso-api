"""
Inbound mail: Resend receives ocheso.com's mail (MX on the apex) and keeps it
in its inbox; this sends a copy of what reaches a listed address on to a real
mailbox, e.g. admin@ocheso.com to the founder's Gmail (settings.forwards).

Resend's webhook carries only the email's id, so the email is read back from
Resend with the full-access RESEND_INBOUND_KEY - which is also what proves the
id is a real received email and not one a forged body made up. The webhook
itself is signed the Svix way (svix-id / svix-timestamp / svix-signature).

The copy goes out FROM the listed address (the only domain we may send from),
named after the original sender, with Reply-To set to the sender: replying in
Gmail answers them, not ocheso.com. Attachments are passed by Resend's own
download links, so no file passes through this function.

Retries are safe: each (email, destination) is sent with one Idempotency-Key,
which Resend honours for 24 h. A copy is never forwarded again
(X-Ocheso-Forwarded), so two mailboxes forwarding to each other can't loop.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time
from email.utils import getaddresses, parseaddr
from typing import Optional

import httpx

from config import settings

log = logging.getLogger("ocheso.inbound")

TOLERANCE_S = 5 * 60          # Svix's own window for a signed timestamp
LOOP_HEADER = "X-Ocheso-Forwarded"
TIMEOUT = 15.0
TRANSPORT: Optional[httpx.BaseTransport] = None   # tests put a MockTransport here


class InboundError(Exception):
    """Resend couldn't be asked or didn't answer: the webhook should be retried."""


def signature_ok(raw: bytes, msg_id: str, timestamp: str, signatures: str,
                 secret: Optional[str] = None, now: Optional[float] = None) -> bool:
    secret = settings.RESEND_WEBHOOK_SECRET if secret is None else secret
    if not (secret and msg_id and timestamp and signatures):
        return False
    try:
        ts = int(timestamp)
        key = base64.b64decode(secret.removeprefix("whsec_"))
    except ValueError:
        return False
    if abs((time.time() if now is None else now) - ts) > TOLERANCE_S:
        return False
    signed = f"{msg_id}.{ts}.".encode() + raw
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    for part in signatures.split():
        version, _, sig = part.partition(",")
        if version == "v1" and hmac.compare_digest(sig, expected):
            return True
    return False


def _client() -> httpx.Client:
    return httpx.Client(base_url=settings.RESEND_API_URL, timeout=TIMEOUT, transport=TRANSPORT,
                        headers={"Authorization": f"Bearer {settings.RESEND_INBOUND_KEY}"})


def _get(http: httpx.Client, path: str) -> Optional[dict]:
    try:
        r = http.get(path)
    except httpx.HTTPError as e:
        raise InboundError(f"network: {type(e).__name__}") from e
    if r.status_code == 404:
        return None
    if r.status_code >= 300:
        raise InboundError(f"resend {r.status_code}")
    return r.json()


def _addresses(*fields) -> list[str]:
    values: list[str] = []
    for f in fields:
        if isinstance(f, str):
            values.append(f)
        elif isinstance(f, list):
            values.extend(x for x in f if isinstance(x, str))
    return [a.lower() for _, a in getaddresses(values) if a]


def _header(headers, name: str) -> Optional[str]:
    if isinstance(headers, dict):
        for k, v in headers.items():
            if k.lower() == name.lower():
                return v
    if isinstance(headers, list):
        for h in headers:
            if isinstance(h, dict) and str(h.get("name", "")).lower() == name.lower():
                return h.get("value")
    return None


def forward(email_id: str) -> dict:
    """Send the received email `email_id` on to every listed destination it
    was addressed to. Returns what happened; raises InboundError to retry."""
    forwards = settings.forwards
    with _client() as http:
        email = _get(http, f"/emails/receiving/{email_id}")
        if email is None:
            return {"forwarded": [], "skipped": "unknown email"}
        if _header(email.get("headers"), LOOP_HEADER):
            return {"forwarded": [], "skipped": "already a forwarded copy"}
        recipients = _addresses(email.get("to"), email.get("cc"), email.get("bcc"),
                                email.get("received_for"))
        ours = [a for a in dict.fromkeys(recipients) if a in forwards]
        if not ours:
            return {"forwarded": [], "skipped": "not a forwarded address"}

        attachments = []
        if email.get("attachments"):
            listing = _get(http, f"/emails/receiving/{email_id}/attachments?limit=100") or {}
            for a in listing.get("data") or []:
                if a.get("download_url"):
                    attachments.append({"filename": a.get("filename") or "attachment",
                                        "path": a["download_url"]})

        sender_name, sender = parseaddr(str(email.get("from") or ""))
        reply_to = _addresses(email.get("reply_to")) or ([sender] if sender else [])
        label = (sender_name or sender or "someone").replace('"', "").replace("<", "").replace(">", "")
        sent = []
        for address in ours:
            dest = forwards[address]
            body = {
                "from": f'"{label} via Ocheso" <{address}>',
                "to": [dest],
                "subject": email.get("subject") or "(no subject)",
                "headers": {LOOP_HEADER: str(email_id)},
            }
            if reply_to:
                body["reply_to"] = reply_to
            if email.get("html"):
                body["html"] = email["html"]
            body["text"] = email.get("text") or ("" if email.get("html") else "(empty message)")
            if attachments:
                body["attachments"] = attachments
            key = hashlib.sha256(f"{email_id}>{dest}".encode()).hexdigest()
            try:
                r = http.post("/emails", json=body, headers={"Idempotency-Key": f"ocheso-fwd-{key}"})
            except httpx.HTTPError as e:
                raise InboundError(f"network: {type(e).__name__}") from e
            if r.status_code in (400, 403, 409, 422):
                # Resend refuses this copy and would again: say so, don't retry forever.
                # The original stays in Resend's inbox either way.
                log.warning("inbound %s to %s refused: %s %s", email_id, address, r.status_code, r.text[:200])
                continue
            if r.status_code >= 300:
                raise InboundError(f"resend {r.status_code}")
            sent.append(address)
        return {"forwarded": sent}
