"""
Mail: invitations and organiser notices, sent through Resend.

The database decides WHAT to send and WHEN (unsent tournament_invites, and
private.mail_outbox rows from invite_org_member, the autopilot's postponements
and disabled webhooks); this module only renders and delivers. The autopilot
tick (autopilot.py) takes a batch with `sys-mail-batch` - each row held for two
minutes - turns it into messages (`from_batch`), sends them (`send_outbox`)
and reports back with `sys-mail-done` (`to_done`). A crash in between leaves
rows whose hold simply lapses, to be sent on a later tick.

Without RESEND_API_KEY and MAIL_FROM nothing is sent and nothing pretends to
be: the tick skips mail, rows stay queued, and GET /health says "mail: off".

Each message is
    {id, to, template, locale: en|fr|both, data: {...}}
and each result
    {id, ok, provider_id?, error?, permanent?}
(`permanent`: retrying will not help - a template this API does not know, a
message that cannot be rendered, an address Resend refuses). Only successes
and permanent failures are reported to the database; anything else (Resend
down, a key being rotated, a rate limit) is left for the hold to lapse.

Copy follows docs/OCHESO_PLATFORMS.md F4: plain, no hype. The invitation never
says whether the address already has an account - the organiser cannot learn
that from Ocheso, so the email cannot hint at it either.
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
from datetime import timezone
from email.utils import formataddr, parseaddr
from typing import Any, Optional
from urllib.parse import quote, urlencode, urlsplit, urlunsplit, parse_qsl
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from config import settings
from db import ts

log = logging.getLogger("ocheso.mail")

EMAIL = re.compile(r"^[^@\s<>(),;:\"]{1,64}@[^@\s<>(),;:\"]+\.[^@\s<>(),;:\"]{2,}$")
BATCH_MAX = 100  # Resend's batch limit
# A partner page for "I'm in": an https origin and a plain path - the same
# rules as private.plain_path in db/platforms.sql, held again here so a row
# that somehow got past the database still cannot leave the partner's origin.
PARTNER_ORIGIN = re.compile(r"^https://[a-z0-9.-]+(:[0-9]{1,5})?$")
PLAIN_PATH = re.compile(r"^/[A-Za-z0-9._~!$&*+,;=:@%/-]{0,299}$")
_UNPLAIN = re.compile(r"//|(^|/)\.\.?(/|$)|%(2f|5c|2e)", re.IGNORECASE)

_DAYS = {"en": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
         "fr": ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."]}
_MONTHS = {"en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
           "fr": ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]}
_GAMES = {
    "en": {"chess": "Chess", "international": "Checkers (international)", "brazilian": "Checkers (Brazilian)"},
    "fr": {"chess": "Échecs", "international": "Dames internationales", "brazilian": "Dames brésiliennes"},
}
_FORMATS = {
    "en": {"swiss": "Swiss", "round_robin": "Round robin", "knockout": "Knockout", "arena": "Arena"},
    "fr": {"swiss": "Système suisse", "round_robin": "Toutes rondes", "knockout": "Élimination directe",
           "arena": "Arène"},
}

COPY = {
    "en": {
        "subject": "You're invited: {title}, {when}",
        "heading": "You're invited to {title}",
        "lead": "{org} invited you to play in {title}.",
        "what": "What",
        "when": "When",
        "note": "A note from {org}",
        "button": "I'm in, open the tournament",
        "signin": "Sign in with this address ({masked}). You'll get a 6-digit code, no password.",
        "footer": "You're receiving this because {org} added this address to {title}. If it wasn't meant for "
                  "you, ignore this email: nothing happens unless you sign in.",
        "link": "Or open this link: {url}",
    },
    "fr": {
        "subject": "Invitation : {title}, {when}",
        "heading": "Vous êtes invité(e) à {title}",
        "lead": "{org} vous invite à jouer dans {title}.",
        "what": "Quoi",
        "when": "Quand",
        "note": "Un mot de {org}",
        "button": "J'y vais, ouvrir le tournoi",
        "signin": "Connectez-vous avec cette adresse ({masked}). Vous recevrez un code à 6 chiffres, "
                  "sans mot de passe.",
        "footer": "Vous recevez ce message parce que {org} a ajouté cette adresse à {title}. Si ce n'est pas "
                  "vous, ignorez-le : rien ne se passe tant que vous ne vous connectez pas.",
        "link": "Ou ouvrez ce lien : {url}",
    },
}


class Unrenderable(ValueError):
    pass


# -----------------------------------------------------------------------------
# Small pieces
# -----------------------------------------------------------------------------
def mask(email: str) -> str:
    """am•••@gmail.com - enough for the owner to recognise, not enough to copy."""
    local, _, domain = (email or "").partition("@")
    if not domain:
        return "•••"
    keep = local[:2] if len(local) > 2 else local[:1]
    return f"{keep}•••@{domain}"


def when(starts_at: Any, tz: Optional[str], locale: str) -> str:
    """'Fri 31 Oct, 19:00' / 'ven. 31 oct., 19:00' in the organiser's timezone."""
    at = ts(starts_at)
    if at is None:
        return ""
    zone = ""
    try:
        at = at.astimezone(ZoneInfo(tz)) if tz else at.astimezone(timezone.utc)
    except (ZoneInfoNotFoundError, ValueError):
        at, tz = at.astimezone(timezone.utc), None
    if not tz:
        zone = " UTC"  # a personal event has no organisation, so no timezone of its own
    lang = "fr" if locale == "fr" else "en"
    return f"{_DAYS[lang][at.weekday()]} {at.day} {_MONTHS[lang][at.month - 1]}, {at:%H:%M}{zone}"


