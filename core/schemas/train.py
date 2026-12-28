"""What Train's routes accept (core/routers/train.py)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

# A move (e2e4), or one of Blind Board's answers: squares run together (c3f6), a
# piece and its square (wkg1), a word (light).
Move = Annotated[str, Field(min_length=1, max_length=16, pattern=r"^[a-z0-9]+$")]


class FinishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Every position of the level by its id, with the moves that were played.
    answers: dict[Annotated[str, Field(max_length=40)], Annotated[list[Move], Field(max_length=32)]] = Field(
        min_length=1, max_length=12)
    # The player's own calendar day, for the streak and the daily plan.
    day: Optional[date] = None


class RecallIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The most pieces put back without a slip.
    pieces: int = Field(ge=0, le=32)
    day: Optional[date] = None


class GrantIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: UUID
    bundle: str = Field(min_length=3, max_length=31)
    # None: until someone takes it back.
    days: Optional[int] = Field(default=None, ge=1, le=3650)
    # Every level at once, without passing the ones before.
    open_all: bool = False
    note: Optional[str] = Field(default=None, max_length=300)


class CodeIn(BaseModel):
    """What a referral code gives, and who may use it. Anything left out stays
    as it is; None clears it (no bundle, no end, no limit)."""
    model_config = ConfigDict(extra="forbid")
    bundle: Optional[str] = Field(default=None, min_length=3, max_length=31)
    open_all: bool = False
    # Percent off every bundle.
    off: int = Field(default=0, ge=0, le=90)
    # How long what it gives lasts, from the day it is used.
    days: Optional[int] = Field(default=None, ge=1, le=3650)
    new_only: bool = False
    max_uses: Optional[int] = Field(default=None, ge=1, le=1_000_000)
    closes_at: Optional[datetime] = None
    active: bool = True
    note: Optional[str] = Field(default=None, max_length=300)


class NewCodeIn(CodeIn):
    code: str = Field(min_length=3, max_length=24, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]+$")


Country = Annotated[str, Field(pattern=r"^[A-Z]{2}$")]


class BuyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bundle: str = Field(min_length=3, max_length=31)
    days: Literal[30, 365]
    # Staff only: try another country's shop.
    country: Optional[Country] = None


class PriceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bundle: str = Field(min_length=3, max_length=31)
    days: Literal[30, 365]
    amount_minor: int = Field(ge=100, le=1_000_000_000)


class ShopIn(BaseModel):
    """What to change about a shop; anything left out stays."""
    model_config = ConfigDict(extra="forbid")
    on: Optional[bool] = None
    prices: Optional[list[PriceIn]] = Field(default=None, min_length=1, max_length=20)
    shown: Optional[bool] = None
    default: Optional[Literal[True]] = None
    # How people pay: Fapshi's checkout, or payment links.
    pay_by: Optional[Literal["checkout", "link"]] = None


class PayLinkIn(BaseModel):
    """The payment link for one price; None takes it away."""
    model_config = ConfigDict(extra="forbid")
    amount_minor: int = Field(ge=10_000, le=1_000_000_000)
    url: Optional[str] = Field(default=None, min_length=8, max_length=300)


class PlaceIn(BaseModel):
    """Whose a payment was, and what it bought."""
    model_config = ConfigDict(extra="forbid")
    who: str = Field(min_length=2, max_length=200)
    bundle: str = Field(min_length=3, max_length=31)
    days: Literal[30, 365]


Username = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{2,30}$")]
Source = Literal["lichess", "chesscom"]
Pace = Literal["all", "bullet", "blitz", "rapid", "daily"]


class PlanStart(BaseModel):
    """A plan begun on a device before anyone signed in on it."""
    model_config = ConfigDict(extra="forbid")
    id: UUID
    source: Source
    username: Username
    # The account holds another username's games: take this one instead.
    replace: bool = False


class Scope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int = Field(ge=1, le=200)
    pace: Pace


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Made by the device, so an answer sent twice counts once.
    id: UUID
    puzzle: str = Field(max_length=40)
    right: bool
    day: date


class PlanPush(BaseModel):
    """What a device has that the account hasn't. Leave out what it hasn't."""
    model_config = ConfigDict(extra="forbid")
    start: Optional[PlanStart] = None
    scope: Optional[Scope] = None
    built_at: Optional[datetime] = None
    games: list[dict[str, Any]] = Field(default=[], max_length=300)
    puzzles: list[dict[str, Any]] = Field(default=[], max_length=3000)
    reviews: dict[str, dict[str, Any]] = Field(default={}, max_length=3000)
    days: dict[str, dict[str, Any]] = Field(default={}, max_length=1000)
    answers: list[Answer] = Field(default=[], max_length=500)
    # null lets the seven days go.
    course: Optional[dict[str, Any]] = None


class PlanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The plan this device holds and the revision it has seen; neither the first time.
    plan: Optional[UUID] = None
    since: int = Field(default=0, ge=0)
    push: Optional[PlanPush] = None


class ReadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Source
    username: Username
    count: int = Field(default=50, ge=1, le=200)
    pace: Pace = "all"
    replace: bool = False
