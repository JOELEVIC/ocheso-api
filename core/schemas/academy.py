from __future__ import annotations

from datetime import date, datetime
from typing import Literal, Optional
from uuid import UUID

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


class CommissionChange(BaseModel):
    """A country's whole commission table (academy_set_commission): [hours
    taught, basis points] pairs and the rate on students a coach invited.
    `confirm` is the country code typed again."""

    model_config = ConfigDict(extra="forbid")

    tiers: list[tuple[int, int]] = Field(min_length=1, max_length=6)
    invited_bps: int
    confirm: Optional[str] = None


class StaffChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    role: Literal["admin", "reviewer", "editor", "finance", "support"]
    country: Optional[str] = Field(default=None, pattern=r"^[A-Z]{2}$")
    on: bool


class StaffNamed(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=2, max_length=41)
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


# -----------------------------------------------------------------------------
# Coaches (week 3)
# -----------------------------------------------------------------------------
class CoachUpdate(BaseModel):
    """A coach's profile and prices (academy_coach_update). Only the fields
    sent change; send trial_price_minor: null to stop offering a trial."""

    model_config = ConfigDict(extra="forbid")

    headline: Optional[str] = Field(default=None, max_length=90)
    bio: Optional[str] = Field(default=None, max_length=1200)
    price_minor: Optional[int] = Field(default=None, gt=0)
    trial_price_minor: Optional[int] = Field(default=None, gt=0)
    lesson_minutes: Optional[list[Literal[30, 45, 60, 90]]] = Field(default=None, min_length=1, max_length=4)
    video_link_hint: Optional[str] = Field(default=None, max_length=60)


class AvailabilitySlot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    weekday: int = Field(ge=0, le=6)          # 0 = Sunday
    start_min: int = Field(ge=0, le=1425)
    end_min: int = Field(ge=15, le=1440)


class TimeOffIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    starts_at: str = Field(alias="from", min_length=10, max_length=40)
    ends_at: str = Field(alias="to", min_length=10, max_length=40)


class IdProofIn(BaseModel):
    """A player's ID document for a FIDE claim: their own upload in the
    academy-private bucket, under <their id>/id/."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(max_length=200)


class CoachSubmit(BaseModel):
    """Paths are the coach's own uploads in the academy-private bucket."""

    model_config = ConfigDict(extra="forbid")

    id_path: Optional[str] = Field(default=None, max_length=200)
    sample_path: Optional[str] = Field(default=None, max_length=200)
    sample_url: Optional[str] = Field(default=None, pattern=r"^https://\S{4,250}$")


class CoachPause(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: bool


class CoachReview(BaseModel):
    """A reviewer's decision on the ID, the sample, or both."""

    model_config = ConfigDict(extra="forbid")

    id_ok: Optional[bool] = None
    sample_ok: Optional[bool] = None
    note: Optional[str] = Field(default=None, max_length=500)


class CoachStatusIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["paused", "removed"]
    note: str = Field(min_length=1, max_length=500)


# -----------------------------------------------------------------------------
# Lessons and money (week 4)
# -----------------------------------------------------------------------------
class HoldIn(BaseModel):
    """Hold a time with a coach for 15 minutes while you pay."""

    model_config = ConfigDict(extra="forbid")

    coach_id: UUID
    starts_at: datetime
    minutes: Literal[30, 45, 60, 90]
    kind: Literal["regular", "trial"] = "regular"


class PayIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: Literal["paystack", "credit"] = "paystack"


class DisputeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=1000)


class LessonUpdate(BaseModel):
    """The coach's own notes and the video link (shown 15 minutes before)."""

    model_config = ConfigDict(extra="forbid")

    video_link: Optional[str] = Field(default=None, pattern=r"^(https://\S{4,250})?$")
    coach_notes: Optional[str] = Field(default=None, max_length=4000)


class DisputeDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["release", "refund", "split", "refund_card"]
    # The student's share of a split, in basis points (5000 = half).
    student_bps: Optional[int] = Field(default=None, ge=1, le=9999)
    note: Optional[str] = Field(default=None, max_length=500)