def what(data: dict, locale: str) -> str:
    lang = "fr" if locale == "fr" else "en"
    game = (data.get("variant") or "international") if data.get("game") == "checkers" else "chess"
    parts = [_GAMES[lang].get(game, ""), _FORMATS[lang].get(data.get("format") or "", "")]
    base, inc = data.get("clock_base_s"), data.get("clock_increment_s")
    if base:
        base = int(base)
        parts.append(f"{base // 60 if base % 60 == 0 else str(base) + 's'}+{int(inc or 0)}")
    return " · ".join(p for p in parts if p)


def _with_param(url: str, key: str, value: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != key] + [(key, value)]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def partner_page(install: Optional[dict]) -> Optional[str]:
    """origin + path of an install sys-mail-batch chose, or None. The
    database hands one over only for an origin on the organisation's own
    allowed list; this refuses anything that is not an https origin with a
    plain path, and a bare origin too - the partner's home page has no embed
    to take the invitation, so the hosted page is the better link."""
    install = install or {}
    origin, path = (install.get("origin") or "").rstrip("/"), install.get("path") or ""
    if not PARTNER_ORIGIN.fullmatch(origin) or not PLAIN_PATH.fullmatch(path) or _UNPLAIN.search(path):
        return None
    return origin + path


def invite_url(data: dict) -> str:
    """Where "I'm in" goes (spec F4): the partner's own page when the embed
    was seen installed there - on an origin the organiser listed, see
    partner_page - else the branded hosted page, else - for a personal
    tournament - the console's invite page. On the partner's page the link
    names the event too (ocheso_t), so the loader hands the invitation to that
    event's widget: the page seen last may carry others."""
    token, slug = data["token"], data["slug"]
    partner = data.get("partner_url")
    if partner and re.fullmatch(r"https://[^\s\"'<>()]+", partner):
        return _with_param(_with_param(partner, "ocheso_invite", token), "ocheso_t", slug)
    org = (data.get("org") or {}).get("slug")
    if org:
        return f"{settings.SITE_URL}/o/{quote(org)}/{quote(slug)}?invite={token}"
    return f"{settings.SITE_URL}/invite/{quote(slug)}?e={token}"


def sender(org_name: Optional[str]) -> str:
    """"Yoursite via Ocheso" <the configured address>. The display name is
    cleaned of anything that could break out of the header."""
    configured_name, address = parseaddr(settings.MAIL_FROM)
    if not org_name:
        return formataddr((configured_name or "Ocheso", address))
    clean = re.sub(r"[\r\n\"<>,;:\\]", "", org_name).strip()[:60] or "Ocheso"
    return formataddr((f"{clean} via Ocheso", address))


def _esc(text: Any) -> str:
    return html.escape(str(text or ""), quote=True)


def _note_html(note: str) -> str:
    return "<br>".join(_esc(line) for line in note.strip().splitlines())


# -----------------------------------------------------------------------------
# Templates
# -----------------------------------------------------------------------------
def _invite_block(lang: str, data: dict, to: str, url: str) -> tuple[str, str]:
    c = COPY[lang]
    org = (data.get("org") or {}).get("name") or data.get("inviter_name") or "An organiser"
    title = data.get("title") or ""
    w = when(data.get("starts_at"), data.get("timezone"), lang)
    note = (data.get("note") or "").strip()
    rows_html = (
        f'<p style="margin:0 0 4px;color:#6b7280;font-size:13px">{_esc(c["what"])}</p>'
        f'<p style="margin:0 0 12px">{_esc(what(data, lang))}</p>'
        f'<p style="margin:0 0 4px;color:#6b7280;font-size:13px">{_esc(c["when"])}</p>'
        f'<p style="margin:0 0 16px">{_esc(w)}{" (" + _esc(data.get("timezone")) + ")" if data.get("timezone") else ""}</p>'
    )
    note_html = (
        f'<p style="margin:0 0 4px;color:#6b7280;font-size:13px">{_esc(c["note"].format(org=org))}</p>'
        f'<blockquote style="margin:0 0 16px;padding:8px 12px;border-left:3px solid #e5e7eb">{_note_html(note)}</blockquote>'
        if note else ""
    )
    block = (
        f'<h1 style="font-size:20px;margin:0 0 12px">{_esc(c["heading"].format(title=title))}</h1>'
        f'<p style="margin:0 0 16px">{_esc(c["lead"].format(org=org, title=title))}</p>'
        f"{rows_html}{note_html}"
        f'<p style="margin:0 0 16px"><a href="{_esc(url)}" style="display:inline-block;background:#2f55e0;'
        f'color:#fff;text-decoration:none;padding:12px 18px;border-radius:10px;font-weight:600">'
        f'{_esc(c["button"])}</a></p>'
        f'<p style="margin:0 0 8px;font-size:14px">{_esc(c["signin"].format(masked=mask(to)))}</p>'
        f'<p style="margin:0 0 16px;font-size:12px;color:#6b7280;word-break:break-all">'
        f'{_esc(c["link"].format(url=url))}</p>'
        f'<p style="margin:0;font-size:12px;color:#6b7280">{_esc(c["footer"].format(org=org, title=title))}</p>'
    )
    text = "\n\n".join(p for p in [
        c["heading"].format(title=title),
        c["lead"].format(org=org, title=title),
        f'{c["what"]}: {what(data, lang)}',
        f'{c["when"]}: {w}' + (f' ({data["timezone"]})' if data.get("timezone") else ""),
        f'{c["note"].format(org=org)}:\n{note}' if note else "",
        f'{c["button"]}: {url}',
        c["signin"].format(masked=mask(to)),
        c["footer"].format(org=org, title=title),
    ] if p)
    return block, text


