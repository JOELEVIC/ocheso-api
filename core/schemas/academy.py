from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Visibility = Literal["public", "private"]


class JoinIn(BaseModel):
    """Joining Ocheso Academy (db/academy.sql academy_join). The database
    checks each of these again; these limits only turn typos into 422s early."""

    model_config = ConfigDict(extra="forbid")

    birth_year: int = Field(ge=1900, le=2100)
    birth_month: int = Field(ge=1, le=12)
    country: str = Field(pattern=r"^[A-Z]{2}$")
    timezone: str = Field(min_length=1, max_length=64)
    languages: list[str] = Field(default_factory=lambda: ["en"], min_length=1, max_length=8)
    terms_version: str = Field(min_length=1, max_length=40)
    # The coach's invite code from /academy/c/{code}, if the visitor came through one.
    invite_code: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9]{4,16}$")


class MemberUpdate(BaseModel):
    """What a member may change themselves. Roles go through RolesIn."""

    model_config = ConfigDict(extra="forbid")

    timezone: Optional[str] = Field(default=None, min_length=1, max_length=64)
    languages: Optional[list[str]] = Field(default=None, min_length=1, max_length=8)
    visibility: Optional[dict[Literal["country", "languages", "ratings", "goals", "games"], Visibility]] = None


class RolesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pro: bool = False
    official: bool = False


class WaitlistIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["payments", "wallet", "juniors"]
    country: str = Field(pattern=r"^[A-Z]{2}$")


class CountryChange(BaseModel):
    """An admin's change to one country (academy_set_country). `confirm` is the
    country code typed again, needed to switch payments or payouts on."""

    model_config = ConfigDict(extra="forbid")

    changes: dict = Field(min_length=1)
    confirm: Optional[str] = None


class StaffChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    role: Literal["admin", "reviewer", "editor", "finance", "support"]
    country: Optional[str] = Field(default=None, pattern=r"^[A-Z]{2}$")
    on: bool


class LinkIn(BaseModel):
    """Start linking a rating: a FIDE ID, or a Lichess / Chess.com username."""

    model_config = ConfigDict(extra="forbid")

    system: Literal["fide", "lichess", "chesscom"]
    external_id: str = Field(min_length=2, max_length=40)


class LinkDecision(BaseModel):
    """A reviewer's decision on a FIDE claim."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    note: Optional[str] = Field(default=None, max_length=500)
