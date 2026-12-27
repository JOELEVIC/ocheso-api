"""
The games reader's knock (db/train_plan.sql private.train_read_kick), signed by
the database with a key of its own. Under /v1/agents because that is the
function with Stockfish in it (vercel.json).
"""

from __future__ import annotations

import logging
import time
from typing import Annotated, Optional

from fastapi import APIRouter, Header, Request
from fastapi.concurrency import run_in_threadpool

from agents import reading
from db import Refusal, train_call
from tokens import TRAIN_TICK_LABEL, BadTick, verify_tick

router = APIRouter(prefix="/v1/agents", tags=["Internal"])
log = logging.getLogger("ocheso.reading")

# Under the lease (90 s) and the function's own limit, with room for the game
# in hand: the longest take about twenty seconds.
BUDGET_S = 30.0


@router.post("/train-tick", summary="Read some waiting games (signed by the database)", include_in_schema=False)
async def tick(request: Request, x_ocheso_tick: Annotated[Optional[str], Header(alias="X-Ocheso-Tick")] = None):
    raw = await request.body()
    if len(raw) > 4096:
        raise Refusal(413, "bad tick", code="bad_tick")
    try:
        verify_tick(raw, x_ocheso_tick, label=TRAIN_TICK_LABEL, kind="train-tick")
    except BadTick as e:
        log.warning("train tick refused: %s", e)
        raise Refusal(401, "bad tick", code="bad_tick") from None
    return await run_in_threadpool(lambda: reading.run(train_call, BUDGET_S, time.monotonic))