def render_invite(to: str, locale: str, data: dict) -> dict:
    """An invitation to a tournament, in its language; "both" sends one email
    with English first and French second."""
    for need in ("token", "slug", "title"):
        if not data.get(need):
            raise Unrenderable(f"invite without {need}")
    url = invite_url(data)
    langs = ["en", "fr"] if locale == "both" else ["fr" if locale == "fr" else "en"]
    blocks = [_invite_block(lang, data, to, url) for lang in langs]
    subjects = [COPY[lang]["subject"].format(title=data["title"], when=when(data.get("starts_at"), data.get("timezone"), lang))
                for lang in langs]
    html_body = '<hr style="border:0;border-top:1px solid #e5e7eb;margin:24px 0">'.join(b for b, _ in blocks)
    return {
        "subject": " / ".join(subjects)[:200],
        "html": _page(html_body, "fr" if langs == ["fr"] else "en"),
        "text": "\n\n---\n\n".join(t for _, t in blocks),
        "org": (data.get("org") or {}).get("name"),
        "reply_to": (data.get("org") or {}).get("support_email"),
    }


def _notice(subject: str, lines: list[str], link: Optional[tuple[str, str]] = None, org: Optional[str] = None,
            reply_to: Optional[str] = None, french: Optional[list[str]] = None) -> dict:
    body = "".join(f'<p style="margin:0 0 12px">{_esc(line)}</p>' for line in lines)
    if link:
        body += (f'<p style="margin:0 0 12px"><a href="{_esc(link[1])}" style="color:#2f55e0">{_esc(link[0])}</a></p>')
    text = "\n\n".join(lines + ([f"{link[0]}: {link[1]}"] if link else []) + (french or []))
    if french:
        body += '<div lang="fr" style="margin-top:20px;padding-top:16px;border-top:1px solid #dcdcd6">' + "".join(
            f'<p style="margin:0 0 12px">{_esc(line)}</p>' for line in french) + "</div>"
    return {"subject": subject[:200], "html": _page(body, "en"), "text": text, "org": org, "reply_to": reply_to}


def render(message: dict) -> dict:
    """{subject, html, text, org, reply_to} for one outbox message."""
    template, data = message.get("template"), message.get("data") or {}
    to, locale = message.get("to") or "", message.get("locale") or "en"
    org = data.get("org") or {}
    if template == "invite":
        return render_invite(to, locale, data)
    if template == "org_invite":
        # Joining a team takes a yes (db/platforms.sql claim_invites): the link
        # is the invitation page, which shows the team and accepts it with
        # the token, rather than Studio, which signing in alone never joins.
        name = org.get("name") or "an organisation"
        if not data.get("token"):
            raise Unrenderable("org invite without token")
        link = f"{settings.SITE_URL}/invite/{quote(org.get('slug') or 'team')}?e={quote(data['token'])}"
        return _notice(
            f"Join {name} on Ocheso",
            [f"{data.get('inviter_name') or 'An admin'} invited you to {name}'s team on Ocheso as {data.get('role') or 'staff'}.",
             f"Open the invitation and accept it with this address ({mask(to)}). You'll get a 6-digit code, no password. "
             "If you don't, nothing happens."],
            ("Open the invitation", link), org.get("name"), org.get("support_email"),
        )
    if template == "account_deleted":
        return _notice(
            "Your Ocheso account is deleted",
            ["Your Ocheso account and what was in it are deleted: your name, username, training, linked ratings and messages.",
             "Games you played against other people stay, under \"Deleted player\". Records of payments stay for as long as the law asks.",
             "If this wasn't you, reply to this email today."])
    if template == "postponed":
        have = (f" ({data['approved']} of {data['min_players']} players)"
                if data.get("approved") is not None and data.get("min_players") else "")
        return _notice(
            f"{data.get('title') or 'Your tournament'} was postponed",
            [data.get("note") or f"Not enough players had entered at the start time{have}, so the autopilot postponed it.",
             f"New start: {when(data.get('starts_at'), data.get('timezone') or org.get('timezone'), 'en')}."],
            ("Open the tournament", f"{settings.SITE_URL}/tournaments/{quote(data.get('slug') or '')}/manage"),
            org.get("name"),
        )
    if template == "stalled":
        return _notice(
            f"Autopilot needs a hand: {data.get('title') or 'your tournament'}",
            [f"The autopilot can't continue: {data.get('reason') or 'see the tournament page'}.",
             "It will try again in five minutes. You can also pair or start the round yourself."],
            ("Open the tournament", f"{settings.SITE_URL}/tournaments/{quote(data.get('slug') or '')}/manage"),
            org.get("name"),
        )
    if template == "webhook_disabled":
        return _notice(
            "A webhook endpoint was switched off",
            [f"Deliveries to {data.get('url') or 'your endpoint'} kept failing, so it has been disabled.",
             f"Reason: {data.get('reason') or 'repeated failures'}. Fix the endpoint, then switch it back on in Studio."],
            ("Open Developers", f"{settings.SITE_URL}/studio/{quote(org.get('slug') or '')}/developers"),
            org.get("name"),
        )
    if template.startswith("academy_"):
        return _academy(template, data)
    if template.startswith("train_"):
        return _train(template, data)
    raise Unrenderable(f"unknown template {template!r}")


