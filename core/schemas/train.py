"""What Train's routes accept (core/routers/train.py)."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

Move = Annotated[str, Field(min_length=1, max_length=5, pattern=r"^[a-h1-8qrbn0-9]+$")]


class FinishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Every position of the level by its id, with the moves that were played.
    answers: dict[Annotated[str, Field(max_length=40)], Annotated[list[Move], Field(max_length=12)]] = Field(
        min_length=1, max_length=12)
    # The player's own calendar day, for the streak and the daily plan.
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