class PayoutAccountIn(BaseModel):
    """A Nigerian bank account (NUBAN): sent to Paystack once, never stored."""

    model_config = ConfigDict(extra="forbid")

    bank_code: str = Field(pattern=r"^[0-9A-Za-z]{2,12}$")
    account_number: str = Field(pattern=r"^[0-9]{10}$")


# -----------------------------------------------------------------------------
# Week 6: the lesson room, homework, chat, reviews, goals, content
# -----------------------------------------------------------------------------
FEN = r"^[pnbrqkPNBRQK1-8/]{15,90} [wb] (-|[KQkq]{1,4}) (-|[a-h][36]) [0-9]{1,3} [0-9]{1,4}$"


class BoardIn(BaseModel):
    """The coach's board: the position, the moves since `start_fen` (UCI)."""

    model_config = ConfigDict(extra="forbid")

    fen: str = Field(pattern=FEN)
    pgn: str = Field(default="", max_length=6000)
    orientation: Optional[Literal["white", "black"]] = None
    start_fen: Optional[str] = Field(default=None, pattern=FEN)


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rating: int = Field(ge=1, le=5)
    text: Optional[str] = Field(default=None, max_length=500)


class HomeworkIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lesson_id: UUID
    kind: Literal["study", "play_rated", "position"]
    payload: dict
    due_at: Optional[datetime] = None


class HomeworkSubmit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: dict


class HomeworkCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    note: Optional[str] = Field(default=None, max_length=500)


class MessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1, max_length=2000)


class GoalIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: Literal["index", "ocheso_rating", "fide_rating", "level", "first_fide_rating"]
    target: int = Field(default=0, ge=0, le=3000)
    deadline: date
    pool: Optional[Literal["blitz", "rapid", "classical"]] = None


class GuideStepIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step: str = Field(pattern=r"^[a-z0-9-]{1,30}$")
    done: bool


class ArticleIn(BaseModel):
    """An article as an editor saves it; the database checks it again."""

    model_config = ConfigDict(extra="forbid")

    id: Optional[UUID] = None
    country: Optional[str] = Field(default=None, pattern=r"^[A-Z]{2}$")
    kind: Literal["news", "guide", "gopro", "page"]
    slug: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=80)
    title: str = Field(min_length=3, max_length=120)
    summary: str = Field(min_length=1, max_length=160)
    body_md: str = Field(default="", max_length=20000)
    steps: list[dict] = Field(default_factory=list, max_length=12)
    action: Optional[dict] = None


class ArticleStatusIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to: Literal["draft", "review", "published", "archived"]
    note: Optional[str] = Field(default=None, max_length=500)


class EventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Optional[UUID] = None
    country: str = Field(default="NG", pattern=r"^[A-Z]{2}$")
    name: str = Field(min_length=3, max_length=140)
    city: Optional[str] = Field(default=None, max_length=80)
    starts_on: date
    ends_on: Optional[date] = None
    fide_rated: bool = False
    pool: Optional[Literal["blitz", "rapid", "classical"]] = None
    organiser: Optional[str] = Field(default=None, max_length=120)
    url: Optional[str] = Field(default=None, pattern=r"^https://\S{4,}$", max_length=500)
    registration_url: Optional[str] = Field(default=None, pattern=r"^https://\S{4,}$", max_length=500)
    source: Optional[str] = Field(default=None, max_length=200)
    status: Literal["draft", "published", "cancelled"] = "draft"


class HideReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=3, max_length=300)


class FlagDecision(BaseModel):
    """An admin's decision on a fair-play flag (academy_flag_decide)."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["cleared", "actioned"]
    note: Optional[str] = Field(default=None, max_length=500)


class FlagRaise(BaseModel):
    """A flag raised by hand (academy_flag_raise)."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=2, max_length=40)
    pool: Optional[Literal["blitz", "rapid", "classical"]] = None
    note: str = Field(min_length=1, max_length=500)