def naira(minor: Any, currency: str = "NGN") -> str:
    """₦8,000 or ₦8,000.50, from kobo."""
    try:
        amount = int(minor) / 100
    except (TypeError, ValueError):
        raise Unrenderable("amount missing") from None
    if currency == "XAF":
        return f"{amount:,.0f} FCFA"
    sign = "₦" if currency == "NGN" else f"{currency} "
    return f"{sign}{amount:,.0f}" if amount == int(amount) else f"{sign}{amount:,.2f}"


_LONG = {"en": ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
                "December"],
         "fr": ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre",
                "décembre"]}


def _day(at: Any, locale: str) -> str:
    """27 January 2027, by the clock in Cameroon: a pass has no time zone of its own."""
    t = ts(at)
    if t is None:
        raise Unrenderable("no date")
    t = t.astimezone(ZoneInfo("Africa/Douala"))
    return f"{'1er' if locale == 'fr' and t.day == 1 else t.day} {_LONG[locale][t.month - 1]} {t.year}"


def _count(n: Any, locale: str = "en") -> str:
    n = int(n)
    return f"{n} {'day' if locale == 'en' else 'jour'}{'' if n == 1 else 's'}"


def _train(template: str, data: dict) -> dict:
    """Bundles (db/train.sql): the receipt, and the end of a pass. Customers who
    paid in francs get the French too. Nobody is told to hurry: a pass that
    ends costs nothing, and buying early only adds to its end."""
    name = data.get("name") or "your bundle"
    fr = data.get("currency") == "XAF"
    account = ("Your account", f"{settings.SITE_URL}/account")
    again = ("See the bundles", f"{settings.SITE_URL}/train/bundles" + (f"#{quote(data['bundle'])}" if data.get("bundle") else ""))
    if template == "train_paid":
        amount, days, moved = naira(data.get("amount_minor"), data.get("currency") or "NGN"), data.get("days"), data.get("moved") or []
        length, duree = ("a year", "un an") if days == 365 else (_count(days), _count(days, "fr"))
        ref = data.get("reference") or "-"
        lines = [f"Thank you. You paid {amount} for {name}, {length}. It is open now and runs until {_day(data.get('ends_at'), 'en')}."]
        french = [f"Merci. Vous avez payé {amount.replace(',', ' ')} pour la formule {name}, {duree}. C'est ouvert, jusqu'au {_day(data.get('ends_at'), 'fr')}."]
        for m in moved:
            lines.append(f"The {_count(m['days'])} you had left on {m['name']} became {int(m['gives'])} more of {name}.")
            french.append(f"Les {_count(m['days'], 'fr')} qui vous restaient sur {m['name']} sont devenus "
                          f"{_count(m['gives'], 'fr')} de plus sur {name}.")
        lines += ["It ends by itself and never renews. You have 15 days to change your mind and get your money back, until you play a "
                  "level it opened.", f"Payment reference: {ref}. Keep this email as your receipt."]
        french += ["Rien ne se renouvelle. Vous avez 15 jours pour changer d'avis et être remboursé, tant que vous n'avez pas joué un "
                   "niveau ouvert par cette formule.", f"Référence du paiement : {ref}. Gardez cet e-mail comme reçu."]
        return _notice(f"Your receipt: {name}, {length}", lines, account, french=french if fr else None)
    if template == "train_ending":
        return _notice(
            f"Your {name} bundle ends on {_day(data.get('ends_at'), 'en')}",
            [f"Your {name} bundle on Ocheso runs until {_day(data.get('ends_at'), 'en')}. It then ends by itself, and nothing is charged.",
             "Your results and streak stay, and levels 1 to 3 of every exercise stay open.",
             "If you want to carry on, buy it again whenever you like. More time is added to the end, so you lose nothing by doing it early."],
            again, french=[
                f"Votre formule {name} sur Ocheso court jusqu'au {_day(data.get('ends_at'), 'fr')}. Elle s'arrête ensuite toute seule, sans rien vous coûter.",
                "Vos résultats restent, et les niveaux 1 à 3 de chaque exercice restent ouverts. Si vous reprenez avant la fin, "
                "le temps s'ajoute à ce qui reste."] if fr else None)
    if template == "train_ended":
        return _notice(
            f"Your {name} bundle has ended",
            [f"Your {name} bundle on Ocheso ended on {_day(data.get('ends_at'), 'en')}. Nothing was charged.",
             "Your results and streak are kept, and levels 1 to 3 of every exercise stay open. If you take it again, you go on from the "
             "level you reached."],
            again, french=[
                f"Votre formule {name} sur Ocheso s'est arrêtée le {_day(data.get('ends_at'), 'fr')}. Rien ne vous a été facturé.",
                "Vos résultats sont gardés, et les niveaux 1 à 3 de chaque exercice restent ouverts. Si vous la reprenez, vous "
                "continuez au niveau atteint."] if fr else None)
    raise Unrenderable(f"unknown template {template!r}")


