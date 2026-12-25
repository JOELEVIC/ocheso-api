from __future__ import annotations

import base64
import json

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    SUPABASE_URL: str = ""
    # The project's PUBLIC key (anon / sb_publishable_). Read from the old name
    # too, so the deployed environment keeps working without a rename.
    SUPABASE_ANON_KEY: str = ""
    SUPABASE_KEY: str = ""

    # Bearer tokens, not cookies, so credentials are off and any listed origin
    # may call. The old config combined a wildcard origin with credentials,
    # which browsers refuse outright.
    ALLOWED_ORIGINS: str = (
        "https://www.ocheso.com,https://ocheso.com,"
        "http://localhost:3000,http://127.0.0.1:3000"
    )

    # Where invite links point.
    SITE_URL: str = "https://www.ocheso.com"

    # Signs the referee's rulings (see play/referee.py, db/play.sql). It can
    # vouch for a move and nothing else: it reads no rows and bypasses no policy.
    # Without it the API still runs; only play is refused.
    REFEREE_SECRET: str = ""

    # Mail for invitations and organiser notices (core/mail.py), sent through
    # Resend from the autopilot tick. Both optional: without them mail stays
    # queued in the database (private.mail_outbox) and /health says "mail: off",
    # so nothing claims an invitation went out when it did not. This is a
    # Resend key, never a Supabase one - sign-in codes are Supabase Auth's own
    # SMTP and never pass through this API.
    RESEND_API_KEY: str = ""
    # A verified sender, e.g. "Ocheso <invites@ocheso.com>". The display name is
    # replaced per organisation ("Yoursite via Ocheso"); the address is kept.
    MAIL_FROM: str = ""
    RESEND_API_URL: str = "https://api.resend.com"

    # Inbound mail (core/inbound.py): Resend receives ocheso.com's mail and
    # calls /v1/inbound/resend; each address listed in INBOUND_FORWARDS is sent
    # on to its mailbox ("admin@ocheso.com=someone@gmail.com,..."). The key must
    # be a FULL access Resend key - reading a received email needs it, and the
    # send-only RESEND_API_KEY can't. The secret is the webhook's whsec_ one.
    # Any of the three missing and the route answers 503: nothing is dropped,
    # Resend keeps the mail in its inbox and retries the webhook.
    RESEND_INBOUND_KEY: str = ""
    RESEND_WEBHOOK_SECRET: str = ""
    INBOUND_FORWARDS: str = ""

    # Ocheso Academy (docs/OCHESO_ACADEMY_SPEC.md). Off by default: until it is
    # on, every /v1/academy route answers 503 academy_off, so nothing half-built
    # is reachable in production. Its database is db/academy.sql.
    ACADEMY_ENABLED: bool = False
    # Paystack's SECRET key (sk_test_... or sk_live_...). A payment provider's key,
    # never a Supabase one: holding it gives the API no way around row level
    # security. PAYSTACK_ENV must say which kind it is, so a live key can't be
    # deployed where a test one was meant (checked below).
    PAYSTACK_SECRET_KEY: str = ""
    PAYSTACK_ENV: str = "test"

    # Fapshi: MTN MoMo and Orange Money in Cameroon (core/academy/fapshi.py).
    # The two credentials of a collection service in the Fapshi dashboard, and
    # the webhook secret typed there. FAPSHI_ENV is sandbox or live: the
    # sandbox takes pretend numbers, so with it only staff can buy.
    FAPSHI_API_USER: str = ""
    FAPSHI_API_KEY: str = ""
    FAPSHI_WEBHOOK_SECRET: str = ""
    FAPSHI_ENV: str = "sandbox"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @model_validator(mode="after")
    def _paystack_matches_env(self) -> "Settings":
        if self.PAYSTACK_ENV not in ("test", "live"):
            raise ValueError("PAYSTACK_ENV must be test or live.")
        key = self.PAYSTACK_SECRET_KEY
        if key and not key.startswith(f"sk_{self.PAYSTACK_ENV}_"):
            raise ValueError(
                f"PAYSTACK_ENV is {self.PAYSTACK_ENV} but PAYSTACK_SECRET_KEY is not an "
                f"sk_{self.PAYSTACK_ENV}_ key. Set both together."
            )
        return self

    @model_validator(mode="after")
    def _fapshi_env(self) -> "Settings":
        if self.FAPSHI_ENV not in ("sandbox", "live"):
            raise ValueError("FAPSHI_ENV must be sandbox or live.")
        return self

    @property
    def fapshi_mode(self) -> str:
        if not (self.FAPSHI_API_USER and self.FAPSHI_API_KEY):
            return "off"
        return "live" if self.FAPSHI_ENV == "live" else "test"

    @property
    def paystack_mode(self) -> str:
        """off, test or live: what /health reports."""
        return self.PAYSTACK_ENV if self.PAYSTACK_SECRET_KEY else "off"

    @model_validator(mode="after")
    def _public_key_only(self) -> "Settings":
        # Checked in BOTH variables, not just the one in use. A service-role key
        # sitting unused in this API's environment is one refactor away from
        # being used, and the rule is easier to keep if it is simply "never here".
        if _is_privileged(self.SUPABASE_ANON_KEY) or _is_privileged(self.SUPABASE_KEY):
            # Refuse to start rather than run. An anonymous request is sent with
            # this key as its bearer; if it were the service-role key, every
            # anonymous visitor would bypass row level security entirely, and
            # every guarantee in db/schema.sql would stop applying without a
            # single error anywhere.
            raise ValueError(
                "A secret / service-role key is configured. This API must hold "
                "only the public key: authorisation lives in row level security, and "
                "a service-role key bypasses it for every caller."
            )
        self.SUPABASE_ANON_KEY = self.SUPABASE_ANON_KEY or self.SUPABASE_KEY
        return self

    @property
    def origins(self) -> list[str]:
        return [o.strip() for o in self.ALLOWED_ORIGINS.split(",") if o.strip()]

    @property
    def mail_on(self) -> bool:
        return bool(self.RESEND_API_KEY and self.MAIL_FROM)

    @property
    def forwards(self) -> dict[str, str]:
        """INBOUND_FORWARDS as {our address: where it goes}, both lower-cased."""
        out: dict[str, str] = {}
        for pair in self.INBOUND_FORWARDS.split(","):
            ours, _, dest = pair.partition("=")
            if ours.strip() and dest.strip():
                out[ours.strip().lower()] = dest.strip().lower()
        return out

    @property
    def inbound_on(self) -> bool:
        return bool(self.RESEND_INBOUND_KEY and self.RESEND_WEBHOOK_SECRET and self.forwards)


def _is_privileged(key: str) -> bool:
    if not key:
        return False
    if key.startswith("sb_secret_"):
        return True
    if key.startswith("sb_publishable_"):
        return False
    # Legacy keys are JWTs carrying their role. Decoded, not verified: this only
    # asks what the key claims to be, which is exactly the mistake to catch.
    try:
        payload = key.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("role") == "service_role"
    except Exception:
        return False


settings = Settings()