def _academy(template: str, data: dict) -> dict:
    """Ocheso Academy (docs/OCHESO_ACADEMY_SPEC.md §5): times in the reader's
    own zone, nothing but what they need, and a link to My lessons."""
    lessons = ("My lessons", f"{settings.SITE_URL}/academy/lessons")
    other = data.get("with") or "your coach"
    kind = "trial lesson" if data.get("kind") == "trial" else "lesson"
    at = when(data.get("starts_at"), data.get("timezone"), "en") if data.get("starts_at") else ""
    mins = data.get("minutes")
    if template == "academy_booked":
        if data.get("role") == "coach":
            return _notice(f"New {kind}: {other}, {at}",
                           [f"{other} booked a {mins}-minute {kind} with you for {at}.",
                            "Add the video link in My lessons before you start; your student sees it 15 minutes before."],
                           lessons, "Ocheso Academy")
        return _notice(f"Booked: {kind} with {other}, {at}",
                       [f"Your {mins}-minute {kind} with {other} is booked for {at}.",
                        f"You paid {naira(data.get('price_minor'), data.get('currency') or 'NGN')}. "
                        "Cancel at least 24 hours before and it comes back to you as credit.",
                        "The video link appears in My lessons 15 minutes before you start."],
                       lessons, "Ocheso Academy")
    if template == "academy_reminder":
        soon = "in an hour" if data.get("lead") == "1h" else "tomorrow"
        lines = [f"Your {mins}-minute {kind} with {other} is {soon}: {at}."]
        if data.get("role") == "coach" and not data.get("has_link"):
            lines.append("You haven't added the video link yet. Add it in My lessons so your student can join.")
        elif data.get("lead") == "1h":
            lines.append("The link to join is in My lessons from 15 minutes before.")
        return _notice(f"{kind.capitalize()} {soon}: {at}", lines, lessons, "Ocheso Academy")
    if template == "academy_payout":
        amount = naira(data.get("amount_minor"), data.get("currency") or "NGN")
        if data.get("status") in ("failed", "reversed"):
            return _notice(f"Your payout of {amount} didn't arrive",
                           [f"Your bank {'reversed' if data.get('status') == 'reversed' else 'refused'} the transfer of "
                            f"{amount}. The money is back in your Ocheso balance and nothing is lost.",
                            "Check your payout account in Coach Studio. We'll send it again with the next weekly payout. "
                            f"Reference: {data.get('reference') or '-'}."],
                           ("Coach Studio", f"{settings.SITE_URL}/academy/coach"), "Ocheso Academy")
        return _notice(f"{amount} is on its way to your bank",
                       [f"We've sent your Ocheso Academy earnings of {amount} to your bank account.",
                        "Most banks show it within a few hours. "
                        f"Reference: {data.get('reference') or '-'}."],
                       ("Coach Studio", f"{settings.SITE_URL}/academy/coach"), "Ocheso Academy")
    if template == "academy_homework":
        what = {"study": "something to study", "play_rated": "rated games to play",
                "position": "a position to solve"}.get(data.get("kind"), "homework")
        due = when(data.get("due_at"), data.get("timezone"), "en") if data.get("due_at") else ""
        return _notice(f"Homework from {data.get('with') or 'your coach'}",
                       [f"{data.get('with') or 'Your coach'} set you {what}" + (f", due {due}." if due else "."),
                        "It's in My lessons, with the lesson it goes with."],
                       lessons, "Ocheso Academy")
    if template == "academy_goal":
        metric = {"index": "Ocheso Index", "ocheso_rating": "Ocheso rating", "fide_rating": "FIDE rating",
                  "level": "level", "first_fide_rating": "first FIDE rating"}.get(data.get("metric"), "goal")
        if data.get("metric") == "first_fide_rating":
            head, line = "You have a FIDE rating", "Your first FIDE rating is on the list. That was your goal, and you reached it."
        else:
            pool = f" {data['pool']}" if data.get("pool") else ""
            head = f"Goal reached: {metric}{pool} {data.get('target')}"
            line = f"You set out to reach {data.get('target')} and you're at {data.get('value')}"
            if data.get("baseline"):
                line += f", up from {data['baseline']}"
            line += f" in {data['days']} days." if data.get("days") else "."
        return _notice(head, [line, "Set the next one while it's fresh."],
                       ("Your goals", f"{settings.SITE_URL}/academy/goals"), "Ocheso Academy")
    if template == "academy_refund":
        amount = naira(data.get("amount_minor"), data.get("currency") or "NGN")
        if data.get("for") == "bundle" and data.get("to") == "card":
            return _notice(f"Refund of {amount} sent",
                           [f"We've sent back the {amount} you paid for your bundle, the way you paid it.",
                            f"Payment reference: {data.get('reference') or '-'}."],
                           ("Your account", f"{settings.SITE_URL}/account"))
        if data.get("to") == "card":
            return _notice(f"Refund of {amount} confirmed",
                           [f"We've refunded {amount} to the card or account you paid with.",
                            "Banks usually show it within 5 to 10 working days. "
                            f"Payment reference: {data.get('reference') or '-'}."],
                           lessons, "Ocheso Academy")
        return _notice(f"{amount} is now your Ocheso credit",
                       [f"The refund to your card didn't go through, so {amount} is now credit on your account.",
                        "It's ready to use for your next lesson, and it doesn't expire."],
                       lessons, "Ocheso Academy")
    if template == "academy_cancelled":
        price = naira(data.get("price_minor"), data.get("currency") or "NGN")
        by_me = data.get("by") == data.get("role")
        if data.get("role") == "student":
            head = f"Cancelled: {kind} with {other}, {at}"
            first = ("You cancelled" if by_me else f"{other} cancelled") + f" your {mins}-minute {kind} on {at}."
            money_line = (f"The full {price} is back as credit on your account, ready for your next lesson."
                          if data.get("refund") == "credit" else
                          "It was less than 24 hours before the lesson, so the coach is paid as booked.")
        else:
            head = f"Cancelled: {kind} with {other}, {at}"
            first = ("You cancelled" if by_me else f"{other} cancelled") + f" the {mins}-minute {kind} on {at}."
            if data.get("by") == "coach":
                money_line = "Your student gets the full price back as credit. Three cancellations in 30 days pause your listing."
            elif data.get("refund") == "credit":
                money_line = "It was more than 24 hours ahead, so your student gets the price back as credit."
            else:
                money_line = "It was less than 24 hours ahead, so you're paid for it as booked."
        return _notice(head, [first, money_line, "The time is free again."], lessons, "Ocheso Academy")
    if template == "academy_noshow":
        return _notice(f"Reported as a no-show: {kind} on {at}",
                       [f"{other} reported that you didn't come to the {mins}-minute {kind} on {at}.",
                        "If you were there, dispute it in My lessons within 24 hours of the lesson's end. "
                        "Otherwise the money moves as reported."],
                       lessons, "Ocheso Academy")
    if template == "academy_dispute":
        if data.get("stage") == "raised":
            return _notice(f"In dispute: {kind} with {other}, {at}",
                           [f"The {mins}-minute {kind} on {at} is in dispute. The money stays held until our support "
                            "team decides, usually within two working days.",
                            "You'll get an email with the decision."],
                           lessons, "Ocheso Academy")
        outcome = str(data.get("outcome") or "")
        if outcome == "release":
            said = "it was released to the coach"
        elif outcome == "refund":
            said = "the full price went back to the student as credit"
        elif outcome == "refund_card":
            said = "the full price was refunded to the student's card"
        elif outcome.startswith("split:"):
            try:
                pct = int(outcome.split(":", 1)[1]) / 100
                said = f"it was split: {pct:g}% back to the student as credit, the rest to the coach"
            except ValueError:
                said = "it was split between the student and the coach"
        else:
            said = "it was settled"
        return _notice(f"Dispute decided: {kind} on {at}",
                       [f"Our support team decided the dispute about the {kind} on {at}: {said}.",
                        "If something is still wrong, reply to this email."],
                       lessons, "Ocheso Academy")
    if template == "academy_slot_lost":
        amount = naira(data.get("amount_minor"), data.get("currency") or "NGN")
        return _notice(f"Your payment of {amount} is now credit",
                       [f"Your payment of {amount} came through after the 15-minute hold on the time had ended, "
                        "and the time was no longer free.",
                        "The full amount is credit on your account. Use it to book any coach, or the same coach at "
                        f"another time. Payment reference: {data.get('reference') or '-'}."],
                       ("Find a time", f"{settings.SITE_URL}/academy/coaches"), "Ocheso Academy")
    if template == "academy_coach":
        studio = ("Coach Studio", f"{settings.SITE_URL}/academy/coach")
        note = (data.get("note") or "").strip()
        ev = data.get("event")
        if ev == "listed":
            return _notice("You're listed on Ocheso Academy",
                           ["Your coach profile is live. Students can find you, book and pay.",
                            "Share your invite link from Coach Studio: students who join through it pay a lower "
                            "commission on your lessons."], studio, "Ocheso Academy")
        if ev == "id_passed":
            line = ("Your ID check passed and your sample lesson was approved. We'll list you as soon as "
                    "everything on your checklist is done." if data.get("sample_ok") else
                    "Your ID check passed. Next, a reviewer watches your sample lesson.")
            return _notice("Your ID check passed", [line], studio, "Ocheso Academy")
        if ev in ("id_failed", "sample_failed"):
            what = "ID document" if ev == "id_failed" else "sample lesson"
            return _notice(f"Your {what} needs another look",
                           [f"A reviewer sent your {what} back." + (f" Their note: {note}" if note else ""),
                            "Fix it in Coach Studio and send your application again."], studio, "Ocheso Academy")
        if ev == "paused":
            return _notice("Your coach listing is paused",
                           ["Students can't book you for now." + (f" Reason: {note}" if note else ""),
                            "Lessons already booked go ahead. Reply to this email to talk to us."],
                           studio, "Ocheso Academy")
        if ev == "removed":
            return _notice("Your coach listing was removed",
                           ["You're no longer listed as a coach on Ocheso Academy." + (f" Reason: {note}" if note else ""),
                            "Money you're owed is still paid out as usual. Reply to this email if you think this is a mistake."],
                           studio, "Ocheso Academy")
        raise Unrenderable(f"unknown coach event {ev!r}")
    if template == "academy_fide":
        ratings = ("Your ratings", f"{settings.SITE_URL}/academy/ratings")
        note = (data.get("note") or "").strip()
        if data.get("ok"):
            return _notice("Your FIDE rating is verified",
                           [f"FIDE ID {data.get('fide_id') or ''} is now verified as yours, and it counts towards your "
                            "Ocheso Index."], ratings, "Ocheso Academy")
        return _notice("We couldn't verify your FIDE ID",
                       [f"A reviewer couldn't confirm that FIDE ID {data.get('fide_id') or ''} is yours."
                        + (f" Their note: {note}" if note else ""),
                        "You can remove the claim and try again with a clearer ID document."],
                       ratings, "Ocheso Academy")
    raise Unrenderable(f"unknown template {template!r}")


def _page(body: str, lang: str) -> str:
    return (
        f'<!doctype html><html lang="{lang}"><body style="margin:0;padding:24px;background:#f5f7fa">'
        f'<div style="max-width:560px;margin:0 auto;background:#fff;border-radius:12px;padding:24px;'
        f'font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#0e0f12;line-height:1.5">'
        f"{body}</div></body></html>"
    )


# -----------------------------------------------------------------------------
# The database's batch, in and out
# -----------------------------------------------------------------------------
def _invite_message(i: dict) -> dict:
    """A tournament_invites row as sys-mail-batch hands it over."""
    t = i.get("tournament") or {}
    org = i.get("org") or None
    partner = partner_page(i.get("install"))
    clock = t.get("clock") or {}
    return {
        "id": f"invite:{i['id']}",
        # Which send of this invite it is (resend_invite and re-adding count
        # up), so the idempotency key is new for a new send - see _post_batch.
        "attempt": int(i.get("resends") or 0),
        "to": i.get("to"),
        "template": "invite",
        "locale": i.get("language") or "en",
        "data": {
            "token": i.get("token"), "slug": t.get("slug"), "title": t.get("title"), "starts_at": t.get("starts_at"),
            "timezone": (org or {}).get("timezone"), "game": t.get("game"), "variant": t.get("variant"),
            "format": t.get("format"), "clock_base_s": clock.get("base_s"), "clock_increment_s": clock.get("inc_s"),
            "org": org, "note": i.get("note"), "partner_url": partner, "inviter_name": i.get("invited_by"),
        },
    }


def _outbox_message(m: dict) -> dict:
    """A private.mail_outbox row: kind 'org-invite' | 'postponed' |
    'webhook-disabled' -> the template of the same name."""
    data = dict(m.get("data") or {})
    if m.get("org") and not data.get("org"):
        data["org"] = m["org"]
    elif m.get("org"):
        data["org"] = {**m["org"], **data["org"]}
    if data.get("invited_by") and not data.get("inviter_name"):
        data["inviter_name"] = data["invited_by"]
    return {"id": f"outbox:{m['id']}", "to": m.get("to"), "template": (m.get("kind") or "").replace("-", "_"),
            "locale": "en", "data": data}


def from_batch(batch: dict) -> list[dict]:
    """sys-mail-batch's {invites, outbox} as messages for send_outbox."""
    if isinstance(batch, list):  # already messages
        return batch
    return [_invite_message(i) for i in batch.get("invites") or []] + \
        [_outbox_message(m) for m in batch.get("outbox") or []]


def to_done(results: list[dict]) -> dict:
    """send_outbox's results as sys-mail-done {invites, outbox}: successes and
    permanent failures only."""
    out: dict[str, list] = {"invites": [], "outbox": []}
    for r in results:
        if not (r.get("ok") or r.get("permanent")):
            continue
        kind, _, raw = str(r["id"]).partition(":")
        entry = {"id": int(raw) if kind == "outbox" and raw.isdigit() else raw, "ok": bool(r.get("ok"))}
        if r.get("error"):
            entry["error"] = r["error"]
        if kind in ("invite", "outbox"):
            out["invites" if kind == "invite" else "outbox"].append(entry)
    return out


# -----------------------------------------------------------------------------
# Delivery
# -----------------------------------------------------------------------------
def send_outbox(batch: list[dict], client: Optional[httpx.Client] = None) -> list[dict]:
    """Render and send a batch from the outbox; one result per message."""
    results: dict[Any, dict] = {}
    ready: list[tuple[dict, dict]] = []
    for m in batch:
        to = (m.get("to") or "").strip()
        if not EMAIL.fullmatch(to) or len(to) > 254:
            results[m["id"]] = {"id": m["id"], "ok": False, "error": "invalid address", "permanent": True}
            continue
        try:
            r = render(m)
        except (Unrenderable, KeyError, TypeError, ValueError) as e:
            results[m["id"]] = {"id": m["id"], "ok": False, "error": f"render: {e}", "permanent": True}
            continue
        email = {"from": sender(r.get("org")), "to": [to], "subject": r["subject"], "html": r["html"], "text": r["text"]}
        if r.get("reply_to") and EMAIL.fullmatch(r["reply_to"]):
            email["reply_to"] = r["reply_to"]
        ready.append((m, email))
    for i in range(0, len(ready), BATCH_MAX):
        chunk = ready[i:i + BATCH_MAX]
        for res in _post_batch(chunk, client):
            results[res["id"]] = res
    return [results[m["id"]] for m in batch if m["id"] in results]


def idempotency_key(messages: list[dict]) -> str:
    """Resend keeps idempotency keys for 24 h: the same SEND of the same rows
    twice (a tick that died after sending, before sys-mail-done) is delivered
    once. Each message's `attempt` is in it - an invite's resend count - so a
    resend, or the address added again, is a new send with a new key; with
    the row id alone Resend would answer the cached success and deliver
    nothing, and the invite would be marked sent all the same."""
    parts = sorted(f"{m['id']}#{int(m.get('attempt') or 0)}" for m in messages)
    return hashlib.sha256(",".join(parts).encode()).hexdigest()


def _post_batch(chunk: list[tuple[dict, dict]], client: Optional[httpx.Client]) -> list[dict]:
    ids = [m["id"] for m, _ in chunk]
    key = idempotency_key([m for m, _ in chunk])
    headers = {
        "Authorization": f"Bearer {settings.RESEND_API_KEY}",
        "Content-Type": "application/json",
        "Idempotency-Key": f"ocheso-mail-{key}",
        # One bad address refuses only itself, not the whole batch.
        "x-batch-validation": "permissive",
    }
    own = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.post(f"{settings.RESEND_API_URL}/emails/batch", headers=headers, json=[e for _, e in chunk])
    except httpx.HTTPError as e:
        return [{"id": i, "ok": False, "error": f"network: {type(e).__name__}"} for i in ids]
    finally:
        if own:
            http.close()
    if resp.status_code >= 300:
        # 400/422: Resend refused what was sent, and would again. 401/403
        # are this API's configuration (a key being rotated), 429 and 5xx are
        # Resend's: none of those is the invitation's fault, so it goes again.
        # 409 is two things. invalid_idempotent_request: this key already
        # went out with other content (the event moved between a send and
        # its report) - the same key can never succeed, so it is permanent
        # and the organiser sees it and can send it again, as a new send.
        # concurrent_idempotent_requests: the same send is in flight; later.
        permanent = resp.status_code in (400, 422)
        error = f"resend {resp.status_code}"
        if resp.status_code == 409:
            try:
                name = (resp.json() or {}).get("name")
            except (ValueError, AttributeError):
                name = None
            if name == "invalid_idempotent_request":
                permanent, error = True, "resend 409: already sent with different content; send it again"
        return [{"id": i, "ok": False, "error": error, "permanent": permanent} for i in ids]
    try:
        body = resp.json()
    except ValueError:
        body = {}
    failed = {e.get("index"): e.get("message") or "refused" for e in (body.get("errors") or []) if isinstance(e, dict)}
    sent = iter(body.get("data") or [])
    out = []
    for n, i in enumerate(ids):
        if n in failed:
            out.append({"id": i, "ok": False, "error": str(failed[n])[:200], "permanent": True})
        else:
            got = next(sent, None) or {}
            out.append({"id": i, "ok": True, "provider_id": got.get("id")})
    return out
